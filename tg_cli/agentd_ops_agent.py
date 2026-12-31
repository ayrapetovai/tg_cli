"""Оперативные op_*-операции демона: статусы, диагностика, опрос/
ожидание, ask, закрепления, chat_info, расписание (OpsAgentMixin).

Перенос дословно из agentd_ops.py (п152, C0302 — размер
модуля); ре-экспорт через фасад agentd_ops.py. п167 (R0904 —
потолок методов миксина): send-операции вынесены в
agentd_ops_send.py (SendOpsMixin)."""
import os
import threading
import time
from pathlib import Path

from .api import TelegramError
from .commands import CommandError, default_download_dir
from .agentd_ops_user import _float_param, _int_param
from .agentd_updates import _agent_msg
from .agentd_util import (ASK_TIMEOUT_DEFAULT, ASK_TIMEOUT_MAX,
                          BATCH_CAP, BATCH_OPS, BOT_EVENTS_MAX_WAIT,
                          BOT_MIRROR_ID_BASE, RAW_RING, _bot_cannot)

# п162: curated-набор полей чата для выдачи chat_info модели
# (предсказуемо из двух источников: полный Bot API Chat и
# chat_to_dict аккаунта — у аккаунта полей меньше, поле account
# в выдаче это помечает). п166: member_count — число участников
# (_bot_else_user оба источника дают: Bot API getChat — супергруппы/
# каналы; chat_to_dict аккаунта — participants_count сущности);
# у личных чатов и базовых групп Bot API поля не отдаёт — ключа нет.
_CHAT_INFO_FIELDS = ('type', 'title', 'first_name', 'last_name',
                     'username', 'slow_mode_delay',
                     'has_protected_content', 'linked_chat_id',
                     'member_count')


def _chat_info_view(data, account):
    """Chat (бот) или chat_to_dict+about (аккаунт) → компактный вид
    для модели: curated-поля + description (урезано) + has_photo +
    permissions (если есть). account — источник ('bot'|'user')."""
    view = {'account': account, 'id': data.get('id')}
    for key in _CHAT_INFO_FIELDS:
        val = data.get(key)
        if val is not None:
            view[key] = val
    desc = data.get('description')
    if desc:
        view['description'] = str(desc)[:500]
    view['has_photo'] = bool(data.get('photo') or data.get('has_photo'))
    perms = data.get('permissions')
    if isinstance(perms, dict):
        view['permissions'] = perms
    return view


class OpsAgentMixin:
    """Оперативные op_*-операции: статусы, диагностика, закрепления,
    chat_info, расписание (send-операции — SendOpsMixin, п167).

    Перенос из OpsMixin (R0904 — п150); приватные хелперы — в OpsMixin."""

    def op_status(self, req):
        """op_status: состояние демона (счётчики, сессии, токен) — под локом."""
        with self.lock:
            unread = max(0, len(self._inbox.inbox)
                         - min(self._inbox.cursor, len(self._inbox.inbox)))
            out = {'pid': os.getpid(),
                   'started': self._run.started,
                   'received': self._inbox.received, 'unread': unread,
                   'mode': self._run.mode,
                   'strangers': len(self._guards.strangers),
                   'stranger_ok': sorted(self._guards.stranger_ok),
                   'fails': self._counters.fails, 'last_error': self._counters.last_error,
                   'dropped': self._inbox.dropped,
                   'harness_dropped': self._inbox.harness_dropped,
                   'queued': sum(1 for rec in self._run.queue if not rec.get('error')),
                   'queued_failed': sum(1 for rec in self._run.queue
                                        if rec.get('error'))}
            if self._run.filt_allow:
                out['allow'] = sorted(self._run.filt_allow)
            if self._store.scheduler is not None:
                try:
                    out['schedule'] = self._store.scheduler.status_summary()
                except Exception:
                    pass
            if self._run.owner_id:
                out['owner_id'] = self._run.owner_id
            if self._guards.banned:
                out['banned'] = sorted(self._guards.banned)
            if self._guards.hacks:
                out['hacks'] = dict(self._guards.hacks)
            if self._guards.spam_drops:
                out['spam_drops'] = dict(self._guards.spam_drops)   # п20
            if self._ui.interrupt_info:
                det = dict(self._ui.interrupt_info)
                det['flag'] = self._ui.interrupt   # ещё не потреблён poll/wait
                out['interrupt'] = det
            if self._core.harness is not None:
                out['harness'] = self._status_harness()
            if self.cfg.user_login_enabled:
                out['user_login'] = self._status_user_login()
            mcp = getattr(self._core, '_mcp', None)
            if mcp is not None:
                # MCP-блок (HARNESS.md «MCP: план поддержки», фаза 4):
                # состояние на сервер {status, tools}
                out['mcp'] = mcp.status()
        return out

    def op_doctor(self, req):
        """Снимок демона для agent doctor: живость + токен + inbox.

        Демон возвращает то, что знает только он (счётчики, очередь,
        размер inbox) и проверку токена через getMe; остальное
        (диск, лог, PyAV, voice-модель, версия) клиент собирает
        сам. Токен отозван/невалиден — отдельный чек с ошибкой.
        """
        with self.lock:
            snap = {'pid': os.getpid(),
                    'uptime': int(time.time() - self._run.started),
                    'mode': self._run.mode, 'received': self._inbox.received,
                    'dropped': self._inbox.dropped, 'fails': self._counters.fails,
                    'last_error': self._counters.last_error,
                    'inbox_count': len(self._inbox.inbox),
                    'inbox_bytes': self._inbox.inbox_bytes,
                    'queued': sum(1 for rec in self._run.queue
                                  if not rec.get('error'))}
        try:
            me = self.api.get_me() or {}
            snap['token'] = {'ok': True, 'username': me.get('username'),
                             'id': me.get('id')}
        except TelegramError as e:
            snap['token'] = {'ok': False, 'error': str(e)}
        return snap

    def op_tail(self, req):
        """Хвост кольца сырых апдейтов: диагностика «почему не дошло».

        Демон — единственный потребитель потока токена; ring держит
        последние RAW_RING апдейтов как их прислал Telegram (до фильтров
        демона) + синтетическое зеркало исходящих бота (п190: update_id
        ≥ BOT_MIRROR_ID_BASE, маркер bot_send — отправки в getUpdates
        не приходят). limit — сколько последних (1..RAW_RING, по
        умолчанию 20).
        """
        try:
            limit = int(req.get('limit') or 20)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, RAW_RING))
        with self.lock:
            ring = list(self._counters.raw_ring)[-limit:]
        return {'count': len(ring), 'capacity': RAW_RING,
                'updates': ring}

    def op_bot_events(self, req):
        """op_bot_events: поток bot-событий для REPL (п185.5, решение 5)
        — хвост raw_ring, long-pull. Запрос: {after? (update_id, 0 —
        все), limit? (1..RAW_RING, по умолчанию потолок), timeout?
        (секунд серверного ожидания; потолок BOT_EVENTS_MAX_WAIT),
        mirror_after? (п190 — курсор синтетики зеркала исходящих бота;
        ОБЯЗАТЕЛЕН для зеркала: без параметра синтетика (update_id ≥
        BOT_MIRROR_ID_BASE) из потока ИСКЛЮЧЕНА — это не настоящие
        апдейты, потребители без opt-in её не видят)}.
        Ответ: {'events': [...], 'count', 'discrepancy', 'epoch'} —
        апдейты
        после update_id (хронологически); timeout>0 — ожидание на
        общем буфере self.cond (poller будит немедленно после записи
        в кольцо); epoch — время старта процесса демона (п210: смена
        эпохи у потребителя = перезапуск демона, кольцо новое —
        курсор сбрасывается в ноль). Отставший потребитель (after
        старше самого старого
        ВХОДЯЩЕГО в кольце) — что есть + метка расхождения (конвенция
        tail; п190: синтетика расхождения не даёт — у неё свой
        курсор). Мотивация: второй потребитель getUpdates с тем же
        токеном вырывает апдейты у poller-а демона (харнес теряет
        входящие) — REPL-опрос через кольцо его исключает; записи
        остаются прямыми (stateless HTTP, конфликтов владения нет)."""
        after = _int_param(req.get('after'), 0)
        limit = max(1, min(_int_param(req.get('limit'), RAW_RING),
                           RAW_RING))
        timeout = min(max(_float_param(req.get('timeout'), 0.0), 0.0),
                      BOT_EVENTS_MAX_WAIT)
        # п190: курсор зеркала — opt-in (нет параметра/мусор — None:
        # синтетика исключена; 0 — вся синтетика из кольца)
        mirror_raw = req.get('mirror_after')
        mirror_after = (None if mirror_raw is None
                        else _int_param(mirror_raw, None))
        events, discrepancy = self._bot_events_wait(after, timeout,
                                                    mirror_after)
        events = events[-limit:]
        # Эпоха процесса (п210): потребитель по её смене определяет
        # перезапуск демона (кольцо новое — курсор в ноль)
        return {'events': events, 'count': len(events),
                'discrepancy': discrepancy,
                'epoch': self._boot_epoch}

    def _bot_events_wait(self, after, timeout, mirror_after=None):
        """Долгий pull: ожидание апдейтов после update_id на общем
        буфере self.cond (= Condition(self.lock), п185.5) — poller
        (_process_updates) и зеркало (_log_sent → mirror_bot_out,
        п190) будят ждущий поток соединения немедленно после записи
        в raw_ring (append под тем же RLock — сериализован с чтением);
        timeout — предел ожидания (0 — без ожидания). Соседи по
        буферу (ожидание inbox в op_wait) — ложные пробуждения
        безвредны: перепроверка предиката. п190: две территории
        update_id — входящие (uid < BOT_MIRROR_ID_BASE, фильтр
        after) и синтетика зеркала (uid ≥ BOT_MIRROR_ID_BASE,
        фильтр mirror_after: None — исключена). Возврат:
        (апдейты, метка расхождения — after старше самого старого
        ВХОДЯЩЕГО в полном кольце)."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                events = []
                for e in self._counters.raw_ring:
                    uid = e.get('update_id', 0)
                    if uid >= BOT_MIRROR_ID_BASE:
                        if mirror_after is not None \
                                and uid > mirror_after:
                            events.append(e)
                    elif uid > after:
                        events.append(e)
                if events or timeout <= 0 or time.monotonic() >= deadline:
                    break
                self.cond.wait(max(0.05, deadline - time.monotonic()))
            ring = self._counters.raw_ring
            oldest = next((e.get('update_id', 0) for e in ring
                           if e.get('update_id', 0) < BOT_MIRROR_ID_BASE),
                          0)
            discrepancy = (len(ring) >= RAW_RING
                           and 0 < after < oldest)
            return events, discrepancy

    def op_download(self, req):
        """Скачивание входящего медиа на диск (agent download).

        file_id медиа-записей демон держит в индексе памяти
        (MEDIA_INDEX_CAP) — запись inbox могла быть уже прочитана
        poll/wait, файл по требованию доступен. bot-режим: getFile +
        download_file по file_id; user-режим: download_message
        (chat, message_id). Папка — req['dest'] или системная
        Downloads. Квитанция: {ok, path, size}.
        """
        chat, mid = req.get('chat'), req.get('mid')
        if chat is None or mid is None:
            raise CommandError('Не указаны аргументы: chat / message_id')
        key = f'{chat}:{mid}'
        with self.lock:
            fid = self._counters.media_index.get(key)
        if fid is None:
            raise CommandError(
                'медиа нет в памяти сессии: запись отброшена (потолок '
                'inbox) или сессия перезапускалась (индекс в ОЗУ)')
        dest = req.get('dest')
        dest = Path(dest) if dest else Path(default_download_dir())
        dest.mkdir(parents=True, exist_ok=True)
        if hasattr(self.api, 'download_message'):   # user-режим (MTProto)
            path, _info = self.api.download_message(chat, mid, str(dest))
        else:                                       # bot: по file_id
            path, _info = self.api.download_file(fid, str(dest))
        # str(): api возвращает Path — json.dumps его не сериализует
        return {'ok': True, 'path': str(path),
                'size': os.path.getsize(path)}

    def op_search(self, req):
        """Поиск по inbox: регистронезависимое вхождение подстроки.

        query — искомая подстрока; фильтры chat/author (ID — целое или
        строка, сравнение через str — п45, устойчивость к batch/
        сокет-клиентам); limit — сколько результатов (1..200, по
        умолчанию 20); total — всего совпадений. Ищется по тексту
        записей (включая прочитанные); в пределах жизни сессии демона
        (inbox — ОЗУ).
        """
        q = str(req.get('query') or '').strip().lower()
        if not q:
            raise CommandError('search: пустой запрос')
        try:
            limit = int(req.get('limit') or 20)
        except (TypeError, ValueError):
            raise CommandError('search: limit — целое число') from None
        limit = max(1, min(limit, 200))
        chat, author = req.get('chat'), req.get('author')
        with self.lock:
            inbox = list(self._inbox.inbox)
        total = 0
        matches = []
        for rec in inbox:
            # п45: сравнение через str (как op_wait/op_sent) — строковый
            # chat/author из batch/сокет-клиента не даёт молчий ноль
            if chat is not None and str(rec.get('chat_id')) != str(chat):
                continue
            if author is not None and (str(rec.get('author_id'))
                                       != str(author)):
                continue
            if q not in (rec.get('text') or '').lower():
                continue
            total += 1
            if len(matches) < limit:
                matches.append({'message_id': rec.get('message_id'),
                                'chat_id': rec.get('chat_id'),
                                'date': rec.get('date'),
                                'author': rec.get('author'),
                                'text': (rec.get('text') or '')[:120]})
        return {'count': len(matches), 'total': total,
                'matches': matches}

    def op_batch(self, req):
        """Пакетный режим: N операций одним соединением (agent batch).

        req['ops'] — массив объектов {op, ...параметры}. Операции
        исполняются подряд; ошибка не фатальна: в квитанции сбойной
        операции будет error, остальные исполнятся. Потолок —
        BATCH_CAP; блокирующие операции запрещены (BATCH_OPS).
        """
        ops = req.get('ops')
        if not isinstance(ops, list) or not ops:
            raise CommandError('batch: нужен массив операций')
        if len(ops) > BATCH_CAP:
            raise CommandError(
                f'batch: слишком много операций (потолок {BATCH_CAP})')
        results = []
        for o in ops:
            if not isinstance(o, dict):
                results.append({'ok': False,
                                'error': 'операция — JSON-объект'})
                continue
            name = str(o.get('op') or '')
            params = {k: value for k, value in o.items() if k != 'op'}
            fn = getattr(self, 'op_' + name, None) if name in BATCH_OPS \
                else None
            if fn is None:
                results.append({'op': name, 'ok': False,
                                'error':
                                    f'операция недоступна в batch: {name}'})
                continue
            try:
                result = dict(fn(params))
                result.setdefault('ok', True)
            except CommandError as e:
                result = {'ok': False, 'error': str(e)}
            except TelegramError as e:
                result = {'ok': False, 'error': str(e)}
            except Exception as e:   # сбой операции не роняет пачку
                result = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
            result['op'] = name
            results.append(result)
        return {'count': len(results), 'results': results}

    def _poll_finish(self, out, req, fresh):
        """Хвост poll/wait (п203, батч A — дубль двух сайтов): флаг
        прерывания под локом + typing. Мутирует out, возвращает его."""
        with self.lock:
            # флаг прерывания: доезжает квитанцией и потребляется здесь
            if self._ui.interrupt:
                self._ui.interrupt = False
                out['interrupt'] = True
                if self._ui.interrupt_info:
                    out['interrupt_detail'] = dict(self._ui.interrupt_info)
        if req.get('typing') and fresh:
            out['typing'] = self._typing_raise(fresh)
        return out

    def op_poll(self, req):
        """op_poll: выборка апдейтов из очереди демона — под локом."""
        with self.lock:
            read = min(self._inbox.cursor, len(self._inbox.inbox))
            fresh = self._inbox.inbox[read:]
            if fresh:
                self._inbox.cursor = len(self._inbox.inbox)
        out = {'count': len(fresh), 'messages': fresh}
        return self._poll_finish(out, req, fresh)

    def op_wait(self, req):
        """wait: блокировка до новых сообщений или таймаута.

        chat — условие ПРОБУЖДЕНИЯ, а не фильтр выдачи (п45): если есть
        непрочитанные, подходящие под chat, просыпаемся сразу; при
        пробуждении/таймауте возвращаются ВСЕ непрочитанные от cursor
        (включая другие чаты), и cursor движется через всё — сообщения
        других чатов потребляются этим вызовом (не теряются). Сравнение
        chat строк-безопасно (как op_search).
        """
        try:
            timeout = float(req.get('timeout', 60))
        except (TypeError, ValueError):
            timeout = 60.0
        chat = req.get('chat')
        deadline = time.time() + timeout
        with self.cond:
            start = min(self._inbox.cursor, len(self._inbox.inbox))
            timed_out = True
            while True:
                if len(self._inbox.inbox) > start and (
                        chat is None
                        or any(str(msg.get('chat_id')) == str(chat)
                               for msg in self._inbox.inbox[start:])):
                    timed_out = False
                    break
                if self.stop_event.is_set() or time.time() >= deadline:
                    break
                self.cond.wait(min(0.3, max(0.05, deadline - time.time())))
            fresh = self._inbox.inbox[start:]
            if fresh:
                self._inbox.cursor = len(self._inbox.inbox)
        out = {'timed_out': timed_out, 'count': len(fresh),
               'messages': fresh}
        return self._poll_finish(out, req, fresh)

    def op_ask(self, req):
        """ask (п42, решение владельца 2026-12-18): прямой запрос к LLM
        харнеса чата с данным id — отладка без Telegram.

        Текст уходит в харнес ровно как настоящее сообщение:
        _harness_q → _harness_answer → handle (та же сессия, промпт,
        инструменты); автор — owner_id из конфига (хвост п55, решение
        владельца 2026-12-26), admin — правило автора (author==
        owner_id, п101, как в обычном потоке). В inbox НЕ кладём:
        inbox — аудит ПОЛУЧЕННЫХ
        от Telegram сообщений и feed внешних агентов (poll/wait); ask
        — инъекция через сокет, не приём; аудит покрыт лог-строкой и
        историей сессии (текст остаётся в истории — модель помнит).

        Ожидание ответа хода до таймаута (дедлайн + stop_event —
        паттерн op_wait: демон остановился, не висим вечно). Таймаут
        НЕ отменяет ход: ход доедет, ответ придёт в чат по обычным
        правилам, CLI просто получит timed_out.
        """
        if self._core.harness is None:
            raise CommandError('харнес выключен — ask недоступен '
                               '(конфиг: harness.enabled)')
        chat = req.get('chat')
        if chat is None or not str(chat).strip():
            raise CommandError('Использование: agent ask <id> <текст...> '
                               '[--timeout N] (см. help agent)')
        try:
            chat_id = int(str(chat).strip())
        except ValueError:
            raise CommandError(f'id должен быть целым числом: {chat!r}'
                               ) from None
        text = str(req.get('text') or '').strip()
        if not text:
            raise CommandError('пустой текст ask-запроса')
        try:
            timeout = float(req.get('timeout', ASK_TIMEOUT_DEFAULT))
        except (TypeError, ValueError):
            timeout = ASK_TIMEOUT_DEFAULT
        if not 0 < timeout <= ASK_TIMEOUT_MAX:
            raise CommandError(f'таймаут должен быть от 0 до '
                               f'{ASK_TIMEOUT_MAX:g} секунд: {timeout}')
        slot = {'done': threading.Event(), 'result': None}
        # Хвост п55.6 (решение владельца 2026-12-26): автор ask —
        # owner_id из конфига (демон — та же CLI-программа, конфиг уже
        # читает): ключ бюджета (bkey=author_id) совпадает с ключом
        # настоящих сообщений владельца; admin — правило автора (п101:
        # author==owner_id), как в обычном потоке. owner_id не задан —
        # старое поведение: автор=чат, admin=False
        aid = str(self._run.owner_id) if self._run.owner_id else str(chat_id)
        is_admin = aid == self._run.owner_id
        self.log.info('harness: ask-запрос чат=%s длина=%s админ=%s',
                      chat_id, len(text), is_admin)
        self._turn._harness_q.put((str(chat_id), {
            'text': text,
            'admin': is_admin,
            'author_id': aid,   # ID — строки (2026-12-19; п55 хвост)
            'message_id': None,
            'ask_slot': slot}))
        deadline = time.time() + timeout
        while (not slot['done'].is_set()
               and not self.stop_event.is_set()
               and time.time() < deadline):
            slot['done'].wait(min(0.3, max(0.05, deadline - time.time())))
        if not slot['done'].is_set():
            return {'chat_id': str(chat_id), 'timed_out': True, 'text': None,
                    'iterations': None, 'usage': None,
                    'note': 'ход не уложился в таймаут — он доработает, '
                            'ответ придёт в чат по обычным правилам'}
        result = slot['result'] or {}
        return {'chat_id': str(chat_id), 'timed_out': False,
                'text': result.get('text'),
                'iterations': result.get('iterations'),
                'usage': result.get('usage')}

    def op_pin(self, req):
        """Закрепить сообщение.

        Bot: pinChatMessage (с silent). Личка: закрепление работает
        без прав (проверено живьём 2026-12-19); группа/supergroup:
        нужны права админа «закрепление сообщений» (can_pin_messages) —
        без них Telegram отвечает «not enough rights»; 400/403 —
        фолбэк на аккаунт владельца (silent у аккаунта не передаётся).
        Квитанция: {chat_id, message_id, account}.
        """
        chat, mid = req.get('chat'), req.get('mid')
        if chat is None or mid is None:
            raise CommandError('pin: нужны chat и mid (номер сообщения)')
        _, account = self._bot_else_user(
            'pin',
            lambda: self.api.pin_chat_message(chat, mid,
                                              silent=bool(req.get('silent'))),
            lambda client: client.pin_chat_message(chat, mid),
            chat=chat)
        return {'chat_id': chat, 'message_id': mid, 'account': account}

    def op_unpin(self, req):
        """Открепить: mid — конкретное сообщение, all — все
        (unpinAllChatMessages — метод Bot API, у аккаунта аналога нет).
        Личка: работает без прав (проверено живьём 2026-12-19); группа —
        как у pin; 400/403 — фолбэк на аккаунт владельца.
        Квитанция: {chat_id, message_id, account} или {chat_id, all}."""
        chat = req.get('chat')
        if chat is None:
            raise CommandError('unpin: нужен chat')
        if req.get('all'):
            # п172: «Избранное» — Bot API не адресует; у аккаунта
            # аналога unpinAllChatMessages нет (mid — работает:
            # _bot_else_user уйдёт на аккаунт)
            if self._saved_messages(chat):
                raise CommandError(
                    'unpin all: «Избранное» (chat_id 0) — бот не '
                    'адресует; unpinAllChatMessages это метод Bot '
                    'API, у аккаунта аналога нет — укажи mid')
            if not hasattr(self.api, 'unpin_all_chat_messages'):
                raise CommandError('unpin --all: unpinAllChatMessages — '
                                   'метод Bot API; укажи mid')
            self.api.unpin_all_chat_messages(chat)
            return {'chat_id': chat, 'all': True}
        mid = req.get('mid')
        if mid is None:
            raise CommandError('unpin: нужен mid (номер сообщения) '
                               'или all=true')
        _, account = self._bot_else_user(
            'unpin',
            lambda: self.api.unpin_chat_message(chat, mid),
            lambda client: client.unpin_chat_message(chat, mid),
            chat=chat)
        return {'chat_id': chat, 'message_id': mid, 'account': account}

    def op_pinned(self, req):
        """Самое свежее закреплённое сообщение чата (getChat →
        chat.pinned_message).

        Bot API не отдаёт полный список закреплённых — только
        самое свежее (поле Chat.pinned_message); pinned=null —
        ничего не закреплено. User-режим: chat_to_dict закреплений
        не содержит — честная ошибка (полный список возможен через
        MTProto channels.getPinnedMessages — не реализован).
        Квитанция: {ok, chat_id, pinned: {message_id, date, text,
        media, author} | null}."""
        chat = req.get('chat')
        if chat is None:
            raise CommandError('pinned: нужен chat')
        # п172: «Избранное» — бот не адресует (getChat.pinned_message
        # это Bot API); закреплений в user-режиме нет
        if self._saved_messages(chat):
            raise CommandError(
                'pinned: «Избранное» (chat_id 0) — бот не адресует '
                'этот чат; user-режим закреплений не реализован')
        if not hasattr(self.api, 'unpin_all_chat_messages'):
            raise CommandError('pinned: только bot-режим '
                               '(getChat.pinned_message); user-режим '
                               'не реализован')
        data = self.api.get_chat(chat) or {}
        pinned = data.get('pinned_message')
        if not isinstance(pinned, dict):
            return {'chat_id': chat, 'pinned': None}
        update = _agent_msg({'update_id': 0, 'message': pinned}) or {}
        return {'chat_id': chat,
                'pinned': {'message_id': pinned.get('message_id'),
                           'date': pinned.get('date'),
                           'text': (update.get('text') or '')[:500],
                           'media': update.get('media'),
                           'author': update.get('author')}}

    def op_chat_info(self, req):
        """Информация о чате (п162): бот getChat — полный объект
        Chat; при его ошибке (400/403 — бот не в чате/нет прав) —
        аккаунт владельца (§5.2 rev: read-оп, повтор безопасен):
        chat_to_dict + get_chat_about (Full-сущность: описание —
        в базовых сущностях поля about нет). Bio-дополнение
        (требование владельца 2026-12-28): если результат от бота и
        описания нет (приват-чат — Bot API description не отдаёт), а
        аккаунт доступен — description берётся с аккаунта
        (get_chat_about). Аккаунт запрашивается напрямую: allow-
        список на поиск информации о чате НЕ влияет (бот-путь —
        знание Telegram-стороны, аккаунт-путь — диалоги аккаунта).
        Bot-режим + чат боту недоступен — понятная ошибка. Поле
        account — источник базовых данных. Квитанция:
        _chat_info_view."""
        chat = req.get('chat')
        if chat is None:
            raise CommandError('chat_info: нужен chat')

        def user_call(uapi):
            data = uapi.get_chat(chat)
            about = uapi.get_chat_about(chat)
            if about:
                data['description'] = about
            return data

        try:
            data, account = self._bot_else_user(
                'chat_info', lambda: self.api.get_chat(chat), user_call,
                chat=chat)
        except TelegramError as e:
            # понятная ошибка — только «чат боту недоступен» (400/403)
            # без аккаунта; транзиентные (429/таймаут) и ошибки
            # аккаунта — как есть
            if _bot_cannot(e) and self._route_user_api() is None:
                raise CommandError(
                    f'chat_info: чат {chat} недоступен боту '
                    f'({str(e)[:120]}); user-клиент не подключён — в '
                    'bot-режиме информация только о чатах, где состоит '
                    'бот; для любого чата нужен dual-режим (agent '
                    'status → user_login)') from None
            raise
        data = data or {}
        # Bio-дополнение: база от бота, описания нет (приват-чат) —
        # about с аккаунта. Аккаунт не видит чат (ошибка) — база
        # стоит; account == 'user' — about уже в user_call.
        if account == 'bot' and not data.get('description'):
            uapi = self._route_user_api()
            if uapi is not None:
                try:
                    about = uapi.get_chat_about(chat)
                except Exception:
                    about = ''
                if about:
                    data['description'] = about
        return _chat_info_view(data, account)

    def op_schedule(self, req):
        """Инструмент schedule (п54 v2): задания планировщика —
        задача для харнеса (автономный ход). Только админ (явная
        проверка, как у cd/MCP: неадмин и так получает промпт без
        инструментов, но создавать задания должен только админ —
        решение владельца 2026-12-18).

        add: текст-инструкция + ровно одно расписание (in/at/every);
        chat — строковый id чата (решение 2026-12-21: хранимый ключ);
        пропущен — текущий чат хода (инъекция в сессию чата
        создания). del — отмена по id; list — активные задания.
        reschedule/skip — правка на лету (п79.3/п80, решения
        владельца 2026-12-25): reschedule меняет расписание (in/
        at/every как у add; kind может смениться — новое расписание
        определяет поведение полностью); skip пропускает одно
        срабатывание (interval/recurring — сдвиг на следующий слот,
        once — пометка skipped). Задания в окне доставки/
        подтверждения (pending_delivered) и неактивные для обеих
        операций не видны.
        Квитанции list/add/reschedule/skip содержат when_str —
        человекочитаемую дату срабатывания (решение 2026-12-21).
        Ошибки — CommandError: харнес превратит в строку для
        модели, цикл не падает."""
        if not getattr(self._turn_ctx, '_harness_is_admin', False):
            raise CommandError('schedule доступен только '
                               'администратору')
        sch = self._store.scheduler
        if sch is None:
            raise CommandError('планировщик недоступен: расписание не '
                               'строилось (демон без харнеса?)')
        action = str(req.get('action') or '').strip().lower()
        if action == 'list':
            return self._schedule_list(sch)
        if action == 'del':
            return self._schedule_del(sch, req)
        if action in ('reschedule', 'skip'):
            return self._schedule_edit(sch, req, action)
        if action != 'add':
            raise CommandError(f'неизвестное действие schedule: '
                               f'{action!r} (add|del|list|reschedule|'
                               f'skip)')
        return self._schedule_add(sch, req)

    def op_skip(self, req):
        """op_skip: пропустить отложенную отправку (пометить отправленной)."""
        self._mark_sent()
        return {}

    def op_typing(self, req):
        """op_typing: индикатор «печатает…» в чат. п172:
        «Избранное» (chat_id 0) — Bot API не адресует; индикатор
        от аккаунта владельца (UserApi.send_chat_action)."""
        chat = req['chat']
        if self._saved_messages(chat):
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'typing: «Избранное» (chat_id 0) — индикатор '
                    'только от аккаунта владельца; user-клиент не '
                    'подключён (agent status → user_login)')
            uapi.send_chat_action(chat)
            return {'chat_id': chat, 'action': 'typing',
                    'account': 'user'}
        self.api.send_chat_action(chat)
        return {'chat_id': chat, 'action': 'typing'}

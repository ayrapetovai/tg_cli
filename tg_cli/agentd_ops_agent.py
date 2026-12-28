"""Оперативные op_*-операции демона: статусы, диагностика,
отправка, расписание (OpsAgentMixin).

Перенос дословно из agentd_ops.py (п152, C0302 — размер
модуля); ре-экспорт через фасад agentd_ops.py."""
import json
import os
import threading
import time
from pathlib import Path

from .api import TelegramError
from .commands import CommandError, default_download_dir
from .agentd_interaction import SentExtra
from .agentd_updates import _agent_msg
from .agentd_util import (ASK_TIMEOUT_DEFAULT, ASK_TIMEOUT_MAX,
                          BATCH_CAP, BATCH_OPS, RAW_RING,
                          _bot_cannot)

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
    """Оперативные op_*-операции: статусы, диагностика, отправка, расписание.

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
                   'queued': sum(1 for r in self._run.queue if not r.get('error')),
                   'queued_failed': sum(1 for r in self._run.queue
                                        if r.get('error'))}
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
                    'queued': sum(1 for r in self._run.queue
                                  if not r.get('error'))}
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
        демона). limit — сколько последних (1..RAW_RING, по умолчанию 20).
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
        for r in inbox:
            # п45: сравнение через str (как op_wait/op_sent) — строковый
            # chat/author из batch/сокет-клиента не даёт молчий ноль
            if chat is not None and str(r.get('chat_id')) != str(chat):
                continue
            if author is not None and (str(r.get('author_id'))
                                       != str(author)):
                continue
            if q not in (r.get('text') or '').lower():
                continue
            total += 1
            if len(matches) < limit:
                matches.append({'message_id': r.get('message_id'),
                                'chat_id': r.get('chat_id'),
                                'date': r.get('date'),
                                'author': r.get('author'),
                                'text': (r.get('text') or '')[:120]})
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
            params = {k: v for k, v in o.items() if k != 'op'}
            fn = getattr(self, 'op_' + name, None) if name in BATCH_OPS \
                else None
            if fn is None:
                results.append({'op': name, 'ok': False,
                                'error':
                                    f'операция недоступна в batch: {name}'})
                continue
            try:
                r = dict(fn(params))
                r.setdefault('ok', True)
            except CommandError as e:
                r = {'ok': False, 'error': str(e)}
            except TelegramError as e:
                r = {'ok': False, 'error': str(e)}
            except Exception as e:   # сбой операции не роняет пачку
                r = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
            r['op'] = name
            results.append(r)
        return {'count': len(results), 'results': results}

    def op_poll(self, req):
        """op_poll: выборка апдейтов из очереди демона — под локом."""
        with self.lock:
            read = min(self._inbox.cursor, len(self._inbox.inbox))
            fresh = self._inbox.inbox[read:]
            if fresh:
                self._inbox.cursor = len(self._inbox.inbox)
        out = {'count': len(fresh), 'messages': fresh}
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
                        or any(str(m.get('chat_id')) == str(chat)
                               for m in self._inbox.inbox[start:])):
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

    def op_send(self, req):
        """op_send: отправка сообщения в чат (команда agent send).

        Аккаунт выбирает демон по чату назначения (_send_route,
        решение владельца 2026-12-28): чат владельца — от аккаунта,
        бот-зона — от бота, незнакомый чат — бот первый с фолбэком.
        Квитанция — поле account (кто реально отправил)."""
        chat = req['chat']
        # п119: кнопки-опрос — валидация + inline-клавиатура; кнопки —
        # только бот: user-аккаунт нажатия кнопок не получает, а
        # фолбэк на аккаунт потерял бы клавиатуру — бот финален
        buttons = self._poll_buttons(req)
        route = self._send_route(chat)
        if buttons and route == 'user':
            raise CommandError(
                'send: кнопки — только от бота; чат назначения уходит '
                'от аккаунта владельца, а user-аккаунт нажатия кнопок '
                'не получает')
        # reply_to: плоский параметр схемы тула (модель шлёт плоско)
        # ИЛИ внутри kwargs (CLI --reply-to кладёт туда); API
        # sendMessage его поддерживает (прецедент send_media)
        kwargs = dict(req.get('kwargs') or {})
        if buttons and 'reply_markup' in kwargs:
            raise CommandError(
                'send: buttons и reply_markup одновременно не бывают '
                '(две клавиатуры не склеиваются)')
        reply_to = req.get('reply_to')
        if reply_to is not None:
            kwargs['reply_to'] = reply_to
        if buttons:
            # reply_markup — JSON-строка (транспорт call — urlencode;
            # стиль confirm-кнопок и CLI --buttons)
            kwargs['reply_markup'] = json.dumps(
                {'inline_keyboard': self._poll_rows(buttons)},
                ensure_ascii=False)
        kwargs, need_md = self._md_kwargs(kwargs)
        text = self._md_text(req['text'], need_md)
        if route == 'user':
            # зона аккаунта владельца (@username/+телефон Bot API так
            # не адресует; чат владельца с кем-либо)
            uapi = self._route_user_api()
            if uapi is None:
                why = ('получатель @username/+телефон — так бот не '
                       'адресует' if self._user_peer(chat)
                       else 'чат назначения — не из бот-зоны')
                raise CommandError(
                    f'send: {why}; отправка только от аккаунта '
                    'владельца; user-клиент не подключён (agent '
                    'status → user_login)')
            msg = uapi.send_message(chat, text, **kwargs)
            account = 'user'
        elif buttons:
            # кнопки — бот финален: фолбэк на аккаунт потерял бы
            # клавиатуру
            msg = self.api.send_message(chat, text, **kwargs)
            account = 'bot'
        else:
            msg, account = self._bot_else_user(
                'send',
                lambda: self.api.send_message(chat, text, **kwargs),
                # UserApi: parse_mode 'HTML' маппится, лишние kwargs
                # (reply_markup и пр.) поглощаются — без кнопок
                lambda u: u.send_message(chat, text, **kwargs),
                chat=chat)
        self._mark_sent()
        self._log_sent(chat, msg, req['text'], 'send',
                       SentExtra(reply_to=kwargs.get('reply_to'),
                                 account=account))
        if buttons:
            # п119: реестр опросных клавиатур — нажатие погасит
            # кнопки (_drop_poll_kbd в потоке опроса)
            mid = (msg or {}).get('message_id')
            if mid is not None:
                with self.lock:
                    if len(self._ui._poll_kb) >= self._POLL_KB_CAP:
                        self._ui._poll_kb.pop(next(iter(self._ui._poll_kb)),
                                          None)
                    self._ui._poll_kb[(str(chat), mid)] = True
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                # эхо: текст из ответа API (фолбэк — отправленный);
                # клиент сверяет его со своим — искажения пути видны
                'text': (msg or {}).get('text') or req['text'],
                # кто отправил (авто-маршрутизация §5.2 rev): модель
                # честно доводит это владельцу
                'account': account}

    def op_forward(self, req):
        """Пересылка (forwardMessage) или копия (copyMessage, без шапки).

        Параметры: mode (forward|copy), to — куда, from — откуда,
        mid — номер сообщения-источника.

        Аккаунт выбирает демон по чату назначения (_send_route,
        решение владельца 2026-12-28): forward — бот-зона от бота,
        зона аккаунта — от аккаунта, незнакомый чат — бот первый с
        фолбэком по _bot_cannot. copy — только бот: copyMessage это
        метод Bot API, у аккаунта аналога нет; to — чат зоны аккаунта
        (или @username/+телефон) для copy — ошибка без попыток.
        """
        mode = str(req.get('mode') or 'forward')
        to, frm, mid = req.get('to'), req.get('from'), req.get('mid')
        if to is None or frm is None or mid is None:
            raise CommandError('forward: нужны to (куда), from (откуда), '
                               'mid (номер сообщения)')
        route = self._send_route(to)
        if mode == 'copy' and route == 'user':
            raise CommandError(
                'forward copy: copyMessage — метод Bot API; чат '
                'назначения уходит от аккаунта владельца, у которого '
                'аналога нет — mode=forward')
        if route == 'user':
            if mode == 'copy':
                raise CommandError(
                    'forward copy: получатель @username/+телефон — '
                    'copyMessage это метод Bot API (только id); '
                    'перешли через forward')
            uapi = self._route_user_api()
            if uapi is None:
                why = ('получатель @username/+телефон — так бот не '
                       'адресует' if self._user_peer(to)
                       else 'чат назначения — не из бот-зоны')
                raise CommandError(
                    f'forward: {why}; отправка только от аккаунта '
                    'владельца; user-клиент не подключён (agent '
                    'status → user_login)')
            resp = uapi.forward_message(frm, to, mid)
            account = 'user'
        else:
            def bot_call():
                if mode == 'copy':
                    return self.api.copy_message(frm, to, mid)
                return self.api.forward_message(frm, to, mid)

            def user_call(u):
                return u.forward_message(frm, to, mid)

            resp, account = self._bot_else_user('forward', bot_call,
                                                user_call, chat=to)
        resp = resp if isinstance(resp, dict) else {}
        self._log_sent(to, resp, f'({mode} {frm}:{mid})', 'forward',
                       SentExtra(account=account))
        return {'mode': mode, 'chat_id': to,
                'message_id': resp.get('message_id'),
                'date': resp.get('date'),
                'account': account}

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
            lambda u: u.pin_chat_message(chat, mid),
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
            lambda u: u.unpin_chat_message(chat, mid),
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
        if not hasattr(self.api, 'unpin_all_chat_messages'):
            raise CommandError('pinned: только bot-режим '
                               '(getChat.pinned_message); user-режим '
                               'не реализован')
        data = self.api.get_chat(chat) or {}
        pinned = data.get('pinned_message')
        if not isinstance(pinned, dict):
            return {'chat_id': chat, 'pinned': None}
        d = _agent_msg({'update_id': 0, 'message': pinned}) or {}
        return {'chat_id': chat,
                'pinned': {'message_id': pinned.get('message_id'),
                           'date': pinned.get('date'),
                           'text': (d.get('text') or '')[:500],
                           'media': d.get('media'),
                           'author': d.get('author')}}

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

    def op_send_later(self, req):
        """op_send_later: отложенная отправка (send_at — в расписание)."""
        rec = {'send_at': req['send_at'], 'chat': req['chat'],
               'text': req['text'], 'kwargs': req.get('kwargs') or {},
               'tries': 0}
        with self.lock:
            self._run.queue.append(rec)
            # Реестр (п108.2): обещанная отправка переживает рестарт
            self._rt_save_queue()
        return {'chat_id': rec['chat'], 'send_at': rec['send_at']}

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
        """op_typing: индикатор «печатает…» в чат."""
        chat = req['chat']
        self.api.send_chat_action(chat)
        return {'chat_id': chat, 'action': 'typing'}

    def op_send_media(self, req):
        """op_send_media: отправка медиа-сообщения (kind — тип медиа).

        Аккаунт выбирает демон по чату назначения (_send_route,
        решение владельца 2026-12-28): как у op_send."""
        kind = req.get('kind')
        chat = req['chat']
        src = req['source']
        caption = req.get('caption')
        reply_id = req.get('reply_to')
        silent = bool(req.get('silent'))
        # Подпись не трогаем: send_photo/document/voice не принимают
        # parse_mode ни в Bot API, ни в UserApi — markdown в подписи
        # остался бы plain (как и было); честнее не заявлять разметку
        if kind not in ('photo', 'document', 'voice', 'sticker'):
            raise CommandError(f'неизвестный тип медиа: {kind!r}')
        route = self._send_route(chat)

        def bot_call():
            if kind == 'photo':
                return self.api.send_photo(chat, src, caption,
                                           reply_id, silent)
            if kind == 'document':
                return self.api.send_document(chat, src, caption,
                                              reply_id, silent)
            if kind == 'voice':
                return self.api.send_voice(chat, src, caption,
                                           reply_id, silent)
            return self.api.send_sticker(chat, src, reply_id, silent)

        def user_call(u):
            if kind == 'photo':
                return u.send_photo(chat, src, caption, reply_id, silent)
            if kind == 'document':
                return u.send_document(chat, src, caption, reply_id, silent)
            if kind == 'voice':
                return u.send_voice(chat, src, caption, reply_id, silent)
            return u.send_sticker(chat, src, reply_id, silent)

        if route == 'user':
            # зона аккаунта владельца (@username/+телефон Bot API так
            # не адресует; чат владельца с кем-либо)
            uapi = self._route_user_api()
            if uapi is None:
                why = ('получатель @username/+телефон — так бот не '
                       'адресует' if self._user_peer(chat)
                       else 'чат назначения — не из бот-зоны')
                raise CommandError(
                    f'send_media: {why}; отправка только от аккаунта '
                    'владельца; user-клиент не подключён (agent '
                    'status → user_login)')
            msg, account = user_call(uapi), 'user'
        else:
            msg, account = self._bot_else_user(
                'send_media', bot_call, user_call, chat=chat)
        self._mark_sent()
        self._log_sent(chat, msg, caption or f'[{kind}]', 'media',
                       SentExtra(reply_to=reply_id, media=kind,
                                 account=account))
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                'account': account}

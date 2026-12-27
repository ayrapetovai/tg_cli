"""Операции сокет-протокола демона (op_*) и формат выдачи
(вынесено из agentd.py 2026-12-22 — миксин AgentDaemon).

Диспетчер (_handle_conn) остаётся в agentd.py: op-имена резолвятся
getattr(self, 'op_'+op) — переезд методов не виден протоколу.
Миксин: состояние демона — через self (lock, inbox, счётчики)."""

import os
import json
import re
import time
import threading
import urllib.request
from pathlib import Path

from . import __version__
from . import chathistory
from . import scheduler as scheduler_mod
from .api import TelegramError
from .commands import CommandError, default_download_dir, md_to_html
from .user_api import UserApiError
from .agentd_chathistory_fmt import (CHAT_HISTORY_MEDIA_TYPES,
                                     CHATHISTORY_NO_MATCH_HINT,
                                     _chathistory_text, _fmt_unix,
                                     _regex_matched_fields)
from .agentd_updates import _agent_msg
from .agentd_util import (ASK_TIMEOUT_DEFAULT, ASK_TIMEOUT_MAX, BATCH_CAP,
                          BATCH_OPS, CHATS_DIALOGS_CAP, CONTACTS_CACHE_TTL,
                          CONTACTS_LIMIT_CAP, CONTACTS_LIMIT_DEFAULT,
                          RAW_RING, SENT_ORIGINS, STATUS_MODEL_PROBE_SEC,
                          _USER_STATE_RU, _bot_cannot, _fmt_uptime,
                          _looks_like_caption_error, _rank_contacts)


class OpsAgentMixin:
    """Оперативные op_*-операции: статусы, диагностика, отправка, расписание.

    Перенос из OpsMixin (R0904 — п150); приватные хелперы — в OpsMixin."""

    def op_status(self, req):
        with self.lock:
            unread = max(0, len(self.inbox)
                         - min(self.cursor, len(self.inbox)))
            out = {'pid': os.getpid(),
                   'started': self.started,
                   'received': self.received, 'unread': unread,
                   'mode': self.mode,
                   'strangers': len(self.strangers),
                   'stranger_ok': sorted(self.stranger_ok),
                   'fails': self.fails, 'last_error': self.last_error,
                   'dropped': self.dropped,
                   'harness_dropped': self.harness_dropped,
                   'queued': sum(1 for r in self.queue if not r.get('error')),
                   'queued_failed': sum(1 for r in self.queue
                                        if r.get('error'))}
            if self.filt_allow:
                out['allow'] = sorted(self.filt_allow)
            if self.scheduler is not None:
                try:
                    out['schedule'] = self.scheduler.status_summary()
                except Exception:
                    pass
            if self.owner_id:
                out['owner_id'] = self.owner_id
            if self.banned:
                out['banned'] = sorted(self.banned)
            if self.hacks:
                out['hacks'] = dict(self.hacks)
            if self.spam_drops:
                out['spam_drops'] = dict(self.spam_drops)   # п20
            if self.interrupt_info:
                det = dict(self.interrupt_info)
                det['flag'] = self.interrupt   # ещё не потреблён poll/wait
                out['interrupt'] = det
            if self.harness is not None:
                out['harness'] = self._status_harness()
            if self.cfg.user_login_enabled:
                out['user_login'] = self._status_user_login()
            mcp = getattr(self, '_mcp', None)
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
                    'uptime': int(time.time() - self.started),
                    'mode': self.mode, 'received': self.received,
                    'dropped': self.dropped, 'fails': self.fails,
                    'last_error': self.last_error,
                    'inbox_count': len(self.inbox),
                    'inbox_bytes': self.inbox_bytes,
                    'queued': sum(1 for r in self.queue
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
            ring = list(self.raw_ring)[-limit:]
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
            fid = self.media_index.get(key)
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
            inbox = list(self.inbox)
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
        with self.lock:
            read = min(self.cursor, len(self.inbox))
            fresh = self.inbox[read:]
            if fresh:
                self.cursor = len(self.inbox)
        out = {'count': len(fresh), 'messages': fresh}
        with self.lock:
            # флаг прерывания: доезжает квитанцией и потребляется здесь
            if self.interrupt:
                self.interrupt = False
                out['interrupt'] = True
                if self.interrupt_info:
                    out['interrupt_detail'] = dict(self.interrupt_info)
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
            start = min(self.cursor, len(self.inbox))
            timed_out = True
            while True:
                if len(self.inbox) > start and (
                        chat is None
                        or any(str(m.get('chat_id')) == str(chat)
                               for m in self.inbox[start:])):
                    timed_out = False
                    break
                if self.stop_event.is_set() or time.time() >= deadline:
                    break
                self.cond.wait(min(0.3, max(0.05, deadline - time.time())))
            fresh = self.inbox[start:]
            if fresh:
                self.cursor = len(self.inbox)
        out = {'timed_out': timed_out, 'count': len(fresh),
               'messages': fresh}
        with self.lock:
            # флаг прерывания: доезжает квитанцией и потребляется здесь
            if self.interrupt:
                self.interrupt = False
                out['interrupt'] = True
                if self.interrupt_info:
                    out['interrupt_detail'] = dict(self.interrupt_info)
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
        if self.harness is None:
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
        aid = str(self.owner_id) if self.owner_id else str(chat_id)
        is_admin = aid == self.owner_id
        self.log.info('harness: ask-запрос чат=%s длина=%s админ=%s',
                      chat_id, len(text), is_admin)
        self._harness_q.put((str(chat_id), {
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
        chat = req['chat']
        account_pref = self._account_pref(req, 'send')
        # п119: кнопки-опрос — валидация + inline-клавиатура; гейт
        # бота: user-аккаунт нажатия кнопок не получает, а фолбэк
        # auto на аккаунт потерял бы клавиатуру — бот финален
        buttons = self._poll_buttons(req)
        if buttons:
            if account_pref == 'user':
                raise CommandError(
                    'send: кнопки — только от бота (user-аккаунт '
                    'нажатия кнопок не получает)')
            account_pref = 'bot'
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
        if account_pref == 'bot' and self._user_peer(chat):
            raise CommandError(
                'send: получатель @username/+телефон — так бот не '
                'адресует; нужен аккаунт владельца (account="user")')
        if self._user_peer(chat):
            # @username/+телефон — Bot API так не адресует: аккаунт
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'send: получатель @username/+телефон — только от '
                    'аккаунта владельца; user-клиент не подключён '
                    '(agent status → user_login)')
            msg = uapi.send_message(chat, text, **kwargs)
            account = 'user'
        else:
            msg, account = self._bot_else_user(
                'send',
                lambda: self.api.send_message(chat, text, **kwargs),
                # UserApi: parse_mode 'HTML' маппится, лишние kwargs
                # (reply_markup и пр.) поглощаются — без кнопок
                lambda u: u.send_message(chat, text, **kwargs),
                chat=chat, account_pref=account_pref)
        self._mark_sent()
        self._log_sent(chat, msg, req['text'], 'send',
                       kwargs.get('reply_to'), account=account)
        if buttons:
            # п119: реестр опросных клавиатур — нажатие погасит
            # кнопки (_drop_poll_kbd в потоке опроса)
            mid = (msg or {}).get('message_id')
            if mid is not None:
                with self.lock:
                    if len(self._poll_kb) >= self._POLL_KB_CAP:
                        self._poll_kb.pop(next(iter(self._poll_kb)),
                                          None)
                    self._poll_kb[(str(chat), mid)] = True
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

        Авто-маршрутизация (§5.2 rev): forward — бот первый, 400/403
        (нет доступа/прав) — фолбэк на аккаунт владельца; to —
        @username/+телефон — сразу аккаунт (Bot API так не адресует).
        copy — только бот: copyMessage это метод Bot API, у аккаунта
        аналога нет (UserApi.copy_message честно отказывает), поэтому
        username/телефон-получатель для copy — ошибка без попыток.
        """
        mode = str(req.get('mode') or 'forward')
        to, frm, mid = req.get('to'), req.get('from'), req.get('mid')
        if to is None or frm is None or mid is None:
            raise CommandError('forward: нужны to (куда), from (откуда), '
                               'mid (номер сообщения)')
        account_pref = self._account_pref(req, 'forward')
        if account_pref == 'bot' and self._user_peer(to):
            raise CommandError(
                'forward: получатель @username/+телефон — так бот не '
                'адресует; нужен аккаунт владельца (account="user")')
        if mode == 'copy' and account_pref == 'user':
            raise CommandError(
                'forward copy: copyMessage — метод Bot API; у аккаунта '
                'владельца аналога нет — mode=forward или account=bot')
        if self._user_peer(to):
            if mode == 'copy':
                raise CommandError(
                    'forward copy: получатель @username/+телефон — '
                    'copyMessage это метод Bot API (только id); '
                    'перешли через forward')
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'forward: получатель @username/+телефон — только от '
                    'аккаунта владельца; user-клиент не подключён '
                    '(agent status → user_login)')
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
                                                user_call, chat=to,
                                                account_pref=account_pref)
        resp = resp if isinstance(resp, dict) else {}
        self._log_sent(to, resp, f'({mode} {frm}:{mid})', 'forward',
                       account=account)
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

    def op_send_later(self, req):
        rec = {'send_at': req['send_at'], 'chat': req['chat'],
               'text': req['text'], 'kwargs': req.get('kwargs') or {},
               'tries': 0}
        with self.lock:
            self.queue.append(rec)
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
        if not getattr(self, '_harness_is_admin', False):
            raise CommandError('schedule доступен только '
                               'администратору')
        sch = self.scheduler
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
        self._mark_sent()
        return {}

    def op_typing(self, req):
        chat = req['chat']
        self.api.send_chat_action(chat)
        return {'chat_id': chat, 'action': 'typing'}

    def op_send_media(self, req):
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
        account_pref = self._account_pref(req, 'send_media')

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

        if account_pref == 'bot' and self._user_peer(chat):
            raise CommandError(
                'send_media: получатель @username/+телефон — так бот не '
                'адресует; нужен аккаунт владельца (account="user")')
        if self._user_peer(chat):
            # @username/+телефон — Bot API так не адресует: аккаунт
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'send_media: получатель @username/+телефон — только '
                    'от аккаунта владельца; user-клиент не подключён '
                    '(agent status → user_login)')
            msg, account = user_call(uapi), 'user'
        else:
            msg, account = self._bot_else_user(
                'send_media', bot_call, user_call, chat=chat,
                account_pref=account_pref)
        self._mark_sent()
        self._log_sent(chat, msg, caption or f'[{kind}]', 'media',
                       reply_id, media=kind, account=account)
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                'account': account}


class OpsDataMixin:
    """op_*-операции контента и аудита: медиа, опросы, правка, модерация, история, статистика.

    Перенос из OpsMixin (R0904 — п150)."""

    def op_send_poll(self, req):
        """Нативный опрос Telegram (п138; п140 — актуализация под Bot
        API 10.5: options InputPollOption, correct_option_ids массив,
        опции 1–12, open_period/close_date до 2628000 с, reply_parameters,
        allows_multiple_answers/shuffle_options/hide_results_until_closes/
        allows_revoting/explanation/description): Bot API sendPoll —
        голосование со встроенным подсчётом. Бот финален (прецедент
        п119-кнопок: user-аккаунт голосов Bot API не получает; отправка
        опроса от имени аккаунта — v2, не реализована). Голоса боту НЕ
        доставляются — результаты читает аккаунт владельца
        (op_poll_results). Квитанция: {chat_id, message_id, date,
        account, options} — message_id нужен для survey_results.
        """
        chat = self._poll_chat_target(req)
        question = str(req.get('question') or '').strip()
        if not question:
            raise CommandError('send_poll: не указан вопрос опроса')
        if len(question) > self._POLL_QUESTION_MAX:
            raise CommandError(
                f'send_poll: вопрос слишком длинный ({len(question)} '
                f'симв.; лимит {self._POLL_QUESTION_MAX})')
        options = self._poll_options(req)
        quiz = bool(req.get('quiz'))
        multiple_flag = bool(req.get('allows_multiple_answers'))
        # п140 (Bot API 10.5): correct_option_ids — перенос дословный
        # в _poll_correct_ids
        correct_ids = self._poll_correct_ids(req, quiz, multiple_flag,
                                             len(options))
        # п140: open_period/close_date — перенос дословный в
        # _poll_period
        open_period, close_date = self._poll_period(req)
        # п140: пояснение викторины (quiz) и описание опроса —
        # перенос дословный в _poll_texts
        explanation, description = self._poll_texts(req, quiz)
        revote = req.get('allows_revoting')
        reply_to = req.get('reply_to')
        msg = self.api.send_poll(
            chat, question, options,
            is_anonymous=bool(req.get('is_anonymous', True)),
            quiz=quiz, correct_option_ids=correct_ids,
            open_period=open_period, close_date=close_date,
            reply_to=reply_to, silent=bool(req.get('silent')),
            multiple=multiple_flag,
            shuffle=bool(req.get('shuffle_options')),
            hide_results=bool(req.get('hide_results_until_closes')),
            revote=None if revote is None else bool(revote),
            explanation=explanation, description=description)
        self._mark_sent()
        self._log_sent(chat, msg, f'[опрос] {question}', 'poll',
                       reply_to, media='poll', account='bot')
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                'account': 'bot',
                'options': len(options)}

    def op_poll_results(self, req):
        """Результаты опроса через аккаунт владельца (п138): Bot API
        не доставляет боту голоса — читает MTProto-аккаунт (dual-режим;
        user-клиент подключён). Чистый bot-режим — честная ошибка.
        Квитанция — словарь user_api.poll_results: {question, options,
        votes, total_voters, closed, public_voters, quiz, solution?}.
        """
        chat = req.get('chat')
        if chat is None:
            raise CommandError('poll_results: не указан chat')
        mid = req.get('message_id')
        if mid is None:
            raise CommandError('poll_results: не указан message_id')
        uapi = self._route_user_api()
        if uapi is None:
            raise CommandError(
                'poll_results: результаты читает аккаунт владельца — '
                'user-клиент не подключён (agent status → user_login); '
                'Bot API голоса опросов боту не доставляет')
        return uapi.poll_results(chat, mid)

    def op_edit(self, req):
        """Правка отправленного: текст — editMessageText; медиа-сообщение
        (фото/видео/документ с подписью) Telegram не даёт править как
        текст («message can't be edited») — фолбэк на editMessageCaption
        (править подпись). Прочие ошибки проходят наверх как есть.

        Авто-маршрутизация (§5.2 rev): бот правит только свои сообщения;
        400/403 (не его сообщение / нет прав) — фолбэк на аккаунт
        владельца (правит свои в любом чате)."""
        chat, mid = req['chat'], req['mid']
        kwargs, need_md = self._md_kwargs(req.get('kwargs') or {})
        text = self._md_text(req['text'], need_md)

        def bot_call():
            try:
                return self.api.edit_message_text(chat, mid, text,
                                                  **kwargs)
            except TelegramError as e:
                if not _looks_like_caption_error(e):
                    raise
                cap_kwargs = {k: v for k, v in kwargs.items()
                              if k != 'reply_markup'}
                return self.api.edit_message_caption(chat, mid, text,
                                                     **cap_kwargs)

        def user_call(u):
            try:
                return u.edit_message_text(chat, mid, text, **kwargs)
            except UserApiError:
                return u.edit_message_caption(chat, mid, text, **kwargs)

        msg, account = self._bot_else_user('edit', bot_call, user_call,
                                           chat=chat)
        self._log_sent(chat, msg, req['text'], 'edit', account=account)
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id', mid),
                'date': (msg or {}).get('date'),
                'account': account}

    def op_delete(self, req):
        chat, mid = req['chat'], req['mid']
        # Авто-маршрутизация (§5.2 rev): нет прав бота (400/403 — чужое
        # сообщение в группе без админки) — фолбэк на аккаунт владельца
        _, account = self._bot_else_user(
            'delete',
            lambda: self.api.delete_message(chat, mid),
            lambda u: u.delete_message(chat, mid),
            chat=chat)
        # Метка в истории чата (решение владельца 2026-12-19, пункт 5):
        # удаление БОТОМ помечается deleted_at — запись ФИЗИЧЕСКИ не
        # удаляется и остаётся в поиске с меткой «[удалено: время]».
        # Bot API событий об удалениях чужих сообщений не передаёт
        # (сверено с чейнджлогом) — хук покрывает удаления самого бота;
        # внешние удаления в bot-режиме не обнаружимы (ограничение
        # принято владельцем 2026-12-19). Харнес выключен — стора нет.
        if self._chathistory is not None:
            self._chathistory.mark_deleted(chat, mid)
        return {'chat_id': chat, 'message_id': mid, 'account': account}

    def op_react(self, req):
        chat, mid, emoji = req['chat'], req['mid'], req['emoji']
        # Авто-маршрутизация (§5.2 rev): 400/403 — фолбэк на аккаунт
        _, account = self._bot_else_user(
            'react',
            lambda: self.api.set_message_reaction(chat, mid, emoji),
            lambda u: u.set_message_reaction(chat, mid, emoji),
            chat=chat)
        # Аудит (запрос владельца 2026-12-22): до этого в logs.jsonl
        # попадала только фолбэк-маршрутизация — успешная реакция
        # ботом не оставляла следа (у send есть _log_sent). Строка —
        # при КАЖДОЙ реакции, независимо от пути (бот/аккаунт)
        self.log.info('react: чат=%s сообщение=%s эмодзи=%s '
                      'аккаунт=%s', chat, mid, emoji, account)
        return {'chat_id': chat, 'message_id': mid, 'reaction': emoji,
                'account': account}

    def op_flag(self, req):
        """Регистрация попытки промпт-хака: счётчик + бан при превышении."""
        author = str(req.get('author') or '').strip()
        if not author:
            raise CommandError('не указан автор')
        if author == self.owner_id:
            raise CommandError(f'{author} — владелец: флаг не ставится')
        reason = req.get('reason')
        self.log.info('промпт-хак: флаг author=%s причина=%r', author, reason)
        thr = self.cfg.hack_ban_threshold
        with self.lock:
            self.hacks[author] = self.hacks.get(author, 0) + 1
            if thr is not None and self.hacks[author] > thr \
                    and author not in self.banned:
                self.banned.add(author)
                # Событие бана в общий лог: строка бана + хвост
                # последних сообщений автора (обрезаны до 500 симв.)
                self.log.warning('промпт-хак: бан author=%s порог=%s',
                                 author, thr)
                tail_limit = self.cfg.ban_log_messages
                if tail_limit > 0:
                    tail = [m for m in reversed(self.inbox)
                            if str(m.get('author_id')) == author
                            ][:tail_limit]
                    for m in reversed(tail):
                        text = str(m.get('text') or '')[:500]
                        self.log.warning('бан хвост: author=%s mid=%s '
                                         'текст=%r',
                                         author, m.get('message_id'), text)
            # Реестр (п108.2): счётчик и бан переживают рестарт
            self._rt_save_hacks()
        return {'flagged': author, 'reason': reason}

    def op_allow_stranger(self, req):
        author = str(req.get('author') or '').strip()
        if not author:
            raise CommandError('не указан автор')
        with self.lock:
            if author not in self.stranger_ok:
                self.stranger_ok.add(author)
                # Реестр (п108.2): разрешение переживает рестарт
                self._rt_save_strangers()
        self.log.info('незнакомец разрешён: author=%s', author)
        return {'allowed': author}

    def op_whitelist(self, req):
        """Белый список на лету (PROPOSALS.md п19): add/del ID автора в
        filt_allow памяти демона. Конфиг пишет клиент (agent
        whitelist-add/del) — демон только память, перечитывания конфига
        на лету нет (решение владельца 2026-12-18). Режим open:
        список не используется — отказ."""
        action = str(req.get('action') or '').strip().lower()
        author = str(req.get('id') or '').strip()
        if action not in ('add', 'del'):
            raise CommandError('whitelist: action — add или del')
        if not author:
            raise CommandError('whitelist: не указан id')
        if self.mode == 'open':
            raise CommandError(
                'whitelist: список не используется (режим open — '
                'белый список не задан)')
        with self.lock:
            if action == 'add':
                if author in self.filt_allow:
                    return {'ok': True, 'action': 'add', 'id': author,
                            'noop': True}
                self.filt_allow.add(author)
                added = True
            else:
                if author not in self.filt_allow:
                    raise CommandError(f'whitelist: id {author} не в '
                                       'списке')
                self.filt_allow.discard(author)
                added = False
            snapshot = sorted(self.filt_allow)
        self.log.info('белый список на лету: %s id=%s → %s',
                      'добавлен' if added else 'удалён', author, snapshot)
        return {'ok': True, 'action': action, 'id': author,
                'allow': snapshot}

    def op_strangers(self, req):
        with self.lock:
            return {'strangers': [{'author_id': a, 'name': e['name'],
                                   'first_seen': e['first_seen']}
                                  for a, e in self.strangers.items()],
                    'allowed': sorted(self.stranger_ok)}

    def op_chats(self, req):
        """Чаты: бот-стор (inbox) + диалоги аккаунта владельца.

        Dual-режим (§5.2 rev): chats — одна тулза на оба источника.
        chats — чаты бот-потока (стор inbox: всего/непрочитанных);
        dialogs — диалоги аккаунта владельца (UserApi.get_dialogs:
        id/название/тип/непрочитанные), поле есть только при
        подключённом user-клиенте. total_unread — по бот-потоку.
        """
        with self.lock:
            lines = list(self.inbox)
            read = min(self.cursor, len(lines))
        by_chat = {}
        for i, d in enumerate(lines):
            cid = d.get('chat_id')
            e = by_chat.setdefault(str(cid), {'chat_id': cid,
                                              'title': d.get('chat') or '',
                                              'total': 0, 'unread': 0})
            e['total'] += 1
            if not e['title'] and d.get('chat'):
                e['title'] = d['chat']
            if i >= read:
                e['unread'] += 1
        chats_list = sorted(by_chat.values(),
                            key=lambda e: (-e['unread'], str(e['chat_id'])))
        out = {'total_unread': sum(e['unread'] for e in chats_list),
               'chats': chats_list}
        uapi = self._route_user_api()
        if uapi is not None:
            try:
                out['dialogs'] = uapi.get_dialogs(limit=CHATS_DIALOGS_CAP)
            except Exception:
                # аккаунт недоступен (сеть/FloodWait исчерпан) — бот-
                # часть остаётся честной, dialogs опускаем
                self.log.warning('chats: диалоги аккаунта не получены',
                                 exc_info=True)
        return out

    def op_contacts(self, req):
        """Адресная книга аккаунта владельца (срез «контакты»,
        одобрение владельца 2026-12-20): UserApi.get_contacts (MTProto
        contacts.GetContacts) — гибрид: кеш в демоне с TTL
        (CONTACTS_CACHE_TTL) + fresh=true (живой вызов), поиск по
        релевантности (_rank_contacts).

        fresh=true или кеш протух — живой запрос к Telegram (кеш
        обновляется); иначе — кеш (сеть не трогается). query — поиск
        по релевантности. Только админ (персональные данные третьих
        лиц — явный страж, как у cd/save_media). Аккаунт не
        подключён — честная ошибка; сбой живого вызова — наверх
        (устаревший кеш при ошибке не отдаём)."""
        if not getattr(self, '_harness_is_admin', False):
            raise CommandError('contacts доступен только '
                               'администратору')
        uapi = self._route_user_api()
        if uapi is None:
            raise CommandError(
                'contacts: только аккаунт владельца; user-клиент не '
                'подключён (agent status → user_login)')
        fresh = bool(req.get('fresh'))
        now = time.time()
        cache = getattr(self, '_contacts_cache', None)
        if (not fresh and cache is not None
                and now - cache['at'] < CONTACTS_CACHE_TTL):
            items = cache['items']
            cached = True
            age = now - cache['at']
        else:
            items = uapi.get_contacts()
            self._contacts_cache = {'at': time.time(), 'items': items}
            cached = False
            age = 0.0
        try:
            limit = (int(req['limit']) if req.get('limit') is not None
                     else CONTACTS_LIMIT_DEFAULT)
        except (TypeError, ValueError):
            raise CommandError(
                'contacts: limit должен быть целым числом') from None
        limit = max(1, min(limit, CONTACTS_LIMIT_CAP))
        query = str(req.get('query') or '').strip()
        out = {'total': len(items), 'cached': cached,
               'cache_age_sec': int(age), 'limit': limit}
        if query:
            hits = _rank_contacts(items, query, limit)
            out['query'] = query
            out['matched'] = len(hits)
            out['items'] = hits
        else:
            out['items'] = items[:limit]
        return out

    def op_export_records(self, req):
        chat = str(req.get('chat'))
        with self.lock:
            recs = [d for d in self.inbox
                    if str(d.get('chat_id')) == chat]
        return {'records': recs}

    def op_sent(self, req):
        """Журнал исходящих (п43): хвост sent_log — что демон
        отправлял в чаты (диагностика доставки).

        limit — сколько последних записей (1..200, по умолчанию 50);
        chat — фильтр по ID чата (сравнение через str — устойчиво к
        batch/сокет-клиентам, как у op_wait); origin — фильтр по пути
        отправки (SENT_ORIGINS; неизвестный — ошибка с перечнем).
        Квитанция: {count, messages} — новые сверху. Журнал в ОЗУ:
        стирается при рестарте демона.
        """
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError('sent: limit — целое число') from None
        limit = max(1, min(limit, 200))
        chat = req.get('chat')
        origin = req.get('origin')
        if origin is not None:
            origin = str(origin)
            if origin not in SENT_ORIGINS:
                raise CommandError(
                    f'sent: неизвестный origin: {origin!r} (допустимы: '
                    + ', '.join(sorted(SENT_ORIGINS)) + ')')
        with self.lock:
            log = list(self.sent_log)
        if chat is not None:
            cs = str(chat)
            log = [r for r in log if str(r.get('chat_id')) == cs]
        if origin is not None:
            log = [r for r in log if r.get('origin') == origin]
        tail = log[-limit:]
        return {'count': len(tail), 'messages': list(reversed(tail))}

    def op_history(self, req):
        """История чата (персистентный аудит chat_history.db) —
        чтение для CLI (agent chat-history). В отличие от тула
        chat_history (форматированная строка для LLM), квитанция —
        структура: {count, total, messages} — новые сверху; total —
        всего совпадений под фильтрами (диагностика: «count ==
        limit» иначе неоднозначно). Поля записи: id (внутренний —
        курсор before_id), date, chat_id, message_id, author,
        author_id, out (исходящее ли — Telegram не отдаёт боту его
        собственные сообщения, их пишет демон), origin (путь
        отправки), deleted_at, text — ПОЛНЫЙ текст (аудит; кап
        1000 — только выдача тула), фолбэк на транскрипт
        голосовых. Фильтры (LLM-ревью 2026-12-20): reply_to — номер
        сообщения, на который был ответ; media — тип медиа или
        'any'; before_id — курсор пагинации (id < before_id);
        regex — query как регулярное выражение (регистр не важен,
        битый паттерн — CommandError; слишком сложный паттерн —
        отказ до запуска матча → CommandError, ReDoS-страховка).
        Харнес выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        query = req.get('query')
        query = str(query) if query is not None else None
        author = req.get('author')
        author = str(author) if author is not None else None
        since = self._chathistory_arg_time(req, 'since', prefix='history')
        until = self._chathistory_arg_time(req, 'until', prefix='history')
        reply_to = self._chathistory_arg_int(req, 'reply_to',
                                             prefix='history')
        before_id = self._chathistory_arg_int(req, 'before_id',
                                              prefix='history')
        media = self._chathistory_arg_media(req, prefix='history')
        regex = bool(req.get('regex'))
        if regex and query:
            try:
                re.compile(query)
            except re.error as e:
                raise CommandError(
                    f'history: regex — битый паттерн: {e}') from None
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError(
                'history: limit — целое число') from None
        limit = max(1, min(limit, chathistory.SEARCH_LIMIT_CAP))
        try:
            rows = self._chathistory.search(
                query=query, chat=req.get('chat'), author=author,
                since=since, until=until, limit=limit, reply_to=reply_to,
                media=media, before_id=before_id, regex=regex)
            total = self._chathistory.count(
                query=query, chat=req.get('chat'), author=author,
                since=since, until=until, reply_to=reply_to,
                media=media, before_id=before_id, regex=regex)
        except (chathistory.RegexTimeout,
                chathistory.RegexTooComplex):
            # ReDoS-страховка: модель/CLI видят отказ (тайм-аут или
            # предрегуляную отсечку сложного паттерна), а не пустую
            # выдачу (решение владельца 2026-12-20; сообщение —
            # решение владельца 2026-12-21: достаточно тайм-аутного)
            raise CommandError(
                f'history: regex — тайм-аут '
                f'({chathistory.REGEX_TIMEOUT_SEC:g} с): паттерн '
                'слишком сложный — упрости его или сузь фильтры '
                '(chat/since/until)') from None
        messages = []
        for date, cid, mid, auth, deleted_at, raw, rid in rows:
            try:
                rec = json.loads(raw)
            except (ValueError, TypeError):
                rec = {}
            aid = rec.get('author_id')
            messages.append({
                # id — внутренний (курсор before_id для пагинации;
                # решение 2026-12-20 — курсор по внутреннему id,
                # message_id уникален только внутри чата)
                'id': rid,
                'date': date, 'chat_id': cid, 'message_id': mid,
                'author': auth,
                # ID строкой в обоих направлениях: входящие приходят
                # строкой (_agent_msg), исходящие — число из getMe;
                # диагностика сравнивает/фильтрует — типы равны
                'author_id': str(aid) if aid is not None else None,
                'out': bool(rec.get('out')),
                'origin': rec.get('origin'),
                'deleted_at': deleted_at,
                'text': str(rec.get('text') or rec.get('transcript')
                            or '')})
        return {'count': len(messages), 'total': total,
                'messages': messages}

    def op_sessions(self, req):
        """Сессии харнеса: у каких чатов есть диалог (число сообщений
        истории). п101: в групповых чатах сессия на АВТОРА — ключ
        «chat_id:author_id» разбирается на chat_id и author_id
        (модель видит состав сессий группы). Харнес выключен —
        честная ошибка."""
        if self.harness is None:
            raise CommandError('харнес не запущен (harness.enabled=false)')
        sessions = self.harness.sessions.chats()
        out = []
        for cid, s in sorted(sessions.items(), key=lambda kv: str(kv[0])):
            ks = str(cid)
            if ':' in ks:
                chat_k, author_k = ks.split(':', 1)
            else:
                chat_k, author_k = ks, None
            entry = {'chat_id': chat_k, 'messages': len(s.history)}
            if author_k is not None:
                entry['author_id'] = author_k
            out.append(entry)
        return {'sessions': out}

    def op_session_history(self, req):
        """История сессии харнеса: чтение чужого диалога («админу все
        сообщения и все истории»). limit — хвост истории (1..500, по
        умолчанию 50). Ключ сессии — как в sessions: chat_id; в
        групповых чатах (п101) — «chat_id:author_id»."""
        if self.harness is None:
            raise CommandError('харнес не запущен (harness.enabled=false)')
        cid = req.get('chat')
        if cid is None:
            raise CommandError('session_history: нужен chat')
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 500))
        sessions = self.harness.sessions.chats()
        s = sessions.get(str(cid))
        if s is None:
            raise CommandError(f'сессии для чата {cid} нет')
        hist = [dict(m) for m in s.history]
        return {'chat': cid, 'count': len(hist), 'messages': hist[-limit:]}

    def op_chat_history(self, req):
        """Поиск по персистентной истории чата (chat_history.db).

        HARNESS.md «Персистентная история чата» (решение владельца
        2026-12-19). В отличие от export_records (inbox — ОЗУ, горячее
        окно внешнего агента), история переживает рестарт демона
        и /wipe. Тулз только админский (гейт harness.handle:
        tools=None у неадмина), поэтому chat не указан — поиск по
        всем чатам (аудит «админу все», как session_history).

        Аргументы: query — подстрока в сообщениях (регистр не важен,
        включая кириллицу); chat — фильтр по чату (id); author —
        фильтр по автору: имя (регистр не важен) или ID (решение
        владельца 2026-12-20); since/until —
        unix-время (date >= since, date <= until); limit — потолок
        выдачи (1..200, по умолчанию 50). Фильтры пагинации и
        медиа (LLM-ревью 2026-12-20): reply_to — номер сообщения,
        на который был ответ; media — тип медиа или 'any';
        before_id — курсор: записи старше внутреннего id (в
        выдаче упёрся в limit — футер с курсором следующей
        страницы); regex — query как регулярное выражение (регистр
        не важен; в выдаче помечается, какое поле сматчилось; битый
        паттерн — CommandError; слишком сложный паттерн — отказ до
        запуска матча → CommandError, ReDoS-страховка). Выдача —
        построчно: дата, чат,
        автор, message_id, текст (кап CHATHISTORY_TEXT_CAP
        символов); удалённым сообщениям — метка «[удалено: время]»
        (запись физически НЕ удалена); исходящим (ответы бота —
        Telegram не отдаёт их в getUpdates, их пишет демон) —
        «[исх.]» у автора. Явный chat и ноль записей (стор и live) —
        подсказка CHATHISTORY_NO_MATCH_HINT: поиск без chat (по всем
        чатам). Харнес выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        query = req.get('query')
        query = str(query) if query is not None else None
        author = req.get('author')
        author = str(author) if author is not None else None
        since = self._chathistory_arg_time(req, 'since')
        until = self._chathistory_arg_time(req, 'until')
        reply_to = self._chathistory_arg_int(req, 'reply_to')
        before_id = self._chathistory_arg_int(req, 'before_id')
        media = self._chathistory_arg_media(req)
        regex = bool(req.get('regex'))
        if regex and query:
            try:
                re.compile(query)
            except re.error as e:
                raise CommandError(
                    f'chat_history: regex — битый паттерн: {e}') from None
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError(
                'chat_history: limit — целое число') from None
        limit = max(1, min(limit, chathistory.SEARCH_LIMIT_CAP))
        try:
            rows = self._chathistory.search(
                query=query, chat=req.get('chat'), author=author,
                since=since, until=until, limit=limit, reply_to=reply_to,
                media=media, before_id=before_id, regex=regex)
        except (chathistory.RegexTimeout,
                chathistory.RegexTooComplex):
            # ReDoS-страховка: модель видит отказ (тайм-аут или
            # предрегуляную отсечку сложного паттерна), а не пустую
            # выдачу (решение владельца 2026-12-20; сообщение —
            # решение владельца 2026-12-21: достаточно тайм-аутного)
            raise CommandError(
                f'chat_history: regex — тайм-аут '
                f'({chathistory.REGEX_TIMEOUT_SEC:g} с): паттерн '
                'слишком сложный — упрости его или сузь фильтры '
                '(chat/since/until)') from None
        # Live-ветка (§5.2 rev): явный чат без записей в сторе бота —
        # выгрузка истории с аккаунта владельца. Воспроизводимы
        # клиентски только базовые фильтры (query/author/since/
        # until): пагинация (before_id), медиа и regex — концепции
        # персистентного стора, при них live не подключаем.
        # Условие вынесено в имя (п149): длинный BoolOp в тесте if —
        # R0916; поведение идентично (and-короткое замыкание).
        can_attach_live = (not rows and req.get('chat') is not None
                           and not regex and before_id is None
                           and reply_to is None and media is None)
        if can_attach_live:
            live = self._chat_history_live(req.get('chat'), query,
                                           author, since, until, limit)
            if live is not None:
                return live
        return self._format_chathistory(rows, query, req.get('chat'),
                                        author, limit,
                                        reply_to=reply_to, media=media,
                                        before_id=before_id,
                                        regex=query if regex else None)

    def op_stats(self, req):
        """Агрегаты истории чата (сокет-оп — CLI agent chat-stats):
        GROUP BY автор/день + фильтры chat/since/until. Квитанция —
        структура: {group_by, total_records, groups:[{key, count,
        chars, words}]}. Харнес выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        group_by, chat, since, until, limit = \
            self._stats_args(req, 'stats')
        groups = self._chathistory.stats(group_by=group_by, chat=chat,
                                         since=since, until=until,
                                         limit=limit)
        total = self._chathistory.count(chat=chat, since=since,
                                        until=until)
        return {'group_by': group_by, 'total_records': total,
                'groups': groups}

    def op_chat_stats(self, req):
        """Агрегаты истории чата (тулз chat_stats — для модели):
        таблица построчно «ключ: N записей, X симв., Y слов» +
        заголовок с группировкой и фильтрами. В отличие от
        chat_history (список записей) — сводные данные. Харнес
        выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        group_by, chat, since, until, limit = \
            self._stats_args(req, 'chat_stats')
        groups = self._chathistory.stats(group_by=group_by, chat=chat,
                                         since=since, until=until,
                                         limit=limit)
        return self._format_chathistory_stats(groups, group_by, chat,
                                              since, until, limit)


class OpsMixin(OpsAgentMixin, OpsDataMixin):
    """Миксин AgentDaemon: методы работают с состоянием демона через self."""

    # ---- п119: кнопки-опрос send-тула (решение владельца ----------
    # 2026-12-25): метка кнопки — число (1–99) или одна буква
    # (латиница/кириллица); стиль «варианты в тексте, номера в
    # кнопках»; потолок числа кнопок; ряды клавиатуры демон
    # раскладывает сам (дополнение владельца: много кнопок —
    # несколько рядов, поровну; уточнение владельца 2026-12-25:
    # потолок ряда — 5, метки короткие — в ряд влезает больше
    # четырёх); реестр опросных клавиатур — для гашения после
    # ответа (_drop_poll_kbd).
    _POLL_BUTTONS_MAX = 10
    _POLL_ROW_MAX = 5
    _POLL_KB_CAP = 100      # записей реестра (старые вытесняются)
    _POLL_LABEL_RE = re.compile(r'^\d{1,2}$|^[A-Za-zА-Яа-яЁё]$')
    # п138/п140: лимиты Bot API sendPoll (нативный опрос; п140 —
    # актуализация под Bot API 10.5: опций 1–12, период до 2628000 с)
    _POLL_QUESTION_MAX = 300       # символ: вопрос опроса
    _POLL_OPTIONS_MAX = 12         # штук: вариантов ответа (API 1–12;
    # наш минимум 2 — опрос с одним вариантом всегда ошибка)
    _POLL_OPTION_MAX = 100         # символ: один вариант
    _POLL_PERIOD_MIN = 5           # секунд: open_period снизу
    _POLL_PERIOD_MAX = 2628000     # секунд: open_period сверху (~30,4 сут)
    _POLL_EXPLANATION_MAX = 200    # символ: пояснение викторины
    _POLL_DESCRIPTION_MAX = 1024   # символ: описание опроса

    def _poll_buttons(self, req):
        """Кнопки опроса send-тула → нормализованный список меток.

        Жёсткая валидация (решение владельца 2026-12-25): плоский
        массив; каждая метка — число 1–99 (JSON-число приводится)
        или одна буква; дубли и потолок _POLL_BUTTONS_MAX —
        ошибка. Пустой массив — ошибка (кнопок нет — опроса нет).
        Ключа нет (None) — [] (без кнопок)."""
        raw = req.get('buttons')
        if raw is None:
            return []
        if isinstance(raw, (list, tuple)) and not raw:
            raise CommandError(
                'send: buttons — пустой массив (нужны метки '
                'кнопок: числа или буквы)')
        if not isinstance(raw, (list, tuple)):
            raise CommandError(
                'send: buttons — массив меток (числа или буквы), '
                f'получено {type(raw).__name__}')
        labels = []
        for item in raw:
            if isinstance(item, bool):
                raise CommandError(
                    'send: buttons — метка кнопки: число 1–99 или '
                    'одна буква (получено true/false)')
            if isinstance(item, (int, float)):
                label = str(int(item)) if float(item).is_integer() \
                    else str(item)
            else:
                label = str(item or '').strip()
            if not self._POLL_LABEL_RE.match(label):
                raise CommandError(
                    f'send: buttons — метка кнопки «{label}»: число '
                    '1–99 или одна буква (латиница/кириллица); текст '
                    'варианта — в сообщении, не в кнопке')
            if label in labels:
                raise CommandError(
                    f'send: buttons — дубль метки «{label}»')
            labels.append(label)
        if len(labels) > self._POLL_BUTTONS_MAX:
            raise CommandError(
                f'send: buttons — не более {self._POLL_BUTTONS_MAX} '
                f'кнопок (получено {len(labels)})')
        return labels

    @classmethod
    def _poll_rows(cls, labels):
        """Ряды inline-клавиатуры (п119): много кнопок демон раскладывает
        сам — поровну по рядам, потолок _POLL_ROW_MAX в ряду (дополнение
        владельца 2026-12-25). Метка = callback_data (номер варианта)."""
        n = len(labels)
        if not n:
            return []
        rows = -(-n // cls._POLL_ROW_MAX)      # ceil(n / max)
        out = []
        i = 0
        base, extra = divmod(n, rows)
        for r in range(rows):
            size = base + (1 if r < extra else 0)
            out.append([{'text': l, 'callback_data': l}
                        for l in labels[i:i + size]])
            i += size
        return out

    # ---- операции сокета (JSON-протокол) ----------------------------------------

    def _status_harness(self):
        """Блок состояния харнеса для op_status (перенос дословный из
        op_status): модель, сессии, токены за день (нетто),
        заполненность контекста по сессиям.

        п71: пользовательские и служебные — нетто (вал минус
        кэш-чтения); кэш-чтения — отдельными полями
        (cached_today / service_cached)."""
        svc = self.harness.service_usage
        svc_cached = svc.get('cached_tokens') or 0
        out = {
            'enabled': True,
            'model': self.cfg.harness_model,
            'sessions': len(self.harness.sessions.chats()),
            'tokens_today': self.harness.budget.total_today(),
            'cached_today': self.harness.budget.cached_today(),
            'service_tokens': max(
                0, (svc.get('total_tokens') or 0) - svc_cached),
            'service_cached': svc_cached,
        }
        # Заполненность контекста по сессиям (решение владельца
        # 2026-12-20): оценка запроса против потолка компактификации
        # (pct); роль — последнего хода (session.role, после
        # рестарта — 'user'). context_max_pct — самая заполненная
        # сессия
        contexts = {}
        max_pct = 0.0
        for cid in self.harness.sessions.chats():
            u = self.harness.context_usage(cid)
            if u is None:
                continue
            contexts[str(cid)] = u
            if u['pct'] > max_pct:
                max_pct = u['pct']
        out['contexts'] = contexts
        out['context_max_pct'] = max_pct
        return out

    def _status_user_login(self):
        """Dual-режим (USER_ASISTANCE.md §9): состояние user-клиента —
        перенос дословный из op_status. awaiting_login — сессии
        нет/невалидна (логин: agent stop → user login → agent
        start); error — сбой подключения (повтор каждые
        USER_LOGIN_RETRY_SEC). Телефон сюда не попадает — только
        id/имя."""
        ul = {'enabled': True, 'state': self._user_state}
        if self._user_error:
            ul['error'] = self._user_error
        if self._user_info:
            ul['user'] = self._user_info
        ul['drained'] = self._user_drained
        return ul

    # ---- команда чата /status (п91) ------------------------------------------

    def _status_summary(self, cid, author_id=None):
        """Человеческая сводка статуса для /status (п91, владелец
        2026-12-22): поля демона (как op_status — без очереди/банов/
        расписания) + живая проба статуса модели. Проба — вне lock
        (сеть может висеть до STATUS_MODEL_PROBE_SEC).

        Вызывающий с п128 — диспетчер собственных команд демона
        (_daemon_native_command в agentd.py): команда работает при
        ЛЮБОМ состоянии харнеса — при выключенном сводка без секции
        харнеса и пробы («Харнес: выключен»).

        author_id (п101): «Контекст: этот чат» — сессия АВТОРА
        сообщения (в группе ключи «chat_id:author_id»; личный чат —
        chat_id). Нет составного ключа — прежнее поле."""
        with self.lock:
            pid = os.getpid()
            started = self.started
            received = self.received
            mode = self.mode
            unread = max(0, len(self.inbox)
                         - min(self.cursor, len(self.inbox)))
        lines = [f'Статус v{__version__} (pid {pid}, '
                 f'аптайм {_fmt_uptime(time.time() - started)})',
                 f'Режим: {mode}, inbox: принято {received}, '
                 f'непрочитанных {unread}']
        if self.harness is not None:
            h = self.harness
            svc = h.service_usage
            svc_cached = svc.get('cached_tokens') or 0
            svc_net = max(0, (svc.get('total_tokens') or 0) - svc_cached)
            lines.append(f'Харнес: {self.cfg.harness_model}, '
                         f'сессий: {len(h.sessions.chats())}')
            if h.budget is not None:
                lines.append(f'Токены сегодня: {h.budget.total_today()} '
                             f'(кэш {h.budget.cached_today()}), '
                             f'служебные: {svc_net} (кэш {svc_cached})')
            # заполненность контекста: этот чат + максимум по сессиям
            max_pct = 0.0
            for c in h.sessions.chats():
                cu = h.context_usage(c)
                if cu is not None and cu['pct'] > max_pct:
                    max_pct = cu['pct']
            u = h.context_usage(f'{cid}:{author_id}'
                                if author_id is not None else cid)
            if u is None:
                u = h.context_usage(cid)
            if u is not None:
                lines.append(f'Контекст: этот чат {u["pct"]}% '
                             f'({u["est"]}/{u["ceiling"]}), '
                             f'макс {max_pct}%')
            elif max_pct:
                lines.append(f'Контекст: макс {max_pct}%')
            lines.append('Модель: ' + self._model_status_line())
        else:
            lines.append('Харнес: выключен')
        if self.cfg.user_login_enabled:
            state = _USER_STATE_RU.get(self._user_state, self._user_state)
            name = (self._user_info or {}).get('first_name')
            lines.append('Пользователь-клиент: ' + state
                         + (f' ({name})' if name else ''))
        return '\n'.join(lines)

    def _model_status_line(self):
        """Живая проба статуса модели для /status (п91): GET
        {base_url}/models — стандартный метод OpenAI API (список
        моделей). Сервер basalt (на базе llama.cpp) отдаёт развёрнутую
        статистику: status/asleep/gpus/slots/context_length —
        показываем что есть; таймаут/ошибка — честная «недоступна».
        Возвращает строку без префикса «Модель: »."""
        base = (self.cfg.harness_base_url or '').rstrip('/')
        if not base:
            return 'недоступна (base_url не задан)'
        key = (self.cfg.harness_api_key or '').strip()
        req = urllib.request.Request(base + '/models')
        if key:
            req.add_header('Authorization', f'Bearer {key}')
        t0 = time.time()
        try:
            with urllib.request.urlopen(
                    req, timeout=STATUS_MODEL_PROBE_SEC) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
        except Exception as e:
            return f'недоступна (проба: {type(e).__name__})'
        dt = int((time.time() - t0) * 1000)
        if not isinstance(data, dict):
            data = {}
        items = [x for x in (data.get('data') or data.get('models') or [])
                 if isinstance(x, dict)]
        model = self.cfg.harness_model
        m = next((x for x in items if x.get('id') == model), None)
        if m is None:
            return (f'модель «{model}» не в списке endpoint\'а '
                    f'(в списке: {len(items)}, {dt} мс)')
        parts = [(m.get('status') or {}).get('value') or 'доступна']
        if m.get('asleep'):
            parts.append('asleep')
        b = m.get('basalt') or {}
        if b.get('gpus') is not None:
            parts.append(f'GPU {b["gpus"]}')
        if b.get('slots') is not None:
            parts.append(f'слоты {b["slots"]}')
        ctx = m.get('context_length') or (m.get('meta') or {}).get('n_ctx')
        if ctx:
            parts.append(f'ctx {ctx}')
        return ', '.join(parts) + f' ({dt} мс)'

    def _md_kwargs(self, kwargs):
        """Markdown по умолчанию для текстовых инструментов харнеса
        (send/edit/_send_answer): та же политика, что у CLI agent send
        (конфиг send_md, default true — решение владельца, 2026-12-17):
        текст конвертируется md_to_html, API получает parse_mode=HTML.
        Иначе модель шлёт markdown как plain — звёздочки и бэктики
        видны в чате (инцидент: неотрендеренный markdown).

        Возвращает (kwargs, need_md): need_md — надо ли конвертировать
        текст (конвертация включена и вызывающий не задал свой
        parse_mode)."""
        if not self.cfg.send_md or kwargs.get('parse_mode'):
            return kwargs, False
        return {**kwargs, 'parse_mode': 'HTML'}, True

    def _md_text(self, text, need_md):
        """markdown → HTML, если конвертация нужна (первый элемент
        кортежа _md_kwargs)."""
        return md_to_html(text) if need_md else text

    # ---- авто-маршрутизация: бот → аккаунт владельца -------------------------
    # Решение владельца 2026-12-20 (USER_ASISTANCE.md §5.2 rev): одни и
    # те же тулзы для одних и тех же действий — аккаунт выбирает демон.
    # Бот — всегда первый; фолбэк на аккаунт — только когда бот ТОЧНО не
    # может выполнить действие (_bot_cannot: 400/403 — сообщение не
    # отправлено, повтор безопасен). Сеть/таймаут/429 — фолбэка нет
    # (состояние неизвестно — риск двойной отправки).

    def _route_user_api(self):
        """User-клиент для фолбэка: подключён → UserApi; иначе None."""
        api = getattr(self, 'user_api', None)
        if (api is not None
                and getattr(self, '_user_state', '') == 'connected'):
            return api
        return None

    @staticmethod
    def _account_pref(req, tool):
        """Параметр «account» тула → 'bot'|'user'|None (None — auto,
        авто-маршрутизация демоном). Неверное значение — CommandError
        (§5.2 rev, решение владельца 2026-12-20)."""
        pref = req.get('account')
        if pref is None:
            return None
        pref = str(pref).strip().lower()
        if pref in ('', 'auto'):
            return None
        if pref in ('bot', 'user'):
            return pref
        raise CommandError(f'{tool}: account должен быть "auto", "bot" '
                           f'или "user" (получено {pref!r})')

    def _bot_else_user(self, tool, bot_call, user_call, chat=None,
                       account_pref=None):
        """Бот-первым + фолбэк на аккаунт владельца. Возврат:
        (результат, account: 'bot'|'user').

        bot_call() — вызов Bot API; user_call(uapi) — вызов UserApi.
        account_pref (§5.2 rev): 'user' — только аккаунт (не подключён
        — честная ошибка); 'bot' — только бот (ошибка финальна, без
        фолбэка); None/'auto' — бот первый, фолбэк по _bot_cannot.
        Аудит — logs.jsonl."""
        if account_pref == 'user':
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    f'{tool}: только от аккаунта владельца; user-клиент '
                    'не подключён (agent status → user_login)')
            return user_call(uapi), 'user'
        if account_pref == 'bot':
            return bot_call(), 'bot'
        try:
            return bot_call(), 'bot'
        except TelegramError as e:
            if not _bot_cannot(e):
                raise
            uapi = self._route_user_api()
            if uapi is None:
                raise
            self.log.info('%s: маршрутизация — бот не может (%s) — '
                          'аккаунт владельца', tool, str(e)[:120])
            return user_call(uapi), 'user'

    @staticmethod
    def _user_peer(chat):
        """Получатель, который Bot API не адресует: @username или
        +телефон — только аккаунт владельца (пред-маршрутизация)."""
        s = str(chat or '').strip()
        return s.startswith('@') or s.startswith('+')

    def _schedule_parse(self, req):
        """Параметры расписания in/at/every для add и reschedule
        (п79.3/п80): ровно один параметр; мусор — CommandError со
        списком форматов (модель сама поправится). Возвращает
        kwargs для Scheduler.add/reschedule."""
        given = [s for s in ('in', 'at', 'every')
                 if req.get(s) is not None and str(req[s]).strip()]
        if len(given) != 1:
            raise CommandError('нужно ровно одно расписание: in '
                               '(N + s/m/h/d, любое целое: 30m, 90m, '
                               '2h) | at (HH:MM | ДД.ММ.ГГГГ ЧЧ:ММ | '
                               'день недели «понедельник 09:30») | '
                               'every (интервал N + s/m/h/d ИЛИ '
                               'якорный повтор: «daily 09:00» / '
                               '«будни 09:00» / «пн 09:30»)')
        try:
            if given[0] == 'in':
                return {'when': time.time()
                        + scheduler_mod.parse_duration(req['in'])}
            if given[0] == 'at':
                return {'when': scheduler_mod.parse_at(req['at'])}
            return scheduler_mod.parse_every(req['every'])
        except scheduler_mod.ScheduleError as e:
            raise CommandError(str(e)) from None

    def _schedule_list(self, sch):
        """list: активные задания (п54 v2) — перенос дословный из
        op_schedule."""
        jobs = sch.list_jobs()
        now = time.time()
        return {'ok': True, 'count': len(jobs),
                'jobs': [{'id': j['id'], 'chat': j['chat'],
                          'type': j['type'], 'kind': j['kind'],
                          'text': j['text'], 'when': j.get('when'),
                          'name': j.get('name'),
                          'when_str': scheduler_mod.format_when(
                              j.get('when')),
                          'in_str': scheduler_mod.format_delta(
                              j.get('when'), now=now),
                          'recur_str': scheduler_mod.format_recur(
                              j.get('recur')),
                          'interval_sec': j.get('interval_sec')}
                         for j in jobs]}

    def _schedule_del(self, sch, req):
        """del: отмена по id или имени (п54 v2) — перенос дословный
        из op_schedule."""
        job_id = str(req.get('id') or '').strip()
        name = str(req.get('name') or '').strip()
        if not job_id and not name:
            raise CommandError('для del нужен id задания или имя')
        if name and not job_id:
            job = sch.delete_by_name(name)
            target = name
        else:
            job = sch.delete(job_id)
            target = job_id
        if job is None:
            raise CommandError(f'задание {target!r} не найдено')
        return {'ok': True, 'deleted': job}

    def _schedule_edit(self, sch, req, action):
        """reschedule/skip: правка на лету (п79.3/п80, решение
        владельца 2026-12-25): id или имя; задания в окне доставки
        (pending_delivered) и неактивные не видны — «не найдено»
        (решение владельца 2026-12-25). Перенос дословный из
        op_schedule."""
        job_id = str(req.get('id') or '').strip()
        name = str(req.get('name') or '').strip()
        if not job_id and not name:
            raise CommandError(f'для {action} нужен id задания '
                               'или имя')
        try:
            if action == 'skip':
                job = sch.skip(job_id or None, name or None)
            else:
                job = sch.reschedule(job_id or None, name or None,
                                     **self._schedule_parse(req))
        except scheduler_mod.ScheduleError as e:
            raise CommandError(str(e)) from None
        # when_str + recur_str — человекочитаемое расписание в
        # квитанции (как у add/list)
        job['when_str'] = scheduler_mod.format_when(job.get('when'))
        job['recur_str'] = scheduler_mod.format_recur(
            job.get('recur'))
        return {'ok': True, 'job': job}

    def _schedule_add(self, sch, req):
        """add: постановка задания (текст-инструкция + расписание) —
        перенос дословный из op_schedule."""
        text = str(req.get('text') or '').strip()
        if not text:
            raise CommandError('для add нужен текст-инструкция задания')
        chat = str(req.get('chat') or '').strip()
        if not chat:
            # пропущен chat — текущий чат хода (решение 2026-12-21:
            # событие внедряется в сессию чата создания)
            chat = str(getattr(self, '_harness_chat', None) or '').strip()
        if not chat:
            raise CommandError('не указан чат: укажи chat (id чата — '
                               'строка)')
        name = str(req.get('name') or '').strip() or None
        try:
            job = sch.add(chat, text, 'task', name=name,
                          **self._schedule_parse(req))
        except scheduler_mod.ScheduleError as e:
            raise CommandError(str(e)) from None
        # when_str + recur_str рядом с when — человекочитаемая дата и
        # расписание повтора (решение владельца 2026-12-21: модель не
        # конвертирует unix-ts в голове)
        job['when_str'] = scheduler_mod.format_when(job.get('when'))
        job['recur_str'] = scheduler_mod.format_recur(job.get('recur'))
        return {'ok': True, 'job': job}

    # ---- п138: нативные опросы (survey) --------------------------------------

    def _poll_options(self, req):
        """Варианты опроса — жёсткая валидация (п138/п140): 2–12
        непустых строк, каждая ≤100 символов, без дублей (лимиты Bot
        API sendPoll 10.5 — 1–12; наш минимум 2: опрос с одним
        вариантом всегда ошибка; дубли — почти всегда ошибка
        модели/CLI)."""
        raw = req.get('options')
        if not isinstance(raw, (list, tuple)):
            raise CommandError(
                f'send_poll: options — массив строк (2–12), получено '
                f'{type(raw).__name__}')
        opts = []
        for item in raw:
            if isinstance(item, bool):
                raise CommandError('send_poll: вариант опроса — строка')
            opt = str(item or '').strip()
            if not opt:
                raise CommandError('send_poll: вариант опроса — пустая '
                                   'строка')
            if len(opt) > self._POLL_OPTION_MAX:
                raise CommandError(
                    f'send_poll: вариант «{opt[:40]}…» слишком длинный '
                    f'({len(opt)} симв.; лимит {self._POLL_OPTION_MAX})')
            if opt in opts:
                raise CommandError(f'send_poll: дубль варианта «{opt}»')
            opts.append(opt)
        if len(opts) < 2:
            raise CommandError(
                f'send_poll: нужно 2–12 вариантов (получено {len(opts)})')
        if len(opts) > self._POLL_OPTIONS_MAX:
            raise CommandError(
                f'send_poll: не более {self._POLL_OPTIONS_MAX} вариантов '
                f'(получено {len(opts)})')
        return opts

    def _poll_correct_ids(self, req, quiz, multiple_flag, n_options):
        """Валидация correct_option_ids (п140, Bot API 10.5): массив
        индексов (викторина может иметь несколько правильных
        ответов); legacy correct_option (одиночный индекс) — всё ещё
        принимается. Перенос дословный из op_send_poll. Возврат
        correct_ids (или None)."""
        correct = req.get('correct_option_ids')
        if correct is None and req.get('correct_option') is not None:
            correct = [req.get('correct_option')]
        correct_ids = None
        if quiz:
            if not isinstance(correct, (list, tuple)) or not correct:
                raise CommandError(
                    'send_poll: quiz — нужны correct_option_ids (массив '
                    'индексов правильных вариантов, 0-based)')
            ids = []
            for item in correct:
                if isinstance(item, bool):
                    raise CommandError(
                        'send_poll: correct_option_ids — массив целых '
                        'индексов (0-based)') from None
                try:
                    idx = int(item)
                except (TypeError, ValueError):
                    raise CommandError(
                        'send_poll: correct_option_ids — массив целых '
                        'индексов (0-based)') from None
                if not 0 <= idx < n_options:
                    raise CommandError(
                        f'send_poll: correct_option_ids {idx} — индекс '
                        f'вне диапазона вариантов '
                        f'(0..{n_options - 1})')
                ids.append(idx)
            if len(set(ids)) != len(ids):
                raise CommandError(
                    'send_poll: correct_option_ids — дубли индексов')
            correct_ids = sorted(set(ids))
            # п140 live-наблюдение: сервер отклоняет викторину с
            # несколькими правильными без allows_multiple_answers
            # (QUIZ_CORRECT_ANSWERS_TOO_MUCH) — честная ошибка с
            # подсказкой вместо непрозрачного серверного отказа
            if len(correct_ids) > 1 and not multiple_flag:
                raise CommandError(
                    'send_poll: викторина с несколькими правильными '
                    'ответами требует allows_multiple_answers=true '
                    '(иначе сервер отклоняет QUIZ_CORRECT_ANSWERS_'
                    'TOO_MUCH)')
        elif correct is not None:
            raise CommandError(
                'send_poll: correct_option_ids — только с quiz=true')
        return correct_ids

    def _poll_period(self, req):
        """open_period/close_date (п140): взаимно исключаются;
        close_date — не раньше чем через _POLL_PERIOD_MIN и не позже
        чем через _POLL_PERIOD_MAX секунд от-now (лимиты Bot API
        sendPoll 10.5). Перенос дословный из op_send_poll. Возврат
        (open_period, close_date) — проверенные int или None."""
        open_period = req.get('open_period')
        close_date = req.get('close_date')
        if open_period is not None and close_date is not None:
            raise CommandError(
                'send_poll: open_period и close_date — только одно из '
                '(лимиты Bot API sendPoll)')
        if open_period is not None:
            try:
                open_period = int(open_period)
            except (TypeError, ValueError):
                raise CommandError(
                    'send_poll: open_period — целое число секунд') from None
            if not (self._POLL_PERIOD_MIN <= open_period
                    <= self._POLL_PERIOD_MAX):
                raise CommandError(
                    f'send_poll: open_period {open_period} — лимит '
                    f'{self._POLL_PERIOD_MIN}..'
                    f'{self._POLL_PERIOD_MAX} секунд')
        if close_date is not None:
            try:
                close_date = int(close_date)
            except (TypeError, ValueError):
                raise CommandError(
                    'send_poll: close_date — epoch-время (целое)') from None
            now = int(time.time())
            if not (now + self._POLL_PERIOD_MIN <= close_date
                    <= now + self._POLL_PERIOD_MAX):
                raise CommandError(
                    f'send_poll: close_date {close_date} — время '
                    f'закрытия должно быть через '
                    f'{self._POLL_PERIOD_MIN}..'
                    f'{self._POLL_PERIOD_MAX} секунд от текущего')
        return open_period, close_date

    def _poll_texts(self, req, quiz):
        """п140: пояснение викторины (explanation — только с quiz) и
        описание опроса (description). Перенос дословный из
        op_send_poll. Возврат (explanation, description) — stripped
        или None."""
        explanation = req.get('explanation')
        if explanation is not None:
            explanation = str(explanation).strip()
            if not explanation:
                explanation = None
            else:
                if not quiz:
                    raise CommandError(
                        'send_poll: explanation — только с quiz=true')
                if len(explanation) > self._POLL_EXPLANATION_MAX:
                    raise CommandError(
                        f'send_poll: explanation слишком длинный '
                        f'({len(explanation)} симв.; лимит '
                        f'{self._POLL_EXPLANATION_MAX})')
        description = req.get('description')
        if description is not None:
            description = str(description).strip()
            if not description:
                description = None
            elif len(description) > self._POLL_DESCRIPTION_MAX:
                raise CommandError(
                    f'send_poll: description слишком длинный '
                    f'({len(description)} симв.; лимит '
                    f'{self._POLL_DESCRIPTION_MAX})')
        return explanation, description

    def _poll_chat_target(self, req):
        """Проверки цели send_poll: только бот (прецедент п119-кнопок:
        user-аккаунт голосов Bot API не получает; отправка опроса от
        имени аккаунта владельца — v2, не реализована) и только id
        чата (@username/+телефон — так бот не адресует). Перенос
        дословный из op_send_poll."""
        account_pref = self._account_pref(req, 'send_poll')
        if account_pref == 'user':
            raise CommandError(
                'send_poll: опросы — только от бота (отправка от имени '
                'аккаунта владельца не реализована)')
        chat = req['chat']
        if self._user_peer(chat):
            raise CommandError(
                'send_poll: получатель @username/+телефон — так бот не '
                'адресует; нужен id чата')
        return chat

    def _chat_history_live(self, chat, query, author, since, until,
                           limit):
        """Live-ветка chat_history: история с аккаунта владельца
        (UserApi.export_history, §5.2 rev — одни тулзы, источник
        выбирает демон).

        Активируется вызывающим: явный чат, в сторе бота записей нет.
        user-клиент не подключён — None (вернётся пустой стор-
        результат как есть). Ошибка выгрузки (чат не найден/сеть) →
        CommandError честным текстом. Фильтры повторяются
        клиентски: query (подстрока, регистр не важен), author
        (имя или ID), since/until (unix-время). При фильтрах
        выгружаем окно limit*4 (свежие сообщения могли не сматчиться)
        и обрезаем до limit."""
        uapi = self._route_user_api()
        if uapi is None:
            return None
        filtered = bool(query or author or since is not None
                        or until is not None)
        fetch = limit * 4 if filtered else limit
        try:
            msgs = uapi.export_history(chat, limit=fetch)
        except UserApiError as e:
            raise CommandError(f'chat_history: {e}') from None
        q = str(query).lower() if query else None
        a = str(author).lower() if author else None
        rows = []
        for m in msgs:
            text = str(m.get('text') or '')
            if q and q not in text.lower():
                continue
            if a:
                who = str(m.get('author') or '').lower()
                aid = str(m.get('author_id') or '')
                if a not in who and a != aid:
                    continue
            try:
                date = float(m.get('date') or 0)
            except (TypeError, ValueError):
                date = 0.0
            if since is not None and date < float(since):
                continue
            if until is not None and date > float(until):
                continue
            rows.append(m)
            if len(rows) >= limit:
                break
        return self._format_account_history(rows, query, author, chat,
                                            limit, filtered)

    def _format_account_history(self, rows, query, author, chat, limit,
                                truncated_window=False):
        """Live-история → текст построчно; формат как у
        _format_chathistory (дата | чат | автор | #mid, затем текст),
        заголовок честно помечает источник (аккаунт владельца, не
        стор). truncated_window — фильтры сужали окно выгрузки:
        футер предупреждает, что старое не проверялось. Пустая
        выдача — подсказка про поиск без chat (чат всегда явный)."""
        head = (f'chat_history: записей {len(rows)} '
                '(источник: аккаунт владельца — live-выгрузка)')
        filters = []
        if query:
            filters.append(f'query="{query}"')
        if author:
            filters.append(f'author="{author}"')
        filters.append(f'chat={chat}')
        head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not rows:
            lines.append('Ничего не найдено.')
            lines.append(CHATHISTORY_NO_MATCH_HINT)
        else:
            for m in rows:
                who = str(m.get('author') or m.get('author_id') or '?')
                if m.get('out'):
                    who += ' [исх.]'
                lines.append(f'{_fmt_unix(m.get("date"))} | чат {chat} | '
                             f'{who} | #{m.get("message_id")}')
                text = str(m.get('text') or '')
                media = m.get('media')
                if media:
                    text = f'[{media}]' + (f' {text}' if text else '')
                if text:
                    lines.append(text)
            if truncated_window:
                lines.append('(фильтры сужали окно выгрузки — более '
                             'старые сообщения не проверялись)')
        return '\n'.join(lines)

    def _stats_args(self, req, prefix):
        """Разбор и валидация аргументов агрегатов: group_by
        (author/day), chat, since/until, limit. Мусор — CommandError
        (конвенция ясного отказа)."""
        group_by = req.get('group_by')
        group_by = str(group_by) if group_by is not None else 'author'
        if group_by not in ('author', 'day'):
            raise CommandError(
                f'{prefix}: group_by — author или day')
        chat = req.get('chat')
        since = self._chathistory_arg_time(req, 'since', prefix=prefix)
        until = self._chathistory_arg_time(req, 'until', prefix=prefix)
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError(
                f'{prefix}: limit — целое число') from None
        return group_by, chat, since, until, max(1, limit)

    def _format_chathistory_stats(self, groups, group_by, chat, since,
                                  until, limit):
        """Агрегаты → таблица построчно (для модели). Заголовок —
        группировка и фильтры; на группу — «ключ: N записей, X
        симв., Y слов»; при упоре в limit — намёк сузить фильтр."""
        head = f'chat_stats: групп {len(groups)} ({group_by})'
        filters = []
        if chat is not None and str(chat) != '':
            filters.append(f'chat={chat}')
        if since is not None:
            filters.append(f'since={since}')
        if until is not None:
            filters.append(f'until={until}')
        if filters:
            head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not groups:
            lines.append('Нет записей под фильтрами.')
            return '\n'.join(lines)
        for g in groups:
            lines.append(f"{g['key']}: {g['count']} записей, "
                         f"{g['chars']} симв., {g['words']} слов")
        if len(groups) >= limit:
            lines.append('Групп может быть больше — сузь фильтр '
                         '(chat/since/until) или увеличь limit')
        return '\n'.join(lines)

    @staticmethod
    def _chathistory_arg_time(req, key, prefix='chat_history'):
        """Числовой аргумент (unix-время) или None; мусор —
        CommandError (модели/CLI ясный отказ, а не тихий игнор)."""
        v = req.get(key)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            raise CommandError(
                f'{prefix}: {key} — unix-время (число)') from None

    @staticmethod
    def _chathistory_arg_int(req, key, prefix='chat_history'):
        """Целочисленный аргумент (reply_to/before_id) или None;
        мусор — CommandError (конвенция ясного отказа)."""
        raw = req.get(key)
        if raw is None:
            return None
        v = chathistory.to_int(raw)
        if v is None:
            raise CommandError(
                f'{prefix}: {key} — целое число') from None
        return v

    @staticmethod
    def _chathistory_arg_media(req, prefix='chat_history'):
        """Аргумент media: тип из CHAT_HISTORY_MEDIA_TYPES или
        'any' (любое медиа); мусор — CommandError со списком
        типов (конвенция ясного отказа, LLM-ревью 2026-12-20)."""
        v = req.get('media')
        if v is None or str(v) == '':
            return None
        mv = str(v)
        if mv not in CHAT_HISTORY_MEDIA_TYPES:
            raise CommandError(
                f'{prefix}: media — тип из списка: '
                + ', '.join(CHAT_HISTORY_MEDIA_TYPES))
        return mv

    def _format_chathistory(self, rows, query, chat, author, limit,
                            reply_to=None, media=None, before_id=None,
                            regex=None):
        """Результаты поиска → текст построчно (для модели). Заголовок:
        число записей и фильтры; на запись — «дата | чат | автор |
        #mid», затем текст (усечён), удалённым — «[удалено: время]».
        Выдача упёрлась в limit — футер с курсором следующей
        страницы: before_id = внутренний id самой старой записи
        выдачи (пагинация по внутреннему id, LLM-ревью 2026-12-20 —
        message_id уникален только внутри чата). regex — паттерн
        (не None): режим регулярного выражения; на записи — метка
        «[match→поля]», какие значимые поля сматчил regex (LLM-
        ревью #1082 — иначе тихий матч по автору/цитате был бы
        unexpected)."""
        head = f'chat_history: записей {len(rows)}'
        if len(rows) >= limit:
            head += f' (показано {limit} — возможно, есть ещё)'
        # фильтры — условия перенесены в comprehension-фильтр
        # (ветки if не на считаются); порядок проверок сохранён
        filters = [label for cond, label in (
            (query, f'query="{query}"'),
            (regex, 'regex'),
            (chat is not None and str(chat) != '', f'chat={chat}'),
            (author, f'author="{author}"'),
            (reply_to is not None, f'reply_to={reply_to}'),
            (media, f'media={media}'),
            (before_id is not None, f'before_id={before_id}'),
        ) if cond]
        if filters:
            head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not rows:
            lines.append('Ничего не найдено.')
            if chat is not None and str(chat) != '':
                lines.append(CHATHISTORY_NO_MATCH_HINT)
            return '\n'.join(lines)
        for date, cid, mid, auth, deleted_at, raw, _ in rows:
            try:
                rec = json.loads(raw)
            except (ValueError, TypeError):
                rec = {}
            who = auth or rec.get('author') or '?'
            if rec.get('out'):
                who += ' [исх.]'
            line = (f'{_fmt_unix(date)} | чат {cid} | {who} | '
                    f'#{mid}')
            if regex:
                fields = _regex_matched_fields(rec, regex)
                if fields:
                    line += f' [match→{",".join(fields)}]'
            lines.append(line)
            text = _chathistory_text(rec)
            if text:
                lines.append(text)
            if deleted_at is not None:
                lines.append(f'[удалено: {_fmt_unix(deleted_at)}]')
        if len(rows) >= limit:
            lines.append(f'Следующая страница (старее): '
                         f'before_id={rows[-1][6]}')
        return '\n'.join(lines)

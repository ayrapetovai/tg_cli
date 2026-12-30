"""User-режим (MTProto): обёртка над Telethon с Bot-API-подобным интерфейсом.

TelegramClient и asyncio-цикл живут в отдельном daemon-потоке; все методы
синхронные — удобно для REPL/CLI. Апдейты собираются из real-time событий
в очередь (MTProto пушит их сам, никакого поллинга).

Зависимость: pip install telethon (импортируется лениво — bot-режим
работает без неё).

Модуль разделён на подмодули (п152, C0302 — размер модуля):
user_api_base.py (UserApiError, ленивый _telethon, _LoopThread,
конверторы словарей), user_api_media.py (UserApiMediaMixin),
user_api_mock.py (MockUserApiCoreMixin, MockUserApiMediaMixin),
user_api_schedule.py (отложенная отправка, п167 —
UserApiScheduleMixin, MockUserApiScheduleMixin). UserApi и
миксины остаются здесь — тест test_user_chat_action парсит
этот файл; ре-экспорт сохраняет пути импорта потребителей.
"""

import atexit
import os
import queue
import random
import time
from pathlib import Path

from . import security
from .api import _demo_fallback_peer

# Ре-экспорт из подмодулей (разделение выше): сохраняет
# исходную поверхность импорта модуля.
from .user_api_base import (SAVED_MESSAGES_CHAT_ID, UserApiError,
                            _LoopThread, _fwd_header_result,
                            _telethon, _load_entity_names, chat_to_dict,
                            message_to_dict, user_to_dict)
from .user_api_media import UserApiMediaMixin
from .user_api_mock import (MockUserApiCoreMixin,
                            MockUserApiMediaMixin, _MockUserState)
from .user_api_schedule import (MockUserApiScheduleMixin,
                                UserApiScheduleMixin)


class UserApiMessagesMixin:
    """Методы аккаунта в стиле Bot API: чаты, диалоги, контакты, сообщения, пересылка, закрепление.

    Перенос из UserApi (R0904 — п150)."""

    def get_me_quiet(self):
        """get_me_quiet: данные бота или None (ошибка — без исключения)."""
        try:
            me = self._tl_call(self._rt.client.get_me)
            return user_to_dict(me) if me else None
        except UserApiError:
            return None

    # --- методы в стиле Bot API -------------------------------------------------
    def get_me(self):
        """get_me: данные бота (dict в стиле Bot API)."""
        return user_to_dict(self._tl_call(self._rt.client.get_me))

    def get_chat(self, chat_id):
        """get_chat: чат (dict в стиле Bot API)."""
        return chat_to_dict(self._entity(chat_id))

    def get_chat_about(self, chat_id):
        """about/bio чата (п162): во Full-сущности — users.
        GetFullUser / channels.GetFullChannel / messages.GetFullChat
        (в базовых User/Channel/Chat поля about нет — TL-схема);
        сущность в запрос передаётся как есть (конвенция клиентского
        кода Telethon). Ошибка или нет доступа — '' (chat_info не
        падает из-за описания)."""
        entity = self._entity(chat_id)
        self._throttle()
        _, _, functions, types, _ = _telethon()

        async def _fetch():
            if isinstance(entity, types.User):
                return await self._rt.client(
                    functions.users.GetFullUserRequest(entity))
            if isinstance(entity, types.Channel):
                return await self._rt.client(
                    functions.channels.GetFullChannelRequest(entity))
            if isinstance(entity, types.Chat):
                return await self._rt.client(
                    functions.messages.GetFullChatRequest(entity.id))
            return None

        try:
            full = self._tl_call(_fetch, retry_on_flood=True)
        except Exception:
            return ''
        about = getattr(full, 'about', None)
        return str(about) if about else ''

    def get_chat_member_count(self, chat_id):
        """get_chat_member_count: число участников (get_participants)."""
        entity = self._entity(chat_id)
        users = self._tl_call(lambda: self._rt.client.get_participants(entity))
        return len(users)

    def list_chat_members(self, chat_id, limit=20):
        """Список участников (Telethon get_participants) до limit человек.

        limit — защита от тяжёлых запросов к большим группам; FloodWait
        при перечислении отрабатывается как на отправке (retry_on_flood).
        """
        entity = self._entity(chat_id)
        self._throttle()
        users = self._tl_call(lambda: list(self._rt.client.get_participants(
            entity, limit=int(limit))), retry_on_flood=True)
        return [user_to_dict(u) for u in users]

    def get_dialogs(self, limit=50):
        """Список диалогов аккаунта (dual-режим, §5.2 rev): Telethon
        iter_dialogs — свежие сверху.

        Запись: {id, title (имя/название), type (private/group/
        supergroup/channel/unknown), username, unread}. limit —
        потолок (<=0 — 100, защита от разбора всего аккаунта;
        FloodWait отрабатывается как на отправке).
        """
        limit = int(limit or 0)
        if limit <= 0:
            limit = 100
        limit = min(limit, 500)
        self._throttle()

        async def _gather():
            res = []
            async for d in self._rt.client.iter_dialogs(limit=limit):
                try:
                    info = chat_to_dict(d.entity)
                except Exception:
                    info = {}
                res.append({'id': int(d.id),
                            'title': (info.get('title')
                                      or info.get('first_name')
                                      or d.name or ''),
                            'type': info.get('type', 'unknown'),
                            'username': info.get('username') or '',
                            'unread': int(d.unread_count or 0)})
            return res

        return self._tl_call(_gather, timeout=self._cfg.timeout * 4,
                             retry_on_flood=True)

    def get_contacts(self, limit=0):
        """Адресная книга аккаунта (срез «контакты», одобрение
        владельца 2026-12-20).

        Готового метода списка у Telethon нет — прямой вызов
        contacts.GetContactsRequest (hash 0 — полная книга; так же
        делает сам Telethon в _get_entity_from_string).

        Запись: {id, first_name, last_name, username, phone}. limit —
        потолок (<=0 — без потолка); FloodWait отрабатывается как на
        отправке.
        """
        limit = int(limit or 0)
        self._throttle()
        _, _, functions, _, _ = _telethon()

        async def _gather():
            res = await self._rt.client(
                functions.contacts.GetContactsRequest(0))
            users = list(getattr(res, 'users', None) or [])
            if limit > 0:
                users = users[:limit]
            return [{'id': int(u.id),
                     'first_name': u.first_name or '',
                     'last_name': u.last_name or '',
                     'username': u.username or '',
                     'phone': str(getattr(u, 'phone', None) or '')}
                    for u in users]

        return self._tl_call(_gather, timeout=self._cfg.timeout * 4,
                             retry_on_flood=True)

    def send_message(self, chat_id, text, reply_to=None, silent=False, **extra):
        """send_message: отправить текстовое сообщение (user-режим).
        п192: после успешной отправки — пуш в кольцо демона (ring-only,
        events_tap ставит демон; локальный UserApi — tap None, пуша
        нет). Своё сообщение становится видимым в ленте REPL после
        перезапуска (реплей кольца) и в других сессиях/тулзах (п188 —
        своё с тулзы); эхо в отправляющей сессии подавляет п188
        (sent_msgs / маркер летящей отправки — дублей нет)."""
        entity = self._entity(chat_id)
        self._throttle()
        # parse_mode в стиле Bot API ('HTML') → режим Telethon ('html');
        # сущности готовит md_to_html (команда agent send --md)
        parse_mode = {'HTML': 'html'}.get(extra.get('parse_mode'))
        msg = self._tl_call(lambda: self._rt.client.send_message(
            entity, text, reply_to=int(reply_to) if reply_to else None,
            parse_mode=parse_mode), retry_on_flood=True)
        d = message_to_dict(msg, entity)
        self._push_ring('message', d)   # п192: своё — в кольцо (реплей)
        return d

    def send_chat_action(self, chat_id, action='typing'):
        """Индикатор «печатает…» (user-режим): разовый SetTypingRequest.

        Индикатор виден несколько секунд (зависит от клиента); продлить —
        повторным вызовом. Семантика: вызывается при взятии сообщения в
        работу (команда agent typing), wait/poll его не поднимают.
        'cancel' гасит индикатор; остальные действия — карта ниже;
        неизвестное действие — откат на 'typing'. Имена классов действий
        сверены с Telethon 1.46 (все — types.SendMessage*Action; слияние
        дублей п55.1: у старой карты upload_*/record_* имена
        functions.messages.* не существуют — вызов падал AttributeError);
        record_voice/upload_voice — аудио-действия (отдельного voice в
        схеме нет), video_note — «round». Вживую не проверено (Telethon
        в тестах только стабами).
        """
        _, _, functions, types, _ = _telethon()
        entity = self._entity(chat_id)
        self._throttle()
        actions = {
            'typing': types.SendMessageTypingAction,
            'cancel': types.SendMessageCancelAction,
            'upload_photo': types.SendMessageUploadPhotoAction,
            'record_video': types.SendMessageRecordVideoAction,
            'upload_video': types.SendMessageUploadVideoAction,
            'record_voice': types.SendMessageRecordAudioAction,
            'upload_voice': types.SendMessageUploadAudioAction,
            'upload_document': types.SendMessageUploadDocumentAction,
            'choose_sticker': types.SendMessageChooseStickerAction,
            'find_location': types.SendMessageGeoLocationAction,
            'record_video_note': types.SendMessageRecordRoundAction,
            'upload_video_note': types.SendMessageUploadRoundAction,
        }
        cls = actions.get(action, types.SendMessageTypingAction)
        return self._tl_call(
            lambda: self._rt.client(
                functions.messages.SetTypingRequest(entity, cls())),
            retry_on_flood=True)

    def edit_message_text(self, chat_id, message_id, text, **extra):
        """edit_message_text: отредактировать текст сообщения."""
        entity = self._entity(chat_id)
        self._throttle()
        # parse_mode в стиле Bot API ('HTML') → режим Telethon ('html');
        # сущности готовит md_to_html (команда agent edit --md)
        parse_mode = {'HTML': 'html'}.get(extra.get('parse_mode'))
        msg = self._tl_call(lambda: self._rt.client.edit_message(
            entity, int(message_id), text, parse_mode=parse_mode),
            retry_on_flood=True)
        return message_to_dict(msg, entity)

    def edit_message_caption(self, chat_id, message_id, caption, **extra):
        # Telethon правит подпись медиа тем же edit_message (message —
        # новый текст/подпись). В живом тесте не проверено (Telethon в
        # тестовом окружении отсутствует) — как у соседей.
        """edit_message_caption: правка подписи (Telethon: тот же edit_message)."""
        return self.edit_message_text(chat_id, message_id, caption,
                                      **extra)

    def delete_message(self, chat_id, message_id):
        """delete_message: удалить сообщение."""
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client.delete_messages(
            entity, [int(message_id)]), retry_on_flood=True)
        return True

    def set_message_reaction(self, chat_id, message_id, emoji):
        # MTProto: messages.sendReaction с ReactionEmoji(emoticon=...).
        # Доступно не всем чатам (в каналах/группах — зависит от прав и
        # доступных реакций); ошибка Telethon пройдёт как UserApiError.
        """set_message_reaction: реакция-эмодзи (messages.sendReaction)."""
        _, _, functions, types, _ = _telethon()
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client(
            functions.messages.SendReactionRequest(
                peer=entity, msg_id=int(message_id),
                reaction=[types.ReactionEmoji(emoticon=str(emoji))])),
            retry_on_flood=True)
        return True

    def forward_message(self, from_chat_id, chat_id, message_id):
        """forward_message: переслать сообщение (из чата в чат)."""
        src, dst = self._entity(from_chat_id), self._entity(chat_id)
        self._throttle()
        msgs = self._tl_call(lambda: self._rt.client.forward_messages(
            dst, [int(message_id)], from_peer=src), retry_on_flood=True)
        return message_to_dict(msgs[0], dst) if msgs else True

    def resolve_forward(self, chat_id, message_id):
        """Заголовок пересылки сообщения (MTProto) — откуда переслано.

        Bot API для user-пересылок источник не отдаёт (чат/номер
        оригинала несут только пересылки из каналов; часто и скрытый
        источник — forward_origin 'hidden_user') — user-сессия видит
        полный messageFwdHeader (запрос владельца 2026-12-22; фикс
        извлечения 2026-12-22 — см. _fwd_header_result). Возвращает
        словарь {'chat_id': str|None, 'message_id': int|None,
        'detail': {...}} — detail: непустые поля заголовка для лога;
        поля None — чат/номер неизвестны (автор-пользователь без
        Избранного, анонимные пересылки). Исключение — нет доступа/
        сессии (вызывающий помечает «не определён»).
        """
        entity = self._entity(chat_id)
        msgs = self._tl_call(lambda: self._rt.client.get_messages(
            entity, ids=[int(message_id)], limit=1))
        m = None
        for x in (msgs or ()):
            if x is not None:
                m = x
                break
        if m is None:
            return {'chat_id': None, 'message_id': None,
                    'detail': {'reason': 'сообщение не найдено'}}
        try:
            fw = m.forward    # ленивое свойство: на голом peer может пасть
        except Exception:
            fw = None
        if fw is None:
            return {'chat_id': None, 'message_id': None,
                    'detail': {'reason': 'заголовок отсутствует'}}
        orig = getattr(fw, 'original_fwd', fw)
        return _fwd_header_result(orig)

    def copy_message(self, from_chat_id, chat_id, message_id,
                     silent=False):
        """copy_message: не поддерживается в user-режиме — UserApiError."""
        raise UserApiError(
            'копия в user-режиме недоступна — copyMessage это метод '
            'Bot API; используй forward')

    def pin_chat_message(self, chat_id, message_id):
        """pin_chat_message: закрепить сообщение."""
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client.pin_message(
            entity, int(message_id)), retry_on_flood=True)
        return True

    def unpin_chat_message(self, chat_id, message_id=None):
        """unpin_chat_message: снять закрепление."""
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client.unpin_message(
            entity, int(message_id) if message_id else None),
            retry_on_flood=True)
        return True

    def leave_chat(self, chat_id):
        """leave_chat: покинуть чат."""
        entity = self._entity(chat_id)
        _, _, functions, types, _ = _telethon()
        if not isinstance(entity, types.Channel):
            raise UserApiError('leave поддерживается только для каналов '
                               'и супергрупп')
        self._throttle()
        self._tl_call(lambda: self._rt.client(
            functions.channels.LeaveChannelRequest(channel=entity)))
        return True


class _UserCfg:
    """Конфиг user-клиента (п154 R0902); policy-поля — прямыми
    (внешняя запись из команд/демона)."""

    def __init__(self, session_path, api_id, api_hash, timeout, notify):
        self.session_path = session_path
        self.api_id = api_id
        self.api_hash = api_hash
        self.timeout = timeout
        self.notify = notify  # callback(текст) для сообщений анти-flood


class _UserRT:
    """Рантайм user-клиента (п154 R0902)."""

    def __init__(self, entity_names=None):
        self.runner = None
        self.client = None
        self.queue = queue.Queue()
        self.entity_names = (entity_names if entity_names is not None
                             else {})
        self.update_id = 0
        self.atexit_done = False
        self.closing = False
        # п171: id владельца (self-peer) — лениво из get_me, кэш на
        # время жизни клиента; нужен для разворота
        # SAVED_MESSAGES_CHAT_ID → настоящий peer
        self.self_id = None


# ---- UserApi -------------------------------------------------------------------
class UserApi(UserApiMessagesMixin, UserApiMediaMixin,
              UserApiScheduleMixin):
    """Синхронный фасад над Telethon: методы в стиле Bot API.

    session_path — файл сессии Telethon (лежит на диске, повторный вход
    без кода). Все публичные методы бросают UserApiError с понятным текстом.

    Анти-flood (защита аккаунта при автоматизации):
      * throttle_min/throttle_max — случайная пауза перед записывающими
        операциями (человеческий темп);
      * flood_wait_cap — при FloodWait/SlowModeWait клиент сам ждёт заданное
        время (в пределах cap) и повторяет отправку один раз;
      * PeerFloodError ('не пиши незнакомцам') переводится в понятный совет.
    """

    def __init__(self, session_path, api_id, api_hash, timeout=30.0,
                 notify=None):
        # Группировка атрибутов (п154 R0902): конфиг → _cfg, рантайм →
        # _rt; policy-поля — прямыми (внешняя запись из команд/демона).
        # Значения и комментарии дословно (перенесены в холдеры).
        self._cfg = _UserCfg(str(session_path), int(api_id),
                             str(api_hash), timeout, notify)
        self.read_notify = None       # callback(chat_id, max_id): собеседник
        # прочитал твои сообщения (MTProto UpdateReadHistoryOutbox;
        # Bot API такого не передаёт — в bot-режиме колбэк не срабатывает)
        self.events_tap = None        # callback(item): копия каждого
        # события в кольцо (демон — поток REPL, п185.2; tap НЕ меняет
        # item — очередь сохраняет свой update_id); None — кольцо не нужно
        self.throttle_min = 0.0       # случайная пауза между записями, сек
        self.throttle_max = 0.0
        self.flood_wait_cap = 120.0   # макс. автосон FloodWait, сек
        # кэш имён для «голых» апдейтов: файл сессии (таблица entities
        # Telethon) + пополнение из событий с сущностями; см.
        # _load_entity_names/_remember_names (решение владельца 2026-12-20)
        self._rt = _UserRT(_load_entity_names(session_path))

    # --- инфраструктура ------------------------------------------------------
    def _ensure_runner(self):
        if self._rt.runner is None:
            self._rt.runner = _LoopThread()
            self._rt.runner.start()
        return self._rt.runner

    def run(self, coro, timeout=None):
        """run: корутина в потоке event loop (таймаут — аргумент или конфиг)."""
        return self._ensure_runner().submit(coro, timeout or self._cfg.timeout)

    def connect(self):
        """Создать клиент, подключиться, повесить обработчики событий.

        Возвращает True, если сессия уже авторизована.
        """
        if self._rt.client is not None:
            return self.is_authorized
        TelegramClient, events, _, _, _ = _telethon()

        async def _setup():
            self._rt.client = TelegramClient(self._cfg.session_path, self._cfg.api_id,
                                          self._cfg.api_hash)
            await self._rt.client.connect()
            self._rt.client.add_event_handler(self._on_message,
                                           events.NewMessage())
            self._rt.client.add_event_handler(self._on_edit,
                                           events.MessageEdited())
            self._rt.client.add_event_handler(self._on_delete,
                                           events.MessageDeleted())
            self._rt.client.add_event_handler(self._on_read,
                                           events.MessageRead())
            self._rt.client.add_event_handler(self._on_chat_action,
                                           events.ChatAction())

        try:
            # Telethon/sqlite не создают родительские папки — гарантируем
            # и сразу делаем каталог приватным (там лежат ключи сессии)
            security.create_private_dir(Path(self._cfg.session_path).parent)
            self.run(_setup())
        except UserApiError:
            raise
        except Exception as e:
            raise UserApiError(
                f'Не удалось подключиться к Telegram: '
                f'{type(e).__name__}: {e}') from None
        self._harden_session_files()
        if not self._rt.atexit_done:
            atexit.register(self.close)
            self._rt.atexit_done = True
        return self.is_authorized

    def _harden_session_files(self):
        """Файлы сессии (ключи MTProto) — права только владельца."""
        try:
            base = Path(self._cfg.session_path)
            security.harden_dir(base.parent)
            for p in base.parent.glob(base.name + '*'):
                security.harden_file(p)
        except OSError:
            pass

    @property
    def is_authorized(self):
        """is_authorized: авторизован ли Telethon-клиент (ошибка — False)."""
        if self._rt.client is None:
            return False
        try:
            return bool(self.run(self._rt.client.is_user_authorized()))
        except Exception:
            return False

    def close(self):
        """Отключиться и остановить поток event loop (идемпотентно)."""
        if self._rt.client is not None and not self._rt.closing:
            self._rt.closing = True
            try:
                async def _disc():
                    await self._rt.client.disconnect()
                self.run(_disc(), timeout=5)
            except Exception:
                pass
        if self._rt.runner is not None:
            self._rt.runner.stop()
            self._rt.runner = None
        self._rt.client = None

    def drain_queue(self):
        """Вычерпать накопленные user-апдейты из очереди (список штук).

        Демон (USER_ASISTANCE.md §5.1, решение владельца 2026-12-20)
        вычерпывает очередь и зеркалит входящие в историю чата
        (персистентный стор, маркер account:'user'); список апдейтов
        нужен вызывающему для зеркалирования. Дренаж не даёт очереди
        расти в RAM.
        """
        out = []
        try:
            while True:
                out.append(self._rt.queue.get_nowait())
        except queue.Empty:
            pass
        return out

    def _tl_call(self, coro_fn, timeout=None, retry_on_flood=False):
        """Выполнить корутину Telethon, перевести ошибки в UserApiError.

        retry_on_flood=True (отправляющие операции): при FloodWait/
        SlowModeWait — подождать заданное время (в пределах flood_wait_cap)
        и повторить один раз. PeerFloodError — понятный совет (не пиши
        незнакомцам: главный триггер ограничений аккаунта).
        """
        _, _, _, _, tl_errors = _telethon()
        attempts = 2 if retry_on_flood else 1
        for attempt in range(attempts):
            try:
                return self.run(coro_fn(), timeout)
            except UserApiError:
                raise
            except tl_errors.FloodError as e:
                seconds = int(getattr(e, 'seconds', 0) or 0)
                if (retry_on_flood and attempt + 1 < attempts
                        and 0 < seconds <= self.flood_wait_cap):
                    if self._cfg.notify:
                        self._cfg.notify(f'Telegram просит подождать {seconds} '
                                    'сек (лимит частоты) — жду...')
                    time.sleep(seconds)
                    continue
                raise UserApiError(
                    f'Лимит частоты Telegram: подожди {seconds or "?"} сек '
                    'перед следующим запросом') from None
            except tl_errors.PeerFloodError:
                raise UserApiError(
                    'Telegram запрещает отправку этому получателю '
                    '(peer flood). Не пиши незнакомцам, которые сами не '
                    'писали тебе, — это главный триггер ограничений '
                    'аккаунта') from None
            except Exception as e:
                raise UserApiError(
                    f'Telegram: {type(e).__name__}: {e}') from None

    def _throttle(self):
        """Случайная пауза перед записывающей операцией (человеческий темп).

        Нулевая, если user throttle не задан (throttle_max == 0).
        """
        hi = self.throttle_max
        if hi <= 0:
            return
        lo = max(0.0, min(self.throttle_min, hi))
        delay = random.uniform(lo, hi)
        if delay >= 1.0 and self._cfg.notify:
            self._cfg.notify(f'анти-flood пауза: {delay:.1f} сек')
        if delay > 0:
            time.sleep(delay)

    def _peer(self, chat_id):
        s = str(chat_id).strip()
        if s.startswith('@') or s.startswith('+'):
            return s  # username или телефон — строкой (int() съест '+'!)
        try:
            cid = int(s)
        except ValueError:
            raise UserApiError(f'Не удалось разобрать чат: {chat_id!r} '
                               '(нужен id, @username или +телефон)') from None
        if cid == SAVED_MESSAGES_CHAT_ID:
            return self._self_peer()   # п171: «Избранное» → self-peer
        return cid

    def _self_peer(self):
        """SAVED_MESSAGES_CHAT_ID → self-peer (id владельца), п171.

        Id берётся лениво из get_me (кэш в _rt.self_id — на время
        жизни клиента). Вызов только из синхронных методов (не из
        loop-потока: get_me ушёл бы в тот же цикл и повесился)."""
        if self._rt.self_id is None:
            if self._rt.client is None:
                raise UserApiError('user-клиент не подключён '
                                   '(«Избранное» требует аккаунта)')
            me = self.get_me_quiet()
            if not me or me.get('id') is None:
                raise UserApiError('не удалось получить id аккаунта '
                                   '(«Избранное» требует аккаунта)')
            self._rt.self_id = me['id']
        return self._rt.self_id

    def _entity(self, chat_id):
        peer = self._peer(chat_id)
        try:
            return self._tl_call(lambda: self._rt.client.get_entity(peer))
        except UserApiError:
            raise UserApiError(f'Чат {chat_id} не найден или недоступен') from None

    # --- события (вызываются из loop-потока) ----------------------------------
    def _push(self, kind, payload):
        self._rt.update_id += 1
        item = {'update_id': self._rt.update_id,
                'date': int(time.time()), kind: payload}
        self._rt.queue.put(item)
        # п185.2: копия в кольцо демона (tap ставит демон — поток
        # REPL читает op user_events; в фолбэке tap None — без
        # расходов); item НЕ мутируем — очередь сохраняет свой
        # update_id
        if self.events_tap is not None:
            self.events_tap(item)

    def _push_ring(self, kind, payload):
        """Пуш события ТОЛЬКО в кольцо (п185.2, без очереди): кольцо —
        поток REPL демона; очередь не затрагивается — дренаж/зеркало
        истории не видят событие (message_read: ноль шума)."""
        if self.events_tap is None:
            return
        self.events_tap({'date': int(time.time()), kind: payload})

    @staticmethod
    def _safe_sender(m):
        """Ленивое свойство Message.sender: None при ошибке (голые апдейты,
        пустой кэш сущностей) — обновление кэша имён не должно ронять
        обработчик события."""
        try:
            return getattr(m, 'sender', None)
        except Exception:
            return None

    def _remember_names(self, *entities):
        """Пополнить кэш имён из сущностей события.

        Контейнерные апдейты несут полные сущности (имена); голые — нет
        (см. _bare_chat_dict). Ключ — marked peer id Telethon (совпадает
        с chat_id/sender_id апдейтов): пользователь — id как есть, базовая
        группа — минус id, канал — «-100»-префикс. Сущности распознаются
        по имени класса (User/Channel/Chat) — импорт Telethon не нужен.
        """
        names = self._rt.entity_names
        for e in entities:
            if e is None:
                continue
            try:
                eid = int(e.id)
            except (TypeError, ValueError, AttributeError):
                continue
            tn = type(e).__name__
            if tn == 'User':
                full = ' '.join(x for x in (getattr(e, 'first_name', ''),
                                            getattr(e, 'last_name', ''))
                                if x)
                if full:
                    names[eid] = full
            elif tn == 'Channel':
                title = getattr(e, 'title', None)
                if title:
                    names[-(1000000000000 + eid)] = title
            elif tn == 'Chat':
                title = getattr(e, 'title', None)
                if title:
                    names[-eid] = title

    def _on_message(self, event):
        try:
            self._push('message', message_to_dict(
                event.message, getattr(event, 'chat', None),
                self._rt.entity_names))
            # кэш имён пополняется после пуша: ошибка обновления не
            # должна терять апдейт (сам _remember_names не бросает)
            self._remember_names(getattr(event, 'chat', None),
                                 self._safe_sender(event.message))
        except Exception:
            pass  # обработчик не должен ронять соединение

    def _on_edit(self, event):
        try:
            self._push('edited_message', message_to_dict(
                event.message, getattr(event, 'chat', None),
                self._rt.entity_names))
            self._remember_names(getattr(event, 'chat', None),
                                 self._safe_sender(event.message))
        except Exception:
            pass

    def _on_delete(self, event):
        try:
            self._push('message_deleted', {
                'chat_id': getattr(event, 'chat_id', None),
                'message_ids': list(getattr(event, 'message_ids', [])),
            })
        except Exception:
            pass

    def _on_read(self, event):
        """Собеседник прочитал твои сообщения до event.max_id (outbox).
        Два канала (п185.2): read_notify — колбэк (локальный UserApi
        REPL) и ring-only пуш message_read (events_tap демона — поток
        REPL; В очередь НЕ кладётся: дренаж/зеркало истории не
        затрагиваются, ноль шума)."""
        try:
            peer = getattr(event, 'peer', None)
            cid = (getattr(peer, 'channel_id', None)
                   or getattr(peer, 'user_id', None)
                   or getattr(peer, 'chat_id', None))
            if cid is None or not event.max_id:
                return
            if self.read_notify is not None:
                self.read_notify(int(cid), int(event.max_id))
            if self.events_tap is not None:
                self._push_ring('message_read',
                                {'chat_id': int(cid),
                                 'max_id': int(event.max_id)})
        except Exception:
            pass  # обработчик не должен ронять соединение

    def _on_chat_action(self, event):
        """п102 (решение владельца 2026-12-25): ChatAction — события
        жизни чата → очередь дренажа (ключ 'chat_action'; демон
        логирует в журнал). Пушатся ТОЛЬКО события состава/создания
        (участник пришёл/вышел/исключён, чат создан) — смена темы/
        фото, закрепление не логируются (шуму владельца не нужны).
        Обработчик не должен ронять соединение."""
        try:
            cid = getattr(event, 'chat_id', None)
            if cid is None:
                return
            if not (event.user_joined or event.user_added
                    or event.user_left or event.user_kicked
                    or event.created):
                return
            self._push('chat_action', {
                'chat_id': cid,
                # имя — из кэша сущностей (marked id совпадает с
                # ключами _remember_names), иначе — из события
                'chat': (self._rt.entity_names.get(cid)
                         or event.new_title),
                'user_ids': list(getattr(event, 'user_ids', None) or []),
                'joined': bool(event.user_joined),
                'added': bool(event.user_added),
                'left': bool(event.user_left),
                'kicked': bool(event.user_kicked),
                'created': bool(event.created),
            })
        except Exception:
            pass  # обработчик не должен ронять соединение

    # --- логин -----------------------------------------------------------------
    def _login_2fa(self, prompt_password, tl_errors):
        """2FA: облачный пароль (перенос дословный из login, ветка
        SessionPasswordNeededError): промпт → sign_in(password=...).
        Ошибки — UserApiError."""
        if prompt_password is None:
            raise UserApiError(
                'Включена двухэтапная аутентификация '
                '(облачный пароль)') from None
        password = prompt_password() or ''
        if not password:
            raise UserApiError('Облачный пароль не введён') from None
        try:
            # v1.48.117 (инцидент 2026-12-20): второй вызов —
            # ТОЛЬКО пароль. sign_in Telethon: ветка `elif code:`
            # игнорирует password — при code+password повторно
            # уходил SignInRequest с уже израсходованным кодом,
            # сервер отвечал SESSION_PASSWORD_NEEDED, и верный
            # пароль трактовался как «неверный». Документированный
            # flow: вызов с одним password → CheckPasswordRequest.
            self.run(self._rt.client.sign_in(password=password))
        except (tl_errors.SessionPasswordNeededError,
                tl_errors.PasswordHashInvalidError):
            raise UserApiError('Неверный облачный пароль') from None

    def login(self, phone, prompt_code, prompt_password=None):
        """Интерактивный вход: телефон → код → (пароль 2FA).

        prompt_code(sent)/prompt_password() вызываются в главном потоке
        (REPL в этот момент свободен), поэтому input()/getpass() работают.
        Если сессия уже валидна — вход выполняется без запросов.
        Возвращает dict пользователя.
        """
        self.connect()
        me = self.get_me_quiet()
        if me:
            return me  # сессия уже авторизована — повторный вход не нужен
        if not phone:
            raise UserApiError('Телефон не указан: user login <+79991234567>')
        try:
            sent = self._tl_call(
                lambda: self._rt.client.send_code_request(phone))
            code = (prompt_code(sent) or '').strip()
            code = code.replace(' ', '').replace('-', '')
            if not code:
                raise UserApiError('Код не введён')
            _, _, _, _, tl_errors = _telethon()
            try:
                self.run(self._rt.client.sign_in(
                    phone=phone, code=code,
                    phone_code_hash=sent.phone_code_hash))
            except tl_errors.SessionPasswordNeededError:
                self._login_2fa(prompt_password, tl_errors)
            except (tl_errors.PhoneCodeInvalidError,
                    tl_errors.PhoneCodeExpiredError):
                raise UserApiError('Неверный или просроченный код') from None
            except tl_errors.FloodWaitError as e:
                raise UserApiError(
                    f'Слишком много попыток: жди {e.seconds} сек') from None
        except UserApiError:
            raise
        except EOFError:
            raise UserApiError(
                'Нет терминала для ввода кода: запусти интерактивно') from None
        except Exception as e:
            raise UserApiError(
                f'Telegram: {type(e).__name__}: {e}') from None
        me = self.get_me_quiet()
        if not me:
            raise UserApiError('Не удалось войти: сессия не получена')
        # Свежий вход: файл сессии мог появиться после создания UserApi —
        # перечитать кэш имён (сущности наполнятся событиями далее)
        self._rt.entity_names = _load_entity_names(self._cfg.session_path)
        return me

    def _send_media(self, chat_id, source, force_document, opts,
                    extra=None):
        """force_document — отправка файлом (MTProto иначе тип авто-
        определяет); opts — MediaOpts (подпись/ответ/тишина; silent в
        MTProto к файлам не применяется — у send_file нет такого
        параметра, reply_to поддерживается); extra — доп. kwargs
        send_file (п175: video_note/nosound_video — флаги типа
        медиа)."""
        source = str(source)
        if not (os.path.exists(source)
                or source.startswith(('http://', 'https://'))):
            raise UserApiError(
                'В user-режиме медиа — локальный файл или URL '
                '(Bot API file_id не поддерживается)')
        entity = self._entity(chat_id)
        self._throttle()
        msg = self._tl_call(lambda: self._rt.client.send_file(
            entity, source, caption=opts.caption,
            force_document=force_document or None,
            reply_to=int(opts.reply_to) if opts.reply_to else None,
            **(extra or {})),
            timeout=self._cfg.timeout * 4, retry_on_flood=True)
        return message_to_dict(msg, entity)


class MockUserApiMessagesMixin:
    """Мок-операции сообщений: чаты, диалоги, контакты, отправка/правка/закрепление.

    Перенос из MockUserApi (R0904 — п150)."""

    def send_message(self, chat_id, text, reply_to=None, silent=False,
                     **extra):
        """Демо: send_message — фейковая квитанция отправки."""
        mid = self._next_id()
        self._schedule_reply(chat_id, text)
        # демо: сообщение будет «прочитано» через _read_delay секунд
        self._state.read_pending = (chat_id, mid, time.time() + self._state.read_delay)
        return {'message_id': mid, 'date': int(time.time()),
                'chat': {'id': chat_id, 'type': 'private',
                         'first_name': f'Чат {chat_id}'}, 'text': text}

    def get_chat(self, chat_id):
        """Демо: get_chat — карточка чата из демо-данных."""
        s = str(chat_id)
        if s == '333333333':
            return {'id': 333333333, 'type': 'private',
                    'first_name': 'Демо-друг'}
        if s == '-1009876543210':
            return {'id': -1009876543210, 'type': 'supergroup',
                    'title': 'Демо-канал'}
        return {'id': chat_id, 'type': 'private',
                'first_name': f'Чат {chat_id}'}

    def get_chat_about(self, chat_id):
        """Демо: get_chat_about — описание из демо-данных (п162)."""
        if str(chat_id) == '-1009876543210':
            return 'Демо-канал: описание (п162).'
        return ''

    def get_chat_member_count(self, chat_id):
        """Демо: get_chat_member_count — фиксированное число участников."""
        return 7

    def list_chat_members(self, chat_id, limit=20):
        """Демо: list_chat_members — участники из демо-данных."""
        demo = [
            {'id': 333333333, 'first_name': 'Демо-друг', 'last_name': '',
             'username': 'demo_friend', 'is_bot': False},
            {'id': 444444444, 'first_name': 'Аноним', 'last_name': '',
             'username': '', 'is_bot': False},
            {'id': 555000222, 'first_name': 'Демо', 'last_name': 'Бот',
             'username': 'demo_bot', 'is_bot': True},
        ]
        return demo[:max(0, limit)]

    def get_dialogs(self, limit=50):
        """Демо: get_dialogs — диалоги из демо-данных."""
        demo = [
            {'id': 333333333, 'title': 'Демо-друг', 'type': 'private',
             'username': 'demo_friend', 'unread': 2},
            {'id': -1009876543210, 'title': 'Демо-канал',
             'type': 'supergroup', 'username': '', 'unread': 0},
        ]
        return demo[:limit] if limit and limit > 0 else demo

    def get_contacts(self, limit=0):
        """Демо: get_contacts — контакты из демо-данных."""
        demo = [
            {'id': 333333333, 'first_name': 'Демо-друг', 'last_name': '',
             'username': 'demo_friend', 'phone': ''},
            {'id': 444444444, 'first_name': 'Аноним', 'last_name': '',
             'username': '', 'phone': ''},
        ]
        return demo[:limit] if limit and limit > 0 else demo

    def edit_message_text(self, chat_id, message_id, text, **extra):
        """Демо: edit_message_text — фейковая правка текста."""
        return {'message_id': message_id, 'chat': {'id': chat_id},
                'text': text}

    def edit_message_caption(self, chat_id, message_id, caption, **extra):
        """Демо: edit_message_caption — фейковая правка подписи."""
        return {'message_id': message_id, 'chat': {'id': chat_id},
                'caption': caption}

    def forward_message(self, from_chat_id, chat_id, message_id):
        """Демо: forward_message — фейковая пересылка."""
        return {'message_id': self._next_id(), 'chat': {'id': chat_id},
                'text': '(демо, переслано)'}

    def copy_message(self, from_chat_id, chat_id, message_id, **kw):
        """Демо: copy_message — фейковое копирование."""
        return {'message_id': self._next_id(), 'chat': {'id': chat_id},
                'text': '(демо, скопировано)'}

    def send_chat_action(self, chat_id, action='typing'):
        """Демо: send_chat_action — no-op (True)."""
        return True

    def delete_message(self, chat_id, message_id):
        """Демо: delete_message — no-op (True)."""
        return True

    def set_message_reaction(self, chat_id, message_id, emoji):
        """Демо: set_message_reaction — no-op (True)."""
        return True

    def pin_chat_message(self, chat_id, message_id):
        """Демо: pin_chat_message — no-op (True)."""
        return True

    def unpin_chat_message(self, chat_id, message_id=None):
        """Демо: unpin_chat_message — no-op (True)."""
        return True

    def leave_chat(self, chat_id):
        """Демо: leave_chat — no-op (True)."""
        return True


# ---- демо-режим user API --------------------------------------------------------
class MockUserApi(MockUserApiCoreMixin,
                  MockUserApiMessagesMixin,
                  MockUserApiMediaMixin,
                  MockUserApiScheduleMixin):
    """Демо: симуляция user-режима без сети и Telethon."""

    def __init__(self):
        # Группировка атрибутов (п154 R0902): счётчики/«прочтение»/
        # очередь → _state; config-поля и read_notify — прямыми.
        self.session_path = 'demo'
        self.api_id = 0
        self.api_hash = 'demo'
        self.read_notify = None      # callback(chat_id, max_id) — как в UserApi
        self._state = _MockUserState()
        now = int(time.time())
        self._state.pending = [
            {'update_id': 500, 'date': now, 'message': {
                'message_id': 11, 'date': now,
                'chat': {'id': 333333333, 'type': 'private',
                         'first_name': 'Демо-друг'},
                'from': {'id': 333333333, 'first_name': 'Демо-друг',
                         'username': 'demo_friend'},
                'text': 'Привет из user-режима (демо, офлайн)'}},
            {'update_id': 501, 'date': now, 'message': {
                'message_id': 12, 'date': now,
                'chat': {'id': -1009876543210, 'type': 'supergroup',
                         'title': 'Демо-канал'},
                'from': {'id': 444444444, 'first_name': 'Аноним'},
                'photo': [{'file_id': 'x'}], 'caption': 'Смотри фото!'}},
            {'update_id': 502, 'date': now, 'message': {
                'message_id': 13, 'date': now,
                'chat': {'id': 333333333, 'type': 'private',
                         'first_name': 'Демо-друг'},
                'from': {'id': 333333333, 'first_name': 'Демо-друг'},
                'document': {'file_id': 'CQACdemo_user_doc',
                             'file_name': 'отчёт.pdf',
                             'mime_type': 'application/pdf'}}},
        ]

    def _schedule_reply(self, chat_id, text):
        """Фейковый входящий ответ на отправку (для живого demo-chatting)."""
        self._state.reply_n += 1
        n = self._state.reply_n
        cid = str(chat_id)
        if cid == '333333333':
            chat = {'id': 333333333, 'type': 'private',
                    'first_name': 'Демо-друг'}
            sender = {'id': 333333333, 'first_name': 'Демо-друг',
                      'username': 'demo_friend'}
        elif cid == '-1009876543210':
            chat = {'id': -1009876543210, 'type': 'supergroup',
                    'title': 'Демо-канал'}
            sender = {'id': 444444444, 'first_name': 'Аноним'}
        else:
            chat, sender = _demo_fallback_peer(cid)
        self._state.pending.append({
            'update_id': 600 + n, 'date': int(time.time()),
            'message': {'message_id': 20 + n, 'date': int(time.time()),
                        'chat': chat, 'from': sender,
                        'text': f'(демо-ответ на «{str(text)[:40]}») '
                                'Продолжаем!'}})

    def _next_id(self):
        self._state.message_id += 1
        return self._state.message_id

    def _fire_read(self):
        """Срабатывает из get_updates: «прочтение» по истечении задержки."""
        rp = self._state.read_pending
        if rp and time.time() >= rp[2]:
            self._state.read_pending = None
            if self.read_notify is not None:
                try:
                    # rp — кортеж (габард выше); pylint выводит None из
                    # холдера (кортеж присваивается в миксине)
                    self.read_notify(rp[0], rp[1])  # pylint: disable=unsubscriptable-object
                except Exception:
                    pass

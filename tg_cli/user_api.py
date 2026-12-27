"""User-режим (MTProto): обёртка над Telethon с Bot-API-подобным интерфейсом.

TelegramClient и asyncio-цикл живут в отдельном daemon-потоке; все методы
синхронные — удобно для REPL/CLI. Апдейты собираются из real-time событий
в очередь (MTProto пушит их сам, никакого поллинга).

Зависимость: pip install telethon (импортируется лениво — bot-режим
работает без неё).
"""

import asyncio
import atexit
import os
import queue
import random
import sqlite3
import threading
import time
from pathlib import Path

from . import security
from .api import TelegramError, _demo_fallback_peer


class UserApiError(TelegramError):
    """Ошибка user-режима (нет сессии, нет телеона, ошибка Telegram...)."""

    def __init__(self, description):
        super().__init__(description)


def _telethon():
    """Ленивый импорт Telethon с понятной ошибкой."""
    try:
        from telethon import TelegramClient, events, functions, types
        from telethon import errors as tl_errors
        return TelegramClient, events, functions, types, tl_errors
    except ImportError:
        raise UserApiError(
            'Для user-режима нужен Telethon: pip install telethon') from None


# ---- фоновый asyncio-цикл -----------------------------------------------------
class _LoopThread:
    """Daemon-поток с собственным event loop для Telethon."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name='tg-cli-loop')

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self._ready.set()
        self.loop.run_forever()

    def start(self):
        self._thread.start()
        self._ready.wait(5)

    def submit(self, coro, timeout=None):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout)

    def stop(self):
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(timeout=3)
        except RuntimeError:
            pass


# ---- конвертеры Telethon → словари Bot API (для ui.render_*) -------------------
def user_to_dict(u):
    return {
        'id': int(u.id),
        'first_name': u.first_name or '',
        'last_name': u.last_name or '',
        'username': u.username or '',
        'is_bot': bool(getattr(u, 'bot', False)),
    }


def chat_to_dict(c):
    _, _, _, types, _ = _telethon()
    d = {'id': int(c.id)}
    if isinstance(c, types.User):
        d.update(type='private', first_name=c.first_name or '',
                 last_name=c.last_name or '', username=c.username or '')
    elif isinstance(c, types.Channel):
        d.update(type='supergroup' if c.megagroup else 'channel',
                 title=c.title or '')
        if c.username:
            d['username'] = c.username
    elif isinstance(c, types.Chat):
        d.update(type='group', title=c.title or '')
    else:  # ChatForbidden и прочее
        d.update(type='unknown', title=getattr(c, 'title', None)
                 or getattr(c, 'first_name', '') or '')
    return d


def _tl_text(obj):
    """Telethon TypeTextWithEntities (или строка) → текст (п138)."""
    if obj is None:
        return ''
    return str(getattr(obj, 'text', obj) or '')


def _load_entity_names(session_path):
    """Кэш имён из файла сессии: marked peer id → имя.

    Telethon складывает полные сущности (имена пользователей, заголовки
    чатов/каналов) в таблицу entities файла сессии — локальный источник
    имён для «голых» апдейтов (в них массивов сущностей нет). Ключи —
    marked-id Telethon (совпадают с chat_id/sender_id апдейтов:
    пользователь — без знака, базовая группа — минус, канал — «-100»).
    Чтение read-only (URI): файл держит клиент демона — snapshot-чтение
    работает даже под write-lock; нет файла/заблокирован — пустой кэш
    (имена подтянутся из событий, см. _remember_names).
    """
    path = str(session_path)
    if not path.endswith('.session'):
        path += '.session'  # конвенция SQLiteSession (EXTENSION)
    try:
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True,
                               timeout=2.0)
        try:
            rows = conn.execute(
                'SELECT id, name FROM entities WHERE name IS NOT NULL'
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return {}
    out = {}
    for rid, name in rows:
        try:
            out[int(rid)] = name
        except (TypeError, ValueError):
            continue
    return out


def _bare_chat_dict(m, names=None):
    """Минимальный чат-словарь для «голового» апдейта (event.chat=None).

    Telethon наполняет словарь сущностей события только доп. массивами
    (users/chats) контейнерных апдейтов; у голого пуша (личка —
    UpdateShortMessage, установившееся соединение) массивов нет →
    event.chat=None (документированное поведение). chat_id берём из
    peer сообщения: marked-формат Telethon (пользователь — без знака,
    базовая группа — минус, канал — «-100»-префикс); в стор пишем
    сырой id (конвенция стора) и тип по знаку marked-id (канал vs
    супергруппа — по флагу post: пост рассылки — channel). Имя чата —
    из кэша `_entity_names` (ключ — marked chat_id; сессия/события):
    личка — first_name, группа/канал — title; нет в кэше — без имени
    (обратная совместимость: автор уйдёт author_id-строкой).
    """
    cid = getattr(m, 'chat_id', None)
    if cid is None:
        return None
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return None
    name = (names or {}).get(cid)
    if cid >= 0:
        d = {'id': cid, 'type': 'private'}
        if name:
            d['first_name'] = name
        return d
    marked = -cid
    if marked > 1000000000000:
        ctype = 'channel' if getattr(m, 'post', False) else 'supergroup'
        d = {'id': marked - 1000000000000, 'type': ctype}
    else:
        d = {'id': marked, 'type': 'group'}
    if name:
        d['title'] = name
    return d


def _fwd_peer_id(peer):
    """Peer заголовка пересылки → marked id строкой (конвенция
    демона: пользователь — без знака, канал — «-100»-префикс,
    базовая группа — минус). Duck-typing: TL Peer-объекты несут
    user_id/channel_id/chat_id."""
    uid = getattr(peer, 'user_id', None)
    if uid is not None:
        return str(int(uid))
    cid = getattr(peer, 'channel_id', None)
    if cid is not None:
        return str(-(int(cid) + 1000000000000))
    chid = getattr(peer, 'chat_id', None)
    if chid is not None:
        return str(-int(chid))
    return None


# Поля messageFwdHeader для detail-лока (фикс извлечения 2026-12-22:
# реальные поля — from_id/channel_post/saved_from_*; прежний код
# resolve_forward читал message_id/peer — пустота для всех user-
# пересылок, живой кейс 2026-12-22 msg 1769/1773/1778)
_FWD_HEADER_FIELDS = ('from_id', 'from_name', 'channel_post',
                      'post_author', 'saved_from_peer',
                      'saved_from_msg_id', 'saved_from_id',
                      'saved_from_name', 'saved_date', 'psa_type')
_FWD_PEER_FIELDS = ('from_id', 'saved_from_peer', 'saved_from_id')


def _fwd_header_result(orig):
    """messageFwdHeader → карта источника пересылки.

    detail — непустые поля заголовка (для лога: одна строка на
    пересылку, пересылки редки). Маппинг best-effort:
    - saved_from_peer + saved_from_msg_id — оригинал из Избранного:
      чат-оригинал и номер в нём;
    - иначе from_id-канал/база + channel_post — номер и чат
      оригинала;
    - from_id-пользователь без saved_from_* — чат user-пересылки
      заголовок не несёт («Переслано от <имя>» — автор без чата):
      поля None, честная пометка у вызывающего."""
    detail = {}
    for name in _FWD_HEADER_FIELDS:
        v = getattr(orig, name, None)
        if v is None:
            continue
        if name in _FWD_PEER_FIELDS:
            detail[name] = f'{_fwd_peer_id(v)} ({type(v).__name__})'
        else:
            detail[name] = str(v)
    chat_out = mid_out = None
    sfp = getattr(orig, 'saved_from_peer', None)
    sfm = getattr(orig, 'saved_from_msg_id', None)
    if sfp is not None and sfm is not None:
        chat_out = _fwd_peer_id(sfp)
        mid_out = int(sfm)
    else:
        fi = getattr(orig, 'from_id', None)
        cp = getattr(orig, 'channel_post', None)
        if fi is not None and cp is not None \
                and (getattr(fi, 'channel_id', None) is not None
                     or getattr(fi, 'chat_id', None) is not None):
            chat_out = _fwd_peer_id(fi)
            mid_out = int(cp)
    return {'chat_id': chat_out, 'message_id': mid_out,
            'detail': detail}


def _message_sender(m, d, names, types):
    """Автор в записи d (перенос дословный из message_to_dict): User —
    полный словарь; иначе — id (+ имя из кэша для «голых» апдейтов,
    где автор == собеседник; нет в кэше — ID-строка)."""
    try:
        sender = getattr(m, 'sender', None)  # ленивое свойство: может пасть
    except Exception:
        sender = None
    if isinstance(sender, types.User):
        d['from'] = user_to_dict(sender)
    elif sender is not None or getattr(m, 'sender_id', None) is not None:
        sid = (getattr(sender, 'id', None) or getattr(m, 'sender_id', None))
        if sid:
            d['from'] = {'id': int(sid)}
            if sender is None:
                # «голый» апдейт: имя автора — из кэша (личка: автор ==
                # собеседник); нет в кэше — ID-строка (как прежде)
                fname = (names or {}).get(int(sid))
                if fname:
                    d['from']['first_name'] = fname


def _message_media(m, d):
    """Медиа в записи d (перенос дословный из message_to_dict):
    photo/document — особый контент, geo→location; sticker/voice/
    video_note/video/audio/animation/poll — пустой словарь по имени
    атрибута. Порядок проверок сохранён. Возвращает медиа (None —
    медиа нет)."""
    if getattr(m, 'photo', None) is not None:
        # В MTProto нет file_id в стиле Bot API (скачивание — filemsg по
        # chat_id+message_id), поэтому file_id=None: реестр файлов для
        # автодополнения user-режим не засоряет.
        d['photo'] = [{'file_id': None}]
        return 'photo'
    if getattr(m, 'document', None) is not None:
        f = getattr(m, 'file', None)
        d['document'] = {'file_name': getattr(f, 'name', '') or ''}
        return 'document'
    for attr in ('sticker', 'voice', 'video_note', 'video', 'audio',
                 'animation'):
        if getattr(m, attr, None) is not None:
            d[attr] = {}
            return attr
    if getattr(m, 'geo', None) is not None:
        d['location'] = {}
        return 'location'
    if getattr(m, 'poll', None) is not None:
        d['poll'] = {}
        return 'poll'
    return None


def message_to_dict(m, chat=None, names=None):
    """Telethon Message → словарь в стиле Bot API (для ui.render_update).

    names — кэш имён (marked peer id → имя) для «голых» апдейтов:
    имя подмешивается в чат-словарь и в fallback автора (см.
    _bare_chat_dict); None — прежнее поведение (без имён).
    """
    _, _, _, types, _ = _telethon()
    d = {'message_id': m.id}
    # out=True — моё исходящее сообщение (Telethon шлёт NewMessage и на них);
    # режим chatting фильтрует эхо по этому флагу
    d['out'] = bool(getattr(m, 'out', False))
    d['date'] = (int(m.date.timestamp()) if getattr(m, 'date', None)
                 else int(time.time()))
    # Ответ: в MTProto-событии есть только номер цитируемого сообщения
    # (reply_to_msg_id); его текст требовал бы дополнительного запроса
    # Telethon (get_reply_message) — не делаем, inbox получает хотя бы
    # факт и номер ответа. У Bot API цитируемое сообщение приходит с
    # текстом — фрагмент там разбирает _agent_msg.
    rtid = getattr(m, 'reply_to_msg_id', None)
    if rtid:
        d['reply_to_message'] = {'message_id': int(rtid)}
    if chat is not None:
        d['chat'] = chat_to_dict(chat)
    else:
        # «Голый» апдейт (event.chat=None — см. _bare_chat_dict): без
        # fallback лички молча терялись в зеркале — chat_id=None →
        # record() пропускает запись (решение владельца 2026-12-20)
        bare = _bare_chat_dict(m, names)
        if bare is not None:
            d['chat'] = bare
    _message_sender(m, d, names, types)

    text = m.message or ''
    media = _message_media(m, d)

    if media:
        if text:
            d['caption'] = text
    elif text:
        d['text'] = text
    # Самоуничтожающийся таймер (ttl, Telethon Message.ttl_period):
    # помечаем на источнике — chat_history такие сообщения не пишет
    # (условия Telegram API 1.4, п73.2); для текущего хода сообщение
    # остаётся видимым LLM (в памяти — не персист)
    ttl = getattr(m, 'ttl_period', None)
    if ttl:
        d['ttl'] = int(ttl)
    return d


class UserApiMessagesMixin:
    """Методы аккаунта в стиле Bot API: чаты, диалоги, контакты, сообщения, пересылка, закрепление.

    Перенос из UserApi (R0904 — п150)."""

    def get_me_quiet(self):
        try:
            me = self._tl_call(self._client.get_me)
            return user_to_dict(me) if me else None
        except UserApiError:
            return None

    # --- методы в стиле Bot API -------------------------------------------------
    def get_me(self):
        return user_to_dict(self._tl_call(self._client.get_me))

    def get_chat(self, chat_id):
        return chat_to_dict(self._entity(chat_id))

    def get_chat_member_count(self, chat_id):
        entity = self._entity(chat_id)
        users = self._tl_call(lambda: self._client.get_participants(entity))
        return len(users)

    def list_chat_members(self, chat_id, limit=20):
        """Список участников (Telethon get_participants) до limit человек.

        limit — защита от тяжёлых запросов к большим группам; FloodWait
        при перечислении отрабатывается как на отправке (retry_on_flood).
        """
        entity = self._entity(chat_id)
        self._throttle()
        users = self._tl_call(lambda: list(self._client.get_participants(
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
            async for d in self._client.iter_dialogs(limit=limit):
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

        return self._tl_call(_gather, timeout=self.timeout * 4,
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
            res = await self._client(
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

        return self._tl_call(_gather, timeout=self.timeout * 4,
                             retry_on_flood=True)

    def send_message(self, chat_id, text, reply_to=None, silent=False, **extra):
        entity = self._entity(chat_id)
        self._throttle()
        # parse_mode в стиле Bot API ('HTML') → режим Telethon ('html');
        # сущности готовит md_to_html (команда agent send --md)
        parse_mode = {'HTML': 'html'}.get(extra.get('parse_mode'))
        msg = self._tl_call(lambda: self._client.send_message(
            entity, text, reply_to=int(reply_to) if reply_to else None,
            parse_mode=parse_mode), retry_on_flood=True)
        return message_to_dict(msg, entity)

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
            lambda: self._client(
                functions.messages.SetTypingRequest(entity, cls())),
            retry_on_flood=True)

    def edit_message_text(self, chat_id, message_id, text, **extra):
        entity = self._entity(chat_id)
        self._throttle()
        # parse_mode в стиле Bot API ('HTML') → режим Telethon ('html');
        # сущности готовит md_to_html (команда agent edit --md)
        parse_mode = {'HTML': 'html'}.get(extra.get('parse_mode'))
        msg = self._tl_call(lambda: self._client.edit_message(
            entity, int(message_id), text, parse_mode=parse_mode),
            retry_on_flood=True)
        return message_to_dict(msg, entity)

    def edit_message_caption(self, chat_id, message_id, caption, **extra):
        # Telethon правит подпись медиа тем же edit_message (message —
        # новый текст/подпись). В живом тесте не проверено (Telethon в
        # тестовом окружении отсутствует) — как у соседей.
        return self.edit_message_text(chat_id, message_id, caption,
                                      **extra)

    def delete_message(self, chat_id, message_id):
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._client.delete_messages(
            entity, [int(message_id)]), retry_on_flood=True)
        return True

    def set_message_reaction(self, chat_id, message_id, emoji):
        # MTProto: messages.sendReaction с ReactionEmoji(emoticon=...).
        # Доступно не всем чатам (в каналах/группах — зависит от прав и
        # доступных реакций); ошибка Telethon пройдёт как UserApiError.
        _, _, functions, types, _ = _telethon()
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._client(
            functions.messages.SendReactionRequest(
                peer=entity, msg_id=int(message_id),
                reaction=[types.ReactionEmoji(emoticon=str(emoji))])),
            retry_on_flood=True)
        return True

    def forward_message(self, from_chat_id, chat_id, message_id):
        src, dst = self._entity(from_chat_id), self._entity(chat_id)
        self._throttle()
        msgs = self._tl_call(lambda: self._client.forward_messages(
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
        msgs = self._tl_call(lambda: self._client.get_messages(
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
        raise UserApiError(
            'копия в user-режиме недоступна — copyMessage это метод '
            'Bot API; используй forward')

    def pin_chat_message(self, chat_id, message_id):
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._client.pin_message(
            entity, int(message_id)), retry_on_flood=True)
        return True

    def unpin_chat_message(self, chat_id, message_id=None):
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._client.unpin_message(
            entity, int(message_id) if message_id else None),
            retry_on_flood=True)
        return True

    def leave_chat(self, chat_id):
        entity = self._entity(chat_id)
        _, _, functions, types, _ = _telethon()
        if not isinstance(entity, types.Channel):
            raise UserApiError('leave поддерживается только для каналов '
                               'и супергрупп')
        self._throttle()
        self._tl_call(lambda: self._client(
            functions.channels.LeaveChannelRequest(channel=entity)))
        return True


class UserApiMediaMixin:
    """Медиа (отправка/скачивание), результаты опросов, экспорт истории, меню команд, очередь апдейтов.

    Перенос из UserApi (R0904 — п150)."""

    def send_photo(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        return self._send_media(chat_id, source, caption, False,
                                reply_to, silent)

    def send_document(self, chat_id, doc, caption=None, reply_to=None,
                      silent=False):
        return self._send_media(chat_id, doc, caption, True, reply_to, silent)

    def send_voice(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        # user-режим: аудиофайл (Telethon сам определит тип; настоящая
        # голосовая-заметка в MTProto — отдельная тонкость, вне текущего
        # объёма)
        return self._send_media(chat_id, source, caption, False,
                                reply_to, silent)

    def send_sticker(self, chat_id, sticker, reply_to=None, silent=False):
        # user-режим: только локальный .webp-файл; эмодзи/file_id — Bot API
        sticker = str(sticker)
        if not os.path.exists(sticker):
            raise UserApiError(
                'стикер по эмодзи/file_id в user-режиме недоступен — '
                'укажи путь к .webp-файлу')
        return self._send_media(chat_id, sticker, None, False,
                                reply_to, silent)

    def download_message(self, chat_id, message_id, dest_dir='.'):
        """Скачать медиа из сообщения чата (filemsg)."""
        entity = self._entity(chat_id)
        msg = self._tl_call(lambda: self._client.get_messages(
            entity, ids=int(message_id)))
        if msg is None:
            raise UserApiError(f'Сообщение {message_id} не найдено')
        # Telethon не создаёт папку назначения сам
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        dest = self._tl_call(lambda: self._client.download_media(
            msg, file=dest_dir), timeout=self.timeout * 4)
        path = Path(str(dest))
        info = {'file_id': str(message_id),
                'file_size': path.stat().st_size if path.exists() else 0}
        return path, info

    def fetch_message(self, chat_id, message_id):
        """Скачать медиа из сообщения чата В ПАМЯТЬ (без диска): bytes.

        Для vision харнеса (п58.1): байтовый режим Telethon
        (download_media(msg, bytes) — in-memory download; докстринг
        Telethon 1.46). download_message оставлен для случаев, когда
        файл на диске нужен (agent download, транскрипция голосовых).
        """
        entity = self._entity(chat_id)
        msg = self._tl_call(lambda: self._client.get_messages(
            entity, ids=int(message_id)))
        if msg is None:
            raise UserApiError(f'Сообщение {message_id} не найдено')
        data = self._tl_call(lambda: self._client.download_media(
            msg, bytes), timeout=self.timeout * 4)
        if data is None:
            raise UserApiError('В сообщении нет медиа для скачивания')
        return data

    def poll_results(self, chat_id, message_id):
        """Результаты опроса через аккаунт (MTProto GetPollResults) — п138.

        Bot API не доставляет боту голоса (опросы односторонние); в
        dual-режиме результаты читает аккаунт владельца:
        get_messages → media.poll (Poll: question/answers/hash) →
        GetPollResultsRequest(peer, msg_id, hash) → ответ — семейство
        Updates (у Telethon Updates НЕ имеет вектора messages):
        обновлённое сообщение приезжает в updates[].message
        (UpdateNewMessage/UpdateEditMessage/...). Фолбэк: если в
        ответе сообщения нет — повторный fetch (сервер мог прикрепить
        results к сообщению после запроса); нет и там — отказ
        с диагностикой формы ответа. Возврат — словарь для LLM:
        question, options, votes (счётчики по опциям), total_voters,
        closed, public_voters, quiz, solution (викторина). Результаты
        ещё недоступны (опрос не закрыт / статистика скрыта) —
        votes=None и note.
        """
        _, _, functions, _, _ = _telethon()
        entity = self._entity(chat_id)
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            raise UserApiError(
                f'message_id — целое число: {message_id!r}') from None
        msg = self._tl_call(lambda: self._client.get_messages(
            entity, ids=mid))
        if msg is None:
            raise UserApiError(f'Сообщение {mid} не найдено')
        media = getattr(msg, 'media', None)
        poll = getattr(media, 'poll', None) if media is not None else None
        if poll is None:
            raise UserApiError(f'Сообщение {mid} — не опрос')
        req = functions.messages.GetPollResultsRequest(entity, mid,
                                                       poll.hash)
        resp = self._tl_call(lambda: self._client(req))
        target = self._poll_find_target(resp, mid, entity)
        if target is None:
            # отказ с диагностикой: что реально вернул Telegram
            # (тип ответа + длины/состав векторов)
            bits = [type(resp).__name__]
            ups = getattr(resp, 'updates', None)
            if ups is not None:
                names = ', '.join(type(x).__name__ for x in ups[:5])
                bits.append(f'updates={len(ups)}'
                            + (f' [{names}]' if names else ''))
            rmsg = getattr(resp, 'messages', None)
            if rmsg is not None:
                bits.append(f'messages={len(rmsg)}')
            raise UserApiError(
                f'Telegram не вернул сообщение с результатами '
                f'опроса #{mid} (ответ: {"; ".join(bits)})')
        tmedia = getattr(target, 'media', None)
        tresults = (getattr(tmedia, 'results', None)
                    if tmedia is not None else None)
        answers = list(getattr(poll, 'answers', None) or [])
        out = {'question': _tl_text(getattr(poll, 'question', None)),
               'options': [_tl_text(getattr(a, 'text', None))
                           for a in answers],
               'votes': None,
               'total_voters': None,
               'closed': bool(getattr(poll, 'closed', False)),
               'public_voters': bool(getattr(poll, 'public_voters',
                                              False)),
               'quiz': bool(getattr(poll, 'quiz', False))}
        self._poll_fill_results(out, answers, tresults)
        return out

    def export_history(self, chat_id, limit=None):
        """Полная история чата (user-режим): Telethon iter_messages.

        Возвращает список записей в формате inbox: message_id, date
        (epoch), out, author, author_id, text, media, file_name,
        reply_to. limit=None — вся история (итерация идёт порциями,
        FloodWait при длинной выгрузке отрабатывается как на отправке).
        Вживую не проверено (Telethon в тестовом окружении отсутствует).
        """
        entity = self._entity(chat_id)
        self._throttle()

        async def _gather():
            res = []
            async for m in self._client.iter_messages(entity, limit=limit):
                res.append(message_to_dict(m, entity))
            return res

        dicts = self._tl_call(_gather, timeout=self.timeout * 4,
                              retry_on_flood=True)
        out = []
        for d in dicts:
            sender = d.get('from') or {}
            media = file_name = None
            for key in ('photo', 'document', 'video_note', 'video',
                        'voice', 'audio', 'animation', 'sticker'):
                if key in d:
                    media = key
                    v = d[key]
                    if isinstance(v, dict) and v.get('file_name'):
                        file_name = v['file_name']
                    break
            out.append({
                'message_id': d.get('message_id'),
                'date': d.get('date'),
                'out': bool(d.get('out')),
                'author': (' '.join(x for x in (sender.get('first_name'),
                                                sender.get('last_name'))
                                    if x)
                           or sender.get('username')),
                'author_id': sender.get('id'),
                'text': d.get('text') or d.get('caption') or '',
                'media': media,
                'file_name': file_name,
                'reply_to': (d.get('reply_to_message') or {}).get(
                    'message_id'),
            })
        return out

    def set_my_commands(self, commands):
        raise UserApiError('set_my_commands доступен только в режиме '
                           'Bot API')

    def download_file(self, file_id, dest_dir='.'):
        raise UserApiError('file_id — сущность Bot API. В user-режиме: '
                           'filemsg <chat_id> <message_id>')

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, allowed_updates=None):
        """Забрать апдейты из очереди событий.

        MTProto пушит события сам (реальное время), offset не нужен;
        allowed_updates игнорируется (фильтр на стороне Telegram —
        MTProto отдаёт всё).
        timeout>0 — ждать первое событие не дольше timeout секунд
        (используется watch для отзывчивого Ctrl+C).
        """
        self.connect()
        out = []
        try:
            if timeout:
                out.append(self._queue.get(timeout=timeout))
            else:
                out.append(self._queue.get_nowait())
        except queue.Empty:
            return []
        while len(out) < limit:
            try:
                out.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return out


# ---- UserApi -------------------------------------------------------------------
class UserApi(UserApiMessagesMixin, UserApiMediaMixin):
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
        self.session_path = str(session_path)
        self.api_id = int(api_id)
        self.api_hash = str(api_hash)
        self.timeout = timeout
        self.notify = notify          # callback(текст) для сообщений анти-flood
        self.read_notify = None       # callback(chat_id, max_id): собеседник
        # прочитал твои сообщения (MTProto UpdateReadHistoryOutbox;
        # Bot API такого не передаёт — в bot-режиме колбэк не срабатывает)
        self.throttle_min = 0.0       # случайная пауза между записями, сек
        self.throttle_max = 0.0
        self.flood_wait_cap = 120.0   # макс. автосон FloodWait, сек
        self._runner = None
        self._client = None
        self._queue = queue.Queue()
        # кэш имён для «голых» апдейтов: файл сессии (таблица entities
        # Telethon) + пополнение из событий с сущностями; см.
        # _load_entity_names/_remember_names (решение владельца 2026-12-20)
        self._entity_names = _load_entity_names(session_path)
        self._update_id = 0
        self._atexit_done = False
        self._closing = False

    # --- инфраструктура ------------------------------------------------------
    def _ensure_runner(self):
        if self._runner is None:
            self._runner = _LoopThread()
            self._runner.start()
        return self._runner

    def run(self, coro, timeout=None):
        return self._ensure_runner().submit(coro, timeout or self.timeout)

    def connect(self):
        """Создать клиент, подключиться, повесить обработчики событий.

        Возвращает True, если сессия уже авторизована.
        """
        if self._client is not None:
            return self.is_authorized
        TelegramClient, events, _, _, _ = _telethon()

        async def _setup():
            self._client = TelegramClient(self.session_path, self.api_id,
                                          self.api_hash)
            await self._client.connect()
            self._client.add_event_handler(self._on_message,
                                           events.NewMessage())
            self._client.add_event_handler(self._on_edit,
                                           events.MessageEdited())
            self._client.add_event_handler(self._on_delete,
                                           events.MessageDeleted())
            self._client.add_event_handler(self._on_read,
                                           events.MessageRead())
            self._client.add_event_handler(self._on_chat_action,
                                           events.ChatAction())

        try:
            # Telethon/sqlite не создают родительские папки — гарантируем
            # и сразу делаем каталог приватным (там лежат ключи сессии)
            security.create_private_dir(Path(self.session_path).parent)
            self.run(_setup())
        except UserApiError:
            raise
        except Exception as e:
            raise UserApiError(
                f'Не удалось подключиться к Telegram: '
                f'{type(e).__name__}: {e}') from None
        self._harden_session_files()
        if not self._atexit_done:
            atexit.register(self.close)
            self._atexit_done = True
        return self.is_authorized

    def _harden_session_files(self):
        """Файлы сессии (ключи MTProto) — права только владельца."""
        try:
            base = Path(self.session_path)
            security.harden_dir(base.parent)
            for p in base.parent.glob(base.name + '*'):
                security.harden_file(p)
        except OSError:
            pass

    @property
    def is_authorized(self):
        if self._client is None:
            return False
        try:
            return bool(self.run(self._client.is_user_authorized()))
        except Exception:
            return False

    def close(self):
        """Отключиться и остановить поток event loop (идемпотентно)."""
        if self._client is not None and not self._closing:
            self._closing = True
            try:
                async def _disc():
                    await self._client.disconnect()
                self.run(_disc(), timeout=5)
            except Exception:
                pass
        if self._runner is not None:
            self._runner.stop()
            self._runner = None
        self._client = None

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
                out.append(self._queue.get_nowait())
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
                    if self.notify:
                        self.notify(f'Telegram просит подождать {seconds} '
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
        if delay >= 1.0 and self.notify:
            self.notify(f'анти-flood пауза: {delay:.1f} сек')
        if delay > 0:
            time.sleep(delay)

    def _peer(self, chat_id):
        s = str(chat_id).strip()
        if s.startswith('@') or s.startswith('+'):
            return s  # username или телефон — строкой (int() съест '+'!)
        try:
            return int(s)
        except ValueError:
            raise UserApiError(f'Не удалось разобрать чат: {chat_id!r} '
                               '(нужен id, @username или +телефон)') from None

    def _entity(self, chat_id):
        peer = self._peer(chat_id)
        try:
            return self._tl_call(lambda: self._client.get_entity(peer))
        except UserApiError:
            raise UserApiError(f'Чат {chat_id} не найден или недоступен') from None

    # --- события (вызываются из loop-потока) ----------------------------------
    def _push(self, kind, payload):
        self._update_id += 1
        self._queue.put({'update_id': self._update_id,
                         'date': int(time.time()), kind: payload})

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
        names = self._entity_names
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
                self._entity_names))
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
                self._entity_names))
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
        """Собеседник прочитал твои сообщения до event.max_id (outbox)."""
        try:
            if self.read_notify is None:
                return
            peer = getattr(event, 'peer', None)
            cid = (getattr(peer, 'channel_id', None)
                   or getattr(peer, 'user_id', None)
                   or getattr(peer, 'chat_id', None))
            if cid is None or not event.max_id:
                return
            self.read_notify(int(cid), int(event.max_id))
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
                'chat': (self._entity_names.get(cid)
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
            self.run(self._client.sign_in(password=password))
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
                lambda: self._client.send_code_request(phone))
            code = (prompt_code(sent) or '').strip()
            code = code.replace(' ', '').replace('-', '')
            if not code:
                raise UserApiError('Код не введён')
            _, _, _, _, tl_errors = _telethon()
            try:
                self.run(self._client.sign_in(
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
        self._entity_names = _load_entity_names(self.session_path)
        return me

    def _send_media(self, chat_id, source, caption, force_document,
                    reply_to=None, silent=False):
        source = str(source)
        if not (os.path.exists(source)
                or source.startswith(('http://', 'https://'))):
            raise UserApiError(
                'В user-режиме медиа — локальный файл или URL '
                '(Bot API file_id не поддерживается)')
        entity = self._entity(chat_id)
        self._throttle()
        # silent для файлов в MTProto не применяется (у send_file нет такого
        # параметра); reply_to — поддерживается
        msg = self._tl_call(lambda: self._client.send_file(
            entity, source, caption=caption,
            force_document=force_document or None,
            reply_to=int(reply_to) if reply_to else None),
            timeout=self.timeout * 4, retry_on_flood=True)
        return message_to_dict(msg, entity)

    def _poll_find_target(self, resp, mid, entity):
        """Сообщение с результатами опроса в ответе (перенос дословный
        из poll_results). Ответ — семейство Updates
        (Updates/UpdatesCombined/...): у Telethon Updates НЕ имеет
        вектора messages — обновлённое сообщение приезжает в
        updates[].message (UpdateNewMessage/UpdateEditMessage/
        UpdateNewChannelMessage/...; у UpdateShort* поля message нет —
        строка, отсеивается). Ветка messages — на всякий случай (иные
        формы ответа). Фолбэк: сервер мог прикрепить результаты к
        сообщению после запроса — повторный fetch (media.results).
        None — не найдено."""
        target = None
        for m in (getattr(resp, 'messages', None) or []):
            if getattr(m, 'id', None) == mid:
                target = m
                break
        if target is None:
            for u in (getattr(resp, 'updates', None) or []):
                m = getattr(u, 'message', None)
                if m is not None and getattr(m, 'id', None) == mid:
                    target = m
                    break
        if target is None:
            # фолбэк: сервер мог прикрепить результаты к сообщению
            # после запроса — повторный fetch (media.results)
            msg2 = self._tl_call(lambda: self._client.get_messages(
                entity, ids=mid))
            m2media = (getattr(msg2, 'media', None)
                       if msg2 is not None else None)
            if (m2media is not None
                    and getattr(m2media, 'results', None) is not None):
                target = msg2
        return target

    def _poll_fill_results(self, out, answers, tresults):
        """Счётчики голосов опроса в out (перенос дословный из
        poll_results): PollAnswerVoters.option — bytes текста опции;
        сопоставление по опции (порядок Telegram не гарантируем).
        Результаты ещё недоступны — note в out."""
        if tresults is not None and getattr(tresults, 'results', None):
            # PollAnswerVoters.option — bytes текста опции; сопоставление
            # по опции (порядок Telegram не гарантируем)
            by_option = {}
            for v in tresults.results:
                key = getattr(v, 'option', None)
                if isinstance(key, str):
                    key = key.encode('utf-8', 'replace')
                by_option[bytes(key or b'')] = int(
                    getattr(v, 'voters', 0) or 0)
            votes = []
            for a in answers:
                key = getattr(a, 'option', None)
                if isinstance(key, str):
                    key = key.encode('utf-8', 'replace')
                votes.append(by_option.get(bytes(key or b''), 0))
            out['votes'] = votes
            out['total_voters'] = getattr(tresults, 'total_voters', None)
            solution = getattr(tresults, 'solution', None)
            if solution:
                out['solution'] = str(solution)
        else:
            out['note'] = ('Результаты ещё недоступны: опрос не закрыт '
                           'или статистика скрыта (can_view_stats)')


class MockUserApiCoreMixin:
    """Идентичность и жизненный цикл мока: is_authorized, getMe, close.

    Перенос из MockUserApi (R0904 — п150)."""

    @property
    def is_authorized(self):
        return True

    def get_me(self):
        return {'id': 555000111, 'first_name': 'Демо',
                'last_name': 'Пользователь', 'username': 'demo_user',
                'is_bot': False}

    def get_me_quiet(self):
        return self.get_me()

    def close(self):
        pass


class MockUserApiMessagesMixin:
    """Мок-операции сообщений: чаты, диалоги, контакты, отправка/правка/закрепление.

    Перенос из MockUserApi (R0904 — п150)."""

    def send_message(self, chat_id, text, reply_to=None, silent=False,
                     **extra):
        mid = self._next_id()
        self._schedule_reply(chat_id, text)
        # демо: сообщение будет «прочитано» через _read_delay секунд
        self._read_pending = (chat_id, mid, time.time() + self._read_delay)
        return {'message_id': mid, 'date': int(time.time()),
                'chat': {'id': chat_id, 'type': 'private',
                         'first_name': f'Чат {chat_id}'}, 'text': text}

    def get_chat(self, chat_id):
        s = str(chat_id)
        if s == '333333333':
            return {'id': 333333333, 'type': 'private',
                    'first_name': 'Демо-друг'}
        if s == '-1009876543210':
            return {'id': -1009876543210, 'type': 'supergroup',
                    'title': 'Демо-канал'}
        return {'id': chat_id, 'type': 'private',
                'first_name': f'Чат {chat_id}'}

    def get_chat_member_count(self, chat_id):
        return 7

    def list_chat_members(self, chat_id, limit=20):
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
        demo = [
            {'id': 333333333, 'title': 'Демо-друг', 'type': 'private',
             'username': 'demo_friend', 'unread': 2},
            {'id': -1009876543210, 'title': 'Демо-канал',
             'type': 'supergroup', 'username': '', 'unread': 0},
        ]
        return demo[:limit] if limit and limit > 0 else demo

    def get_contacts(self, limit=0):
        demo = [
            {'id': 333333333, 'first_name': 'Демо-друг', 'last_name': '',
             'username': 'demo_friend', 'phone': ''},
            {'id': 444444444, 'first_name': 'Аноним', 'last_name': '',
             'username': '', 'phone': ''},
        ]
        return demo[:limit] if limit and limit > 0 else demo

    def edit_message_text(self, chat_id, message_id, text, **extra):
        return {'message_id': message_id, 'chat': {'id': chat_id},
                'text': text}

    def edit_message_caption(self, chat_id, message_id, caption, **extra):
        return {'message_id': message_id, 'chat': {'id': chat_id},
                'caption': caption}

    def forward_message(self, from_chat_id, chat_id, message_id):
        return {'message_id': self._next_id(), 'chat': {'id': chat_id},
                'text': '(демо, переслано)'}

    def copy_message(self, from_chat_id, chat_id, message_id, **kw):
        return {'message_id': self._next_id(), 'chat': {'id': chat_id},
                'text': '(демо, скопировано)'}

    def send_chat_action(self, chat_id, action='typing'):
        return True

    def delete_message(self, chat_id, message_id):
        return True

    def set_message_reaction(self, chat_id, message_id, emoji):
        return True

    def pin_chat_message(self, chat_id, message_id):
        return True

    def unpin_chat_message(self, chat_id, message_id=None):
        return True

    def leave_chat(self, chat_id):
        return True


class MockUserApiMediaMixin:
    """Мок медиа, опросов, истории, меню команд, очереди апдейтов.

    Перенос из MockUserApi (R0904 — п150)."""

    def send_photo(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id}, 'photo': [{'file_id': 'demo'}],
                'caption': caption}

    def send_document(self, chat_id, source, caption=None, reply_to=None,
                      silent=False):
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'document': {'file_id': 'demo', 'file_name': 'demo'},
                'caption': caption}

    def send_voice(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id}, 'voice': {'file_id': 'demo'},
                'caption': caption}

    def send_sticker(self, chat_id, sticker, reply_to=None, silent=False):
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'sticker': {'file_id': 'demo', 'emoji': '😀'}}

    def download_message(self, chat_id, message_id, dest_dir='.'):
        dest = Path(dest_dir) / f'demo_msg_{message_id}.txt'
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text('Демо-медиа из user-режима.\n', encoding='utf-8')
        return dest, {'file_id': str(message_id),
                      'file_size': dest.stat().st_size}

    def fetch_message(self, chat_id, message_id):
        # демо-режим: байты без сети и диска (п58.1)
        return (f'DEMO-IMAGE: медиа сообщения {message_id} '
                '(user-режим, демо).').encode('utf-8')

    def poll_results(self, chat_id, message_id):
        # демо-режим: результаты опроса без сети (п138)
        return {'question': f'Демо-опрос #{message_id}',
                'options': ['Вариант A', 'Вариант B', 'Вариант C'],
                'votes': [5, 2, 1], 'total_voters': 8,
                'closed': False, 'public_voters': False, 'quiz': False,
                'note': 'Демо: результаты условные'}

    def export_history(self, chat_id, limit=None):
        now = int(time.time())
        demo = [
            {'message_id': 1, 'date': now - 3600, 'out': False,
             'author': 'Демо-друг', 'author_id': 333333333,
             'text': 'Первое демо-сообщение (история user-режима)',
             'media': None, 'file_name': None, 'reply_to': None},
            {'message_id': 2, 'date': now - 1800, 'out': True,
             'author': 'Демо', 'author_id': 555000111,
             'text': 'Мой ответ (демо)', 'media': None,
             'file_name': None, 'reply_to': 1},
            {'message_id': 3, 'date': now - 60, 'out': False,
             'author': 'Демо-друг', 'author_id': 333333333,
             'text': '', 'media': 'photo', 'file_name': None,
             'reply_to': None},
        ]
        return demo[:limit] if limit else demo

    def set_my_commands(self, commands):
        raise UserApiError('set_my_commands доступен только в режиме '
                           'Bot API')

    def download_file(self, file_id, dest_dir='.'):
        raise UserApiError('file_id — сущность Bot API. В user-режиме: '
                           'filemsg <chat_id> <message_id>')

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, allowed_updates=None):
        self._fire_read()
        # Дренаж накопившихся апдейтов (начальные + автоответы на отправку)
        out, self._pending = self._pending, []
        return out[:limit]


# ---- демо-режим user API --------------------------------------------------------
class MockUserApi(MockUserApiCoreMixin,
                  MockUserApiMessagesMixin,
                  MockUserApiMediaMixin):
    """Демо: симуляция user-режима без сети и Telethon."""

    def __init__(self):
        self.session_path = 'demo'
        self.api_id = 0
        self.api_hash = 'demo'
        self._message_id = 900
        self._reply_n = 0
        self.read_notify = None      # callback(chat_id, max_id) — как в UserApi
        self._read_pending = None    # (chat_id, message_id, когда прочтут)
        self._read_delay = 2.0       # демо: «прочитано» через N секунд
        now = int(time.time())
        self._pending = [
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
        self._reply_n += 1
        n = self._reply_n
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
        self._pending.append({
            'update_id': 600 + n, 'date': int(time.time()),
            'message': {'message_id': 20 + n, 'date': int(time.time()),
                        'chat': chat, 'from': sender,
                        'text': f'(демо-ответ на «{str(text)[:40]}») '
                                'Продолжаем!'}})

    def _next_id(self):
        self._message_id += 1
        return self._message_id

    def _fire_read(self):
        """Срабатывает из get_updates: «прочтение» по истечении задержки."""
        rp = self._read_pending
        if rp and time.time() >= rp[2]:
            self._read_pending = None
            if self.read_notify is not None:
                try:
                    self.read_notify(rp[0], rp[1])
                except Exception:
                    pass

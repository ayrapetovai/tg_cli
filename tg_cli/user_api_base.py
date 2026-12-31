"""User-API хелперы: ошибка, ленивый телеон, цикл событий,
конверторы словарей.

Перенос дословно из user_api.py (п152, C0302 — размер
модуля); ре-экспорт через фасад user_api.py — пути импорта
потребителей не меняются."""
import asyncio
import sqlite3
import threading
import time

from .api import TelegramError

# п171 (решение владельца 2026-12-30): синтетический chat_id «Избранного»
# (Saved Messages) — self-peer-диалога владельца. В Telegram этот диалог
# имеет id владельца, тот же числовой id у личного чата бота с владельцем
# — две разные сущности под одним числом. Демон подставляет этот id
# вместо self-peer (тул chats, зеркало истории), user_api разворачивает
# его обратно в self-peer на границе вызова Telegram. Ноль не является
# валидным Telegram-id (пользователи — положительные, группы/каналы —
# отрицательные), коллизий не даёт. Использовать константу везде, где
# нужна проверка этого id, — литерал 0 не писать.
SAVED_MESSAGES_CHAT_ID = 0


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
        """start: запустить поток event loop."""
        self._thread.start()
        self._ready.wait(5)

    def submit(self, coro, timeout=None):
        """submit: корутина в loop из чужого потока (future с таймаутом)."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout)

    def stop(self):
        """stop: остановить поток event loop (идемпотентно)."""
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(timeout=3)
        except RuntimeError:
            pass


# ---- конвертеры Telethon → словари Bot API (для ui.render_*) -------------------
def user_to_dict(user):
    """user_to_dict: Telethon-пользователь → dict в стиле Bot API."""
    return {
        'id': int(user.id),
        'first_name': user.first_name or '',
        'last_name': user.last_name or '',
        'username': user.username or '',
        'is_bot': bool(getattr(user, 'bot', False)),
    }


def chat_to_dict(chat):
    """chat_to_dict: Telethon-чат → dict в стиле Bot API."""
    _, _, _, types, _ = _telethon()
    info = {'id': int(chat.id)}
    if isinstance(chat, types.User):
        info.update(type='private', first_name=chat.first_name or '',
                    last_name=chat.last_name or '', username=chat.username or '')
    elif isinstance(chat, types.Channel):
        info.update(type='supergroup' if chat.megagroup else 'channel',
                    title=chat.title or '')
        if chat.username:
            info['username'] = chat.username
    elif isinstance(chat, types.Chat):
        info.update(type='group', title=chat.title or '')
    else:  # ChatForbidden и прочее
        info.update(type='unknown', title=getattr(chat, 'title', None)
                    or getattr(chat, 'first_name', '') or '')
    # п162 (решение владельца): признак фото — photo есть у User
    # (UserProfilePhoto), Channel и Chat (ChatPhoto); пустые варианты
    # (Empty-классы без photo_id) и None — без признака. Описание
    # (about) НЕ здесь: в базовых сущностях User/Channel/Chat поля
    # about нет (TL-схема) — отдельный запрос UserApi.get_chat_about.
    photo = getattr(chat, 'photo', None)
    if getattr(photo, 'photo_id', None):
        info['has_photo'] = True
    # п166: число участников — participants_count есть у Channel и
    # Chat (доп. запроса не нужно); у User/ChatForbidden поля нет —
    # ключа не будет (как member_count у Bot API getChat: только
    # супергруппы/каналы/группы)
    pc = getattr(chat, 'participants_count', None)
    if pc:
        info['member_count'] = pc
    return info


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


def _bare_chat_dict(msg, names=None):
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
    cid = getattr(msg, 'chat_id', None)
    if cid is None:
        return None
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return None
    name = (names or {}).get(cid)
    if cid >= 0:
        info = {'id': cid, 'type': 'private'}
        if name:
            info['first_name'] = name
        return info
    marked = -cid
    if marked > 1000000000000:
        ctype = 'channel' if getattr(msg, 'post', False) else 'supergroup'
        info = {'id': marked - 1000000000000, 'type': ctype}
    else:
        info = {'id': marked, 'type': 'group'}
    if name:
        info['title'] = name
    return info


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
        value = getattr(orig, name, None)
        if value is None:
            continue
        if name in _FWD_PEER_FIELDS:
            detail[name] = f'{_fwd_peer_id(value)} ({type(value).__name__})'
        else:
            detail[name] = str(value)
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


def _message_sender(msg, msg_info, names, types):
    """Автор в записи (перенос дословный из message_to_dict): User —
    полный словарь; иначе — id (+ имя из кэша для «голых» апдейтов,
    где автор == собеседник; нет в кэше — ID-строка)."""
    try:
        sender = getattr(msg, 'sender', None)  # ленивое свойство: может пасть
    except Exception:
        sender = None
    if isinstance(sender, types.User):
        msg_info['from'] = user_to_dict(sender)
    elif sender is not None or getattr(msg, 'sender_id', None) is not None:
        sid = (getattr(sender, 'id', None) or getattr(msg, 'sender_id', None))
        if sid:
            msg_info['from'] = {'id': int(sid)}
            if sender is None:
                # «голый» апдейт: имя автора — из кэша (личка: автор ==
                # собеседник); нет в кэше — ID-строка (как прежде)
                fname = (names or {}).get(int(sid))
                if fname:
                    msg_info['from']['first_name'] = fname


def _message_media(msg, msg_info):
    """Медиа в записи (перенос дословный из message_to_dict):
    photo/document — особый контент, geo→location; sticker/voice/
    video_note/video/audio/animation/poll — пустой словарь по имени
    атрибута. Порядок проверок сохранён. Возвращает медиа (None —
    медиа нет)."""
    if getattr(msg, 'photo', None) is not None:
        # В MTProto нет file_id в стиле Bot API (скачивание — filemsg по
        # chat_id+message_id), поэтому file_id=None: реестр файлов для
        # автодополнения user-режим не засоряет.
        msg_info['photo'] = [{'file_id': None}]
        return 'photo'
    if getattr(msg, 'document', None) is not None:
        file = getattr(msg, 'file', None)
        msg_info['document'] = {'file_name': getattr(file, 'name', '') or ''}
        return 'document'
    for attr in ('sticker', 'voice', 'video_note', 'video', 'audio',
                 'animation'):
        if getattr(msg, attr, None) is not None:
            msg_info[attr] = {}
            return attr
    if getattr(msg, 'geo', None) is not None:
        msg_info['location'] = {}
        return 'location'
    if getattr(msg, 'poll', None) is not None:
        msg_info['poll'] = {}
        return 'poll'
    return None


def _reactions_to_list(reactions):
    """п189: список TL Reaction → [{'emoji': ...}] (стиль Bot API без
    total_count: MTProto-событие несёт набор реакций, но не числа —
    счётчики есть только в messages.getReactions). Реакции без
    emoticon (кастом-эмодзи по document_id) — пропускаются."""
    out = []
    for reaction in reactions or []:
        emo = getattr(reaction, 'emoticon', None)
        if emo:
            out.append({'emoji': str(emo)})
    return out


def _forward_to_dict(fwd):
    """п189: Telethon Forward (обёртка MessageFwdHeader, кастомное
    свойство Message.forward) → стиль Bot API: forward_date + автор
    (forward_from — id + имя; аноним — forward_sender_name из
    from_name/post_author). None — пересылки нет."""
    if fwd is None:
        return None
    info = {}
    date = getattr(fwd, 'date', None)
    if date:
        info['forward_date'] = int(date.timestamp())
    sender = None
    try:
        sender = fwd.sender   # ленивое свойство: может пасть
    except Exception:         # pylint: disable=broad-except — сбой резолва не фатален
        sender = None
    if sender is not None:
        sid = getattr(sender, 'id', None)
        if sid is not None:
            ent = {'id': int(sid)}
            title = (getattr(sender, 'title', None)
                     or getattr(sender, 'first_name', None))
            if title:
                ent['first_name'] = title
            info['forward_from'] = ent
    anon = (getattr(fwd, 'from_name', None)
            or getattr(fwd, 'post_author', None))
    if anon and 'forward_from' not in info:
        info['forward_sender_name'] = str(anon)
    return info or None


def _message_details_to_dict(msg):
    """п189: детали для /info в chatting (стиль Bot API): правка,
    просмотры/пересылки, закреп, via-бот, реакции, пересылка —
    отдельным словарём (message_to_dict на потолке веток/locals).
    Зеркало/inbox лишние ключи игнорируют — словарь чуть тяжелее."""
    msg_info = {}
    ed = getattr(msg, 'edit_date', None)
    if ed:
        msg_info['edit_date'] = int(ed.timestamp())
    for key in ('views', 'forwards'):
        val = getattr(msg, key, None)
        if val:
            msg_info[key] = int(val)
    if getattr(msg, 'pinned', None):
        msg_info['pinned'] = True
    vb = getattr(msg, 'via_bot_id', None)
    if vb:
        msg_info['via_bot'] = {'id': int(vb)}
    rl = _reactions_to_list(getattr(msg, 'reactions', None))
    if rl:
        msg_info['reactions'] = rl
    fd = _forward_to_dict(getattr(msg, 'forward', None))
    if fd:
        msg_info.update(fd)
    return msg_info


def message_to_dict(msg, chat=None, names=None):
    """Telethon Message → словарь в стиле Bot API (для ui.render_update).

    names — кэш имён (marked peer id → имя) для «голых» апдейтов:
    имя подмешивается в чат-словарь и в fallback автора (см.
    _bare_chat_dict); None — прежнее поведение (без имён).
    """
    _, _, _, types, _ = _telethon()
    msg_info = {'message_id': msg.id}
    # out=True — моё исходящее сообщение (Telethon шлёт NewMessage и на них);
    # режим chatting фильтрует эхо по этому флагу
    msg_info['out'] = bool(getattr(msg, 'out', False))
    msg_info['date'] = (int(msg.date.timestamp()) if getattr(msg, 'date', None)
                        else int(time.time()))
    # Ответ: в MTProto-событии есть только номер цитируемого сообщения
    # (reply_to_msg_id); его текст требовал бы дополнительного запроса
    # Telethon (get_reply_message) — не делаем, inbox получает хотя бы
    # факт и номер ответа. У Bot API цитируемое сообщение приходит с
    # текстом — фрагмент там разбирает _agent_msg.
    rtid = getattr(msg, 'reply_to_msg_id', None)
    if rtid:
        msg_info['reply_to_message'] = {'message_id': int(rtid)}
    if chat is not None:
        msg_info['chat'] = chat_to_dict(chat)
    else:
        # «Голый» апдейт (event.chat=None — см. _bare_chat_dict): без
        # fallback лички молча терялись в зеркале — chat_id=None →
        # record() пропускает запись (решение владельца 2026-12-20)
        bare = _bare_chat_dict(msg, names)
        if bare is not None:
            msg_info['chat'] = bare
    _message_sender(msg, msg_info, names, types)

    text = msg.message or ''
    media = _message_media(msg, msg_info)

    if media:
        if text:
            msg_info['caption'] = text
    elif text:
        msg_info['text'] = text
    # Самоуничтожающийся таймер (ttl, Telethon Message.ttl_period):
    # помечаем на источнике — chat_history такие сообщения не пишет
    # (условия Telegram API 1.4, п73.2); для текущего хода сообщение
    # остаётся видимым LLM (в памяти — не персист)
    ttl = getattr(msg, 'ttl_period', None)
    if ttl:
        msg_info['ttl'] = int(ttl)
    msg_info.update(_message_details_to_dict(msg))   # п189: детали для /info
    return msg_info

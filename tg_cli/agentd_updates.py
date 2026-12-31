"""Конвертация апдейтов Telegram → записи inbox (п82.1, вынесено
из agentd.py 2026-12-21).

Модульные функции без состояния демона: апдейт → словарь записи
(message/callback/reaction), маркеры цитируемых сообщений (п63),
автор пересылки (п65), приведение ID к строкам. Реэкспорт из
agentd.py сохранён (agentd._agent_msg и т.д.) — commands.py и
тесты не меняются.
"""

from .api import TelegramError
from .commands import _sender_name, _upd_msg


# Фрагмент текста цитируемого сообщения в записи inbox (контекст reply):
# полный текст сообщения может быть длинным (до 4096), для контекста
# достаточно начала; обрезка помечается многоточием.
REPLY_TEXT_LIMIT = 200


# п63: метки типа нетекстового цитируемого сообщения — маркер ответа
# самодокументирующийся («документ: photo.png» вместо голого
# «[ответ на #682]»); ключи — как в _agent_msg (Bot API
# reply_to_message)
_REPLY_TYPE_LABELS = (
    ('video_note', 'видеосообщение'),
    ('voice', 'голосовое сообщение'),
    ('audio', 'аудио'),
    ('animation', 'анимация'),
    ('video', 'видео'),
    ('sticker', 'стикер'),
    ('contact', 'контакт'),
    ('location', 'геопозиция'),
)


def _reply_label(rt):
    """Метка типа цитируемого сообщения без текста/подписи (п63).
    None — тип не опознан: в user-режиме в reply_to_message только
    номер (user_api), тогда маркер остаётся «[ответ на #ID]» — лучше
    ничего, чем неверная метка."""
    rt = rt or {}
    doc = rt.get('document')
    if isinstance(doc, dict):
        name = str(doc.get('file_name') or '').strip()
        return f'документ: {name}' if name else 'документ'
    photo = rt.get('photo')
    if isinstance(photo, list) and photo:
        return 'изображение'
    for key, label in _REPLY_TYPE_LABELS:
        if isinstance(rt.get(key), dict):
            return label
    return None


def _reply_fragment(rt):
    """Фрагмент цитируемого сообщения для маркера ответа: текст или
    подпись, а если их нет — имя файла/метка типа (п63; инцидент
    2026-12-19: ответ на png-документ давал непрозрачный «[ответ на
    #682]» — модель ответила не на тот файл). None — цитата пуста или
    тип не опознан (user-режим: только номер)."""
    rt = rt or {}
    frag = (rt.get('text') or rt.get('caption') or '').strip()
    if not frag:
        frag = _reply_label(rt) or ''
    if not frag:
        return None
    if len(frag) > REPLY_TEXT_LIMIT:
        return frag[:REPLY_TEXT_LIMIT] + '…'
    return frag


def _id_str(value):
    """Идентификатор → строка (решение владельца 2026-12-19: все ID —
    чатов/групп/авторов — строковые значения; Telegram присылает
    числа — приведение один раз на границе, при создании записи).
    None остаётся None (анонимные реакции и т.п.)."""
    return str(value) if value is not None else None


def _agent_callback(cq):
    """callback_query → запись inbox (нажатие inline-кнопки).

    Bot API в нажатии не отдаёт текст кнопки — только её данные (data);
    message — сообщение с кнопками (контекст); callback_id — для
    answerCallbackQuery (гасит «крутилку» на нажатой кнопке).
    """
    msg = cq.get('message') or {}
    chat = msg.get('chat') or {}
    sender = cq.get('from') or {}
    return {
        'type': 'callback',
        'chat_id': _id_str(chat.get('id')),
        'chat': (chat.get('title') or chat.get('first_name')
                 or chat.get('username')),
        'message_id': msg.get('message_id'),
        'callback_id': cq.get('id'),
        'date': msg.get('date'),
        'author': (_sender_name(sender)
                   or (str(sender['id'])
                       if sender.get('id') is not None else None)),
        'author_id': _id_str(sender.get('id')),
        'data': cq.get('data'),
        'text': msg.get('text') or '',
    }


def _answer_cb(api, cq):
    """answerCallbackQuery по best-effort: убирает «крутилку» кнопки."""
    try:
        api.answer_callback_query(cq.get('id'))
    except TelegramError:
        pass


def _agent_reaction(update):
    """message_reaction → запись inbox (реакция на чужое сообщение).

    Приходит отдельным апдейтом (не message): кто (user; при анонимных
    реакциях — actor_chat) изменил реакции на сообщение (message_id).
    new_reaction — полный НОВЫЙ набор реакций пользователя на это
    сообщение (пустой — все снял); old_reaction — прежний.
    Поля типа: new_reaction/old_reaction (Bot API, единственное число).
    """
    reaction = update.get('message_reaction') or {}
    chat = reaction.get('chat') or {}
    user = reaction.get('user') or {}
    actor = reaction.get('actor_chat') or {}
    emoji = [x.get('emoji') for x in (reaction.get('new_reaction') or [])
             if x.get('type') == 'emoji' and x.get('emoji')]
    return {
        'type': 'reaction',
        'chat_id': _id_str(chat.get('id')),
        'chat': (chat.get('title') or chat.get('first_name')
                 or chat.get('username')),
        'message_id': reaction.get('message_id'),
        'date': reaction.get('date'),
        'author': (_sender_name(user)
                   or (actor.get('title') or actor.get('first_name'))
                   or (str(user['id'])
                       if user.get('id') is not None else None)),
        'author_id': _id_str(user.get('id')),
        'reaction': ' '.join(emoji),
        'text': '',
    }


def _forward_author(msg):
    """Автор оригинала пересланного сообщения (п65): имя или ID
    строкой, иначе None.

    Маркеры Bot API: forward_origin (type 'user' — sender_user,
    'chat' — sender_chat, 'hidden_user' — объект скрыт, имя — из
    forward_sender_name, если отдал), устаревшие forward_from
    (пользователь) / forward_from_chat (чат) и forward_sender_name
    (анонимный автор канала). Имени нет — ID строкой; автора нет
    вовсе — None.
    """
    fo = msg.get('forward_origin')
    if isinstance(fo, dict):
        origin_type = fo.get('type')
        if origin_type == 'user':
            author = fo.get('sender_user') or {}
            return (_sender_name(author)
                    or (str(author['id']) if author.get('id') is not None
                        else None))
        if origin_type == 'chat':
            author = fo.get('sender_chat') or {}
            return (author.get('title') or author.get('first_name')
                    or author.get('username'))
        # hidden_user / неизвестный тип: объект скрыт, но имя Bot API
        # мог отдать в forward_sender_name (живой кейс 2026-12-22:
        # пересылка из Избранного — hidden_user + sender_user_name;
        # официальный клиент показывает «Переслано от <имя>»)
        name = msg.get('forward_sender_name')
        return str(name) if name else None
    author = msg.get('forward_from')
    if isinstance(author, dict):
        return (_sender_name(author)
                or (str(author['id']) if author.get('id') is not None else None))
    author = msg.get('forward_from_chat')
    if isinstance(author, dict):
        return (author.get('title') or author.get('first_name')
                or author.get('username'))
    name = msg.get('forward_sender_name')
    return str(name) if name else None


def _agent_media(msg):
    """Медиа сообщения (перенос дословный из _agent_msg): photo —
    file_id самого большого размера; у документов — тип/ключ,
    file_name, file_id. Формат стикера (решение владельца
    2026-12-23): статичный (.webp) — картинка для vision;
    анимированный (.tgs Lottie) и видео — не картинка; флаги — в
    запись (_agent_image_info решает по ним). Возвращает
    (media, file_name, file_id, sticker_anim, sticker_vid)."""
    media = file_name = file_id = None
    sticker_anim = sticker_vid = False
    photo = msg.get('photo')
    if isinstance(photo, list) and photo:
        media = 'photo'
        big = photo[-1] if isinstance(photo[-1], dict) else {}
        file_id = big.get('file_id')
    else:
        for key in ('document', 'video', 'video_note', 'voice', 'audio',
                    'animation', 'sticker'):
            value = msg.get(key)
            if isinstance(value, dict):
                media = key
                file_id = value.get('file_id')
                file_name = value.get('file_name')
                if key == 'sticker':
                    sticker_anim = bool(value.get('is_animated'))
                    sticker_vid = bool(value.get('is_video'))
                break
    return media, file_name, file_id, sticker_anim, sticker_vid


def _agent_forward_fields(msg, update):
    """Метка пересылки и источник в записи (перенос дословный из
    _agent_msg; п65, решение владельца 2026-12-19 — только пункт 1):
    forwarded/forward_author/forward_date/forward_chat/forward_mid.
    Источник оригинала, если Bot API его отдал (запрос владельца
    2026-12-22): только пересылки из каналов — forward_origin type
    'channel' несёт chat + message_id. User/chat-пересылки источника
    не несут — демон добирает из user-сессии (_resolve_forward_source).
    Текст пересланного сообщения НЕ трогаем."""
    if (msg.get('forward_origin') or msg.get('forward_from')
            or msg.get('forward_from_chat')
            or msg.get('forward_sender_name')
            or msg.get('forward_date') is not None):
        update['forwarded'] = True
        fa = _forward_author(msg)
        if fa is not None:
            update['forward_author'] = fa
        if msg.get('forward_date') is not None:
            update['forward_date'] = msg['forward_date']
        fo = msg.get('forward_origin')
        if isinstance(fo, dict) and fo.get('type') == 'channel':
            chat = fo.get('chat') or {}
            if chat.get('id') is not None:
                update['forward_chat'] = _id_str(chat['id'])
            if fo.get('message_id') is not None:
                update['forward_mid'] = fo['message_id']


def _agent_msg(raw, allow_out=False):
    """Апдейт → словарь сообщения для машины (None — не сообщение/своё).

    Свои сообщения (out=True — эхо в user-режиме) отсеиваются: агенту
    нужны входящие. allow_out=True — НЕ отсеивать: дренаж user-очереди
    (_user_drain_once) зеркалит и исходящие владельца с телефона
    (решение владельца 2026-12-22 — иначе пересылка своего сообщения
    не резолвилась: оригинала в зеркале нет); запись исходящего — с
    маркером out: true (та же форма, что у _chathistory_record_out).
    Медиа: photo — file_id самого большого размера,
    у документов — имя файла. Ответ: reply_to — номер цитируемого
    сообщения, reply_text — его текстовый фрагмент либо имя файла/
    метка типа (п63; bot-режим; user-режим — только номер).
    Пересылка: forwarded/forward_author/forward_date — факт
    пересылки и источник оригинала (п65; bot-режим); forward_chat/
    forward_mid — чат и номер оригинала, если Bot API их отдал
    (пересылки из каналов; запрос владельца 2026-12-22).
    Нажатие кнопки — запись type=callback;
    реакция на сообщение — запись type=reaction. Правка
    (edited_message) — та же запись с метками edited/edit_date.
    Служебные сообщения без контента (закрепление, состав) не
    записываются — пустая запись в inbox была бы шумом.
    Идентификаторы (chat_id/author_id) — строки: числа Telegram
    приводятся к строке на границе (решение владельца 2026-12-19).
    """
    if raw.get('message_reaction'):
        return _agent_reaction(raw)
    cq = raw.get('callback_query')
    if cq:
        return _agent_callback(cq)
    msg = _upd_msg(raw)
    if not msg:
        return None
    if msg.get('out') and not allow_out:
        return None
    chat = msg.get('chat') or {}
    sender = msg.get('from') or {}
    author = (_sender_name(sender)
              or (str(sender['id']) if sender.get('id') is not None
                  else None))
    media, file_name, file_id, sticker_anim, sticker_vid = _agent_media(msg)
    # Служебные сообщения (закрепление, состав и т.п.) контента не
    # несут — в inbox не записываем: пустая запись была бы шумом
    if not (msg.get('text') or msg.get('caption')) and media is None:
        return None
    rt = msg.get('reply_to_message') or {}
    update = {
        'chat_id': _id_str(chat.get('id')),
        'chat': (chat.get('title') or chat.get('first_name')
                 or chat.get('username')),
        # п68: тип чата (private/group/supergroup/...) — гейт
        # адресации в группах и ориентация модели
        'chat_type': chat.get('type'),
        'message_id': msg.get('message_id'),
        'date': msg.get('date'),
        'author': author,
        'author_id': _id_str(sender.get('id')),
        'text': msg.get('text') or msg.get('caption') or '',
        'media': media, 'file_name': file_name, 'file_id': file_id,
        'reply_to': rt.get('message_id'),
        'reply_text': _reply_fragment(rt),
    }
    if media == 'sticker':
        # Формат стикера для решения _agent_image_info (решение
        # владельца 2026-12-23): статичный — картинка vision,
        # анимированный/видео — нет
        update['sticker_animated'] = sticker_anim
        update['sticker_video'] = sticker_vid
    if msg.get('ttl'):
        # Самоуничтожающийся таймер (user-режим, п73.2): метка
        # проходит в запись — chat_history её не персит (условия
        # Telegram API 1.4); сообщение видно LLM для текущего хода
        update['ttl'] = msg['ttl']
    if raw.get('edited_message'):
        # правка: помечаем, чтобы агент отличал исправление от нового
        # сообщения (тот же message_id); поле есть только у правок
        update['edited'] = True
        update['edit_date'] = msg.get('edit_date')
    if msg.get('out'):
        # исходящее (allow_out — дренаж user-очереди): маркер как у
        # записи отправки (_chathistory_record_out) — честная форма
        # записи («моё исходящее», автор — владелец)
        update['out'] = True
    # Пересылка (п65, решение владельца 2026-12-19 — только пункт 1):
    # факт пересылки и источник — в полях записи (inbox →
    # export_records); текст пересланного сообщения НЕ трогаем —
    # подачу для модели не меняем
    _agent_forward_fields(msg, update)
    return update


# п102 (решение владельца 2026-12-25): служебные события жизни чата →
# журнал (logs.jsonl). Охват — все режимы (bot — апдейты, user —
# Telethon ChatAction); в inbox/харнес не кладём (модели шум не
# нужен), в chat_history не пишем — только журнал. Формат — как у
# бан-лога: чат, событие, имя чата; уровни: INFO — пришёл/вышел/
# создана группа, WARNING — исключён/ограничен/свой аккаунт покинул
# чат (владелец должен узнать, почему чат молчит).


def _svc_base(cid, title):
    """Основа строки служебного лога: чат + имя (если есть)."""
    line = f'служебное: чат={cid}'
    if title:
        line += f' имя={title!r}'
    return line


def _service_message(msg):
    """Служебные поля message → ('info'|'warning', текст журнала) или
    None (событие не служебное). Перенос дословный из _service_event:
    migrate_from/migrate_to (миграция группы),
    group_chat_created/supergroup_chat_created (создание группы),
    new_chat_members/left_chat_member (состав)."""
    chat = msg.get('chat') or {}
    base = _svc_base(_id_str(chat.get('id')),
                     chat.get('title') or chat.get('first_name'))
    mf = msg.get('migrate_from')
    if isinstance(mf, dict) and mf.get('id') is not None:
        return ('info', base + ' событие=миграция: чат мигрировал '
                'с чата=' + _id_str(mf['id']))
    mt = msg.get('migrate_to')
    if isinstance(mt, dict) and mt.get('id') is not None:
        return ('info', base + ' событие=миграция: чат мигрирует '
                'на чат=' + _id_str(mt['id']))
    if msg.get('group_chat_created') or msg.get('supergroup_chat_created'):
        return 'info', base + ' событие=группа создана'
    nm = msg.get('new_chat_members')
    if isinstance(nm, list) and nm:
        names = [_sender_name(x) or str(x.get('id'))
                 for x in nm if isinstance(x, dict)]
        if names:
            return ('info', base + ' событие=участник(и) пришли: '
                    + ', '.join(names))
    lm = msg.get('left_chat_member')
    if isinstance(lm, dict):
        name = _sender_name(lm) or str(lm.get('id'))
        return 'info', base + f' событие=участник вышел: {name}'
    return None


# my_chat_member: статус бота → ('info'|'warning', событие) — простая
# таблица (п153 R0911, решение владельца 2026-12-27); member/
# administrator/owner и неизвестные статусы — особые случаи
# (в _svc_my_chat_member)
_SVC_STATUS_EVENTS = {
    'created': ('info', 'событие=чат создан'),
    'kicked': ('warning', 'событие=бот исключён из чата'),
    'restricted': ('warning', 'событие=бот ограничен'),
    'left': ('info', 'событие=бот вышел из чата'),
}


def _svc_my_chat_member(cm):
    """my_chat_member → ('info'|'warning', текст журнала) или None
    (статус не сменился — шум). Перенос дословный из _service_event
    (п153 R0911)."""
    chat = cm.get('chat') or {}
    new_s = (cm.get('new_chat_member') or {}).get('status')
    old_s = (cm.get('old_chat_member') or {}).get('status')
    if not new_s or new_s == old_s:
        return None
    base = _svc_base(_id_str(chat.get('id')),
                     chat.get('title') or chat.get('first_name'))
    ev = _SVC_STATUS_EVENTS.get(new_s)
    if ev is not None:
        return ev[0], base + ' ' + ev[1]
    if new_s in ('member', 'administrator', 'owner'):
        if old_s in (None, 'left', 'kicked'):
            return 'info', base + ' событие=бот добавлен в чат'
        return 'info', base + f' событие=права бота: {new_s}'
    return 'info', base + f' событие=статус бота: {new_s}'


def _service_event(update):
    """Служебный апдейт Bot API → ('info'|'warning', текст журнала)
    или None (не служебное событие).

    Источники (Bot API): my_chat_member — статус БОТА в чате
    (добавлен/вышел/исключён/ограничен/создан); message со служебными
    полями — new_chat_members/left_chat_member (состав),
    migrate_from/migrate_to (миграция группы),
    group_chat_created/supergroup_chat_created (создание группы).
    my_chat_member пишется только при смене статуса (old != new) —
    иначе шум. «Чат удалён» отдельным типом не гарантировано —
    диагностика по ошибке отправки «chat not found» (_chat_not_found,
    пометка в журнале)."""
    cm = update.get('my_chat_member')
    if isinstance(cm, dict):
        return _svc_my_chat_member(cm)
    msg = update.get('message')
    if isinstance(msg, dict):
        return _service_message(msg)
    return None


def _chat_action_log(payload, my_id=None):
    """ChatAction user-режима (user_api._on_chat_action → очередь
    дренажа) → ('info'|'warning', текст журнала) или None (событие не
    логируем: смена темы/фото, закрепление — не жизнь состава).

    Свой аккаунт (my_id в user_ids — marked id пользователя совпадает
    с исходным): вышел/исключён — WARNING; Telethon не различает
    добровольный выход и исключение (UpdateChatParticipantDelete) —
    метка честная. Прочие участники — INFO."""
    if not isinstance(payload, dict):
        return None
    cid = payload.get('chat_id')
    if cid is None:
        return None
    title = payload.get('chat')
    base = f'служебное (user): чат={cid}'
    if title:
        base += f' имя={title!r}'
    uids = ', '.join(str(x) for x in (payload.get('user_ids') or []))
    mine = my_id is not None and str(my_id) in uids
    return _chat_action_event(payload, base, uids, mine)


def _chat_action_event(payload, base, uids, mine):
    """Событие состава → строка журнала (created/kicked/left/
    joined-added) или None (событие не логируем). Перенос дословный
    из _chat_action_log (п153 R0911)."""
    if payload.get('created'):
        return 'info', base + ' событие=чат создан'
    if payload.get('kicked'):
        level = 'warning' if mine else 'info'
        text = (base + ' событие=аккаунт исключён из чата' if mine
                else base + ' событие=участник исключён: ' + uids)
        return level, text
    if payload.get('left'):
        level = 'warning' if mine else 'info'
        text = ((base + ' событие=аккаунт покинул чат '
                 '(вышел или исключён — источник не различает)') if mine
                else base + ' событие=участник вышел: ' + uids)
        return level, text
    if payload.get('joined') or payload.get('added'):
        how = 'пришёл сам' if payload.get('joined') else 'добавлен'
        who = 'аккаунт' if mine else 'участник'
        return 'info', base + f' событие={who} {how}: ' + uids
    return None

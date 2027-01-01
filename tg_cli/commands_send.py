"""Команды отправки и файлов (п152, C0302: дословный перенос из
commands.py): send/reply/photo/doc/.../watch + file/filemsg/voice/
tts + отчёт участников и каталог загрузок. Слои: common, core.
Ре-экспорт — commands.py (фасад).
"""

import itertools
import os
import tempfile

from pathlib import Path

from .api import TelegramError
from .commands_common import (CommandError, _bot_events_get, _chat_and_rest,
                              _int_arg, _pop_flag, _remember_chats,
                              _remember_files, _ring_epoch_update,
                              _sender_name)
from .commands_core import CHAT_ACTIONS, command, resolve_chat_ref
from .user_api_daemon import DaemonLostError

# ---- команды: сообщения -----------------------------------------------------------
@command('send', 'send [chat_id] <текст...>',
         'Отправить текст. Флаги: --silent. Без chat_id — личка '
         'владельца (owner_id)',
         aliases=('msg',))
def cmd_send(ctx, args, ui):
    """send: отправить сообщение (--silent — без уведомления)."""
    args, silent = _pop_flag(args, ('--silent', '-s'))
    chat, rest = _chat_and_rest(ctx, args)
    text = ' '.join(rest)
    if not text:
        raise CommandError('Пустой текст сообщения')
    msg = ctx.api.send_message(chat, text, silent=silent)
    ui.success(f'Отправлено: message_id={msg.get("message_id")} → чат {chat}'
               + (' (без звука)' if silent else ''))


@command('reply', 'reply <chat_id> <message_id> <текст...>',
         'Ответить на сообщение (reply_to_message_id)')
def cmd_reply(ctx, args, ui):
    """reply: ответ на сообщение (reply_to)."""
    if len(args) < 3:
        raise CommandError('Использование: reply <chat_id> <message_id> <текст...>')
    chat, mid_s = args[0], args[1]
    text = ' '.join(args[2:])
    if not text:
        raise CommandError('Пустой текст сообщения')
    msg = ctx.api.send_message(chat, text, reply_to=_int_arg([mid_s], 0, 'message_id'))
    ui.success(f'Ответ отправлен: message_id={msg.get("message_id")}')


class MediaCmdSpec:
    """Спецификация команды отправки медиа (п155 R0917): method —
    метод API (send_photo/send_document), key — ключ реестра для
    file_id, ok_label — начало сообщения об успехе, usage — строка
    использования для ошибки. Группировка хвоста _send_media_cmd."""

    def __init__(self, method, key, ok_label, usage):
        self.method = method
        self.key = key
        self.ok_label = ok_label
        self.usage = usage


def _send_media_cmd(ctx, args, ui, spec):
    """Общий корпус команд отправки медиа (photo/doc).

    Аргументы: <chat_id> <источник> [подпись...]; отправка через метод
    API `spec.method`; при успехе file_id запоминается в реестр (ключ
    `spec.key`). `spec.ok_label` — начало сообщения об успехе,
    `spec.usage` — строка для ошибки. Вывод и поведение — как у
    исходных cmd_photo/cmd_doc.
    """
    if len(args) < 2:
        raise CommandError(f'Использование: {spec.usage}')
    chat, source = args[0], args[1]
    caption = ' '.join(args[2:]) or None
    msg = getattr(ctx.api, spec.method)(chat, source, caption)
    ui.success(f'{spec.ok_label}: message_id={msg.get("message_id")}'
               + (f' (загружен файл: {source})'
                  if os.path.exists(source) else ''))
    if msg.get(spec.key):
        _remember_files(ctx, [{'message': msg}])


@command('photo', 'photo <chat_id> <url|file_id|путь> [подпись...]',
         'Отправить фото (URL, file_id или локальный файл)')
def cmd_photo(ctx, args, ui):
    """photo: отправить фото."""
    _send_media_cmd(ctx, args, ui,
                    MediaCmdSpec('send_photo', 'photo', 'Фото отправлено',
                                 'photo <chat_id> <url|file_id|путь> '
                                 '[подпись...]'))


@command('doc', 'doc <chat_id> <путь|url|file_id> [подпись...]',
         'Отправить документ (локальный файл загружается multipart)',
         aliases=('document', 'upload'))
def cmd_doc(ctx, args, ui):
    """doc: отправить документ."""
    _send_media_cmd(ctx, args, ui,
                    MediaCmdSpec('send_document', 'document',
                                 'Документ отправлен',
                                 'doc <chat_id> <путь|url|file_id> '
                                 '[подпись...]'))


@command('forward', 'forward <откуда_chat_id> <куда_chat_id> <message_id>',
         'Переслать сообщение')
def cmd_forward(ctx, args, ui):
    """forward: переслать сообщение."""
    if len(args) < 3:
        raise CommandError('Использование: forward <откуда> <куда> <message_id>')
    msg = ctx.api.forward_message(args[0], args[1], _int_arg(args, 2, 'message_id'))
    ui.success(f'Переслано: message_id={msg.get("message_id")}')


@command('edit', 'edit <chat_id> <message_id> <новый текст...>',
         'Редактировать текст сообщения')
def cmd_edit(ctx, args, ui):
    """edit: отредактировать текст сообщения."""
    if len(args) < 3:
        raise CommandError('Использование: edit <chat_id> <message_id> <текст...>')
    mid = _int_arg(args, 1, 'message_id')
    msg = ctx.api.edit_message_text(args[0], mid, ' '.join(args[2:]))
    ui.success(f'Отредактировано: message_id={msg.get("message_id", mid)}')


@command('delete', 'delete <chat_id> <message_id>', 'Удалить сообщение',
         aliases=('rm', 'del'))
def cmd_delete(ctx, args, ui):
    """delete: удалить сообщение."""
    if len(args) < 2:
        raise CommandError('Использование: delete <chat_id> <message_id>')
    ctx.api.delete_message(args[0], _int_arg(args, 1, 'message_id'))
    ui.success('Сообщение удалено')


@command('pin', 'pin <chat_id> <message_id>', 'Закрепить сообщение')
def cmd_pin(ctx, args, ui):
    """pin: закрепить сообщение."""
    if len(args) < 2:
        raise CommandError('Использование: pin <chat_id> <message_id>')
    ctx.api.pin_chat_message(args[0], _int_arg(args, 1, 'message_id'))
    ui.success('Сообщение закреплено')


@command('unpin', 'unpin [chat_id] [message_id]',
         'Открепить сообщение (без message_id — последнее закреплённое)')
def cmd_unpin(ctx, args, ui):
    """unpin: снять закрепление."""
    chat, rest = _chat_and_rest(ctx, args)
    mid = _int_arg(rest, 0, 'message_id', default=None) if rest else None
    ctx.api.unpin_chat_message(chat, mid)
    ui.success('Откреплено' + (f': message_id={mid}' if mid else ''))


def _remember_chat_photo(ctx, info):
    """Фото чата (getChat) -> знакомые файлы.

    Bot API: getChat отдаёт ChatPhoto ({small_file_id,
    small_photo_file_id}); фото в сообщениях — список PhotoSize
    ({file_id}). В реестр кладём все идентификаторы. У ChatPhoto нет
    file_unique_id (п108) — uid не передаём.
    """
    title = (info.get('title') or info.get('first_name')
             or str(info.get('id', '?')))
    photo = info.get('photo')
    ids = []
    if isinstance(photo, dict):
        ids = [photo.get('small_file_id'), photo.get('small_photo_file_id'),
               photo.get('file_id')]
    elif isinstance(photo, list) and photo and isinstance(photo[-1], dict):
        ids = [photo[-1].get('file_id')]
    store = ctx.config.runtime
    for fid in ids:
        if fid:
            store.remember_file(fid, None, f'фото чата {title}')


# ---- команды: чаты --------------------------------------------------------------------
@command('chat', 'chat <chat_id>',
         'Информация о чате (getChat); фото чата запоминается для file')
def cmd_chat(ctx, args, ui):
    """chat: информация о чате (getChat; фото чата — в реестр для file)."""
    if not args:
        raise CommandError('Использование: chat <chat_id>')
    info = ctx.api.get_chat(args[0])
    ui.print(ui.render_chat(info))
    _remember_chat_photo(ctx, info)


@command('members', 'members <chat_id> [N]',
         'Участники чата: число + список (до N человек, по умолчанию 20; '
         'список есть в user-режиме)')
def cmd_members(ctx, args, ui):
    """members: участники чата (число + список до N)."""
    if not args:
        raise CommandError('Использование: members <chat_id> [N]')
    limit = _int_arg(args, 1, 'N', default=20)
    if limit <= 0:
        raise CommandError('N должно быть целым положительным числом')
    _members_report(ctx.api, args[0], limit, ui, None)


@command('typing', 'typing <chat_id> [действие]',
         'Показать статус в чате (typing, record_voice, upload_photo, ...)')
def cmd_typing(ctx, args, ui):
    """typing: показать статус в чате (typing/record_voice/...)."""
    if not args:
        raise CommandError('Использование: typing <chat_id> [действие]')
    action = args[1] if len(args) > 1 else 'typing'
    if action not in CHAT_ACTIONS:
        raise CommandError(f'Неизвестное действие: {action}. '
                           f'Доступные: {", ".join(sorted(CHAT_ACTIONS))}')
    ctx.api.send_chat_action(args[0], action)
    ui.success(f'Действие «{action}» отправлено в чат {args[0]}')


@command('leave', 'leave <chat_id>', 'Покинуть чат (бот выходит из группы)')
def cmd_leave(ctx, args, ui):
    """leave: покинуть чат (бот выходит из группы)."""
    if not args:
        raise CommandError('Использование: leave <chat_id>')
    ctx.api.leave_chat(args[0])
    ui.success(f'Бот покинул чат {args[0]}')


@command('userphoto', 'userphoto <chat_id>',
         'Фото профиля пользователя (getUserProfilePhotos, Bot API): '
         'id фото уходят в реестр для команды file')
def cmd_userphoto(ctx, args, ui):
    """userphoto: фото профиля пользователя (id — в реестр для file)."""
    if not args:
        raise CommandError('Использование: userphoto <chat_id>')
    if not hasattr(ctx.api, 'get_user_profile_photos'):
        raise CommandError('userphoto доступен только в режиме Bot API '
                           '(в user-режиме фото чата — через Telethon)')
    uid = resolve_chat_ref(ctx.config, args[0])
    data = ctx.api.get_user_profile_photos(uid)
    photos = [photo for group in (data.get('photos') or [])
              for photo in group if isinstance(photo, dict)]
    if not photos:
        ui.warn(f'Фото профиля не найдены (или чат не личный): {uid}')
        return
    name = ''
    try:
        info = ctx.api.get_chat(uid)
        name = info.get('title') or info.get('first_name') or ''
    except Exception:
        pass
    store = ctx.config.runtime
    for photo in photos:
        if photo.get('file_id'):
            size = f" {photo.get('width', '?')}x{photo.get('height', '?')}"
            store.remember_file(
                photo['file_id'], photo.get('file_unique_id'),
                (f'фото профиля {name}' if name
                 else 'фото профиля').strip() + size)
    ui.success(f'Фото профиля: {len(photos)} шт — id в реестре файлов '
               '(Tab у file, список — files)')


@command('files', 'files', 'Список знакомых файлов (для Tab у команды file)',
         aliases=('lsf',))
def cmd_files(ctx, args, ui):
    """files: знакомые файлы (реестр: имя/file_id)."""
    files = ctx.config.runtime.get_files()
    if not files:
        ui.warn('Пока нет знакомых файлов — копятся из updates/watch/'
                'chatting, фото чатов и отправленных photo/doc')
        return
    ui.print(f'Знакомых файлов: {len(files)}')
    for fid, hint in sorted(files.items(), key=lambda kv: str(kv[1])):
        ui.print(f'  {hint}  →  {fid}')


# ---- поиск команды chats (п208) -----------------------------------------------------

# Транслитерация кириллицы → латиница (п208, владелец: «транслит
# должен работать в обе стороны»): базовый вариант; неоднозначные
# буквы — в _TRANS_ALT (раскрываются в варианты).
_TRANSLIT = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'i', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'h', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
}

# Неоднозначные буквы → альтернативные варианты транслита (расслабленный
# критерий, п208): «Принц» — prints/princ/prins и т.п.
_TRANS_ALT = {
    'ц': ('ts', 'c', 's'), 'х': ('h', 'x'), 'й': ('i', 'y'),
    'ы': ('y', 'i'), 'я': ('ya', 'ia'), 'ю': ('yu', 'iu'),
    'щ': ('sch', 'shch', 'sh'),
}

# Потолок вариантов транслита на строку (защита от взрывного роста)
_TRANS_VARIANT_CAP = 64


def _norm_text(text):
    """Нормализация для поиска: нижний регистр, ё→е, лишние пробелы
    сворачиваются (п208)."""
    return ' '.join(str(text or '').lower().replace('ё', 'е').split())


def _translit_variants(text):
    """Варианты латинской транслитерации кириллической строки (п208):
    базовый + декартово произведение альтернатив неоднозначных букв
    (потолок — _TRANS_VARIANT_CAP). Без кириллицы — [text]."""
    if not any(ch in _TRANSLIT for ch in text):
        return [text]
    choices = [(_TRANS_ALT[ch] if ch in _TRANS_ALT
                else (_TRANSLIT.get(ch, ch),)) for ch in text]
    out = []
    for combo in itertools.product(*choices):
        out.append(''.join(combo))
        if len(out) >= _TRANS_VARIANT_CAP:
            break
    return out


def _match_score(query, field):
    """Нормализованные запрос и поле: (оценка, позиция): 0 — точное,
    1 — префикс, 2 — подстрока; None — не совпало (п208)."""
    if not query or not field:
        return None
    if query == field:
        return (0, 0)
    if field.startswith(query):
        return (1, 0)
    pos = field.find(query)
    return (2, pos) if pos >= 0 else None


def _field_score(q, q_trans, field):
    """Лучшее совпадение нормализованного запроса с одним полем:
    (оценка, позиция); None — не совпало (п208): прямое совпадение,
    транслит запроса, транслит поля (транслит-совпадения — +3)."""
    f = _norm_text(field)
    if not f:
        return None
    direct = _match_score(q, f)
    translit = ([_match_score(qt, f) for qt in q_trans]
                + [_match_score(q, fv) for fv in _translit_variants(f)
                   if fv != f])
    translit = [(m[0] + 3, m[1]) for m in translit if m]
    cands = [c for c in [direct] + translit if c]
    return min(cands) if cands else None


def _chats_search(rows, query):
    """Поиск знакомых чатов (п208): название / @username / chat_id;
    транслит в обе стороны («Полина» ↔ «Polina»); расслабленный
    критерий — подстрока в любом месте. Возврат — строки (chat_id,
    title) от менее релевантных к более релевантным (владелец: «чем
    более релевантно совпадение — тем ниже в списке выдачи»). Оценка:
    0 точное, 1 префикс, 2 подстрока; транслит-совпадения — +3 (прямые
    того же вида ценнее)."""
    q = _norm_text(query)
    q_trans = [v for v in _translit_variants(q) if v != q]
    scored = []
    for order, (cid, title, username) in enumerate(rows):
        best = None
        for field in (title, username, cid):
            m = _field_score(q, q_trans, field)
            if m is None:
                continue
            cand = (m[0], m[1], order)
            if best is None or cand < best:
                best = cand
        if best is not None:
            scored.append((best, (cid, title)))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in scored]


@command('chats', 'chats [запрос]',
         'Список знакомых чатов (реестр: демон и updates/watch); '
         'запрос — поиск по названию/@username/chat_id, транслит '
         'в обе стороны (п208); все слова аргументов — один запрос',
         aliases=('ls',))
def cmd_chats(ctx, args, ui):
    """chats: знакомые чаты (реестр); запрос — поиск (п208: все слова
    аргументов — один запрос)."""
    rows = ctx.config.runtime.get_chat_rows()
    if not rows:
        ui.warn('Пока нет знакомых чатов — демон наполняет реестр из '
                'апдейтов/chats; также выполни "updates" или "watch"')
        return
    query = ' '.join(args).strip()
    if not query:
        def sort_key(row):
            try:
                return (0, int(row[0]))
            except ValueError:
                return (1, row[0])
        ui.table(['chat_id', 'Название'],
                 sorted(((r[0], r[1]) for r in rows), key=sort_key))
        return
    found = _chats_search(rows, query)
    if not found:
        ui.warn(f'По запросу «{query}» ничего не найдено')
        return
    ui.table(['chat_id', 'Название'], found)


# ---- команды: updates -------------------------------------------------------------------
@command('updates', 'updates [limit]',
         'Показать новые апдейты (без потребления offset)', aliases=('inbox',))
def cmd_updates(ctx, args, ui):
    """updates: новые апдейты без потребления offset (alias: inbox)."""
    limit = _int_arg(args, 0, 'limit', default=20)
    # п185.5: bot-опрос через кольцо демона (демон доступен — второй
    # потребитель getUpdates не вырывает апдейты у poller-а); демон
    # недоступен — прямой вызов (прозрачный фолбэк)
    get = _bot_events_get(ctx)
    # п210: offset=None — курсора нет, эпоха не нужна
    updates, _epoch = get(offset=None, timeout=0, limit=limit)
    if not updates:
        ui.print('Новых апдейтов нет')
        return
    _remember_chats(ctx, updates)
    _remember_files(ctx, updates)
    for update in updates:
        ui.print(ui.render_update(update))
    ui.dim(f'— всего: {len(updates)}')


@command('watch', 'watch [interval_sec]',
         'Получать сообщения в реальном времени (Ctrl+C — стоп, срабатывает '
         'сразу; поллинг дробится на чанки ≤2 сек)',
         aliases=('listen',))
def cmd_watch(ctx, args, ui):
    """watch: поллинг апдейтов в реальном времени (Ctrl+C — стоп)."""
    interval = max(1, min(_int_arg(args, 0, 'interval', default=2), 60))
    # Короткие чанки: блокирующий recv короче 2 сек → Ctrl+C interrupt'ит
    # интерпретатор между чанками почти мгновенно.
    chunk = min(interval, 2)
    # п211: старт с offset=None — как приёмник chatting: сохранённый в
    # конфиге offset принадлежит кольцу, которое могло умереть вместе
    # с демоном (устарелость: первый опрос отфильтровал бы свежие
    # события старым курсором); кольцо — хвостовой буфер, свежий старт
    # перечитывает его целиком. Запись set_last_offset сохранена —
    # диагностика (user status)
    offset = None
    ring_epoch = None   # п210: эпоха кольца демона — валидность offset
    ui.info(f'Слушаю апдейты (Ctrl+C — остановка, чанк {chunk}c)...')
    count = 0
    empty_polls = 0
    try:
        while True:
            try:
                # п185.5: bot-опрос через кольцо демона (демон
                # доступен); демон недоступен — прямой вызов
                # (прозрачный фолбэк; маршрут перепрашивается на
                # каждой итерации)
                updates, resp_epoch = _bot_events_get(ctx)(
                    offset=offset, timeout=chunk,
                    socket_timeout=chunk + 3)
                # п210: демон перезапускался — кольцо новое, offset
                # устарел (seq/синтетика считаются от начала процесса):
                # сброс в ноль и переспрос (события этого ответа
                # отброшены — их отфильтровал старый курсор)
                restart, ring_epoch = _ring_epoch_update(ring_epoch,
                                                         resp_epoch)
                if restart:
                    offset = None
                    continue
            except DaemonLostError:
                # п185.4: демон умер — прозрачный фолбэк на локальный
                # UserApi (user.session освобождён); поллинг
                # продолжается (offset локальный UserApi игнорирует —
                # курсор кольца не критичен)
                ui.warn('Демон умер — перехожу на локальный UserApi '
                        '(user.session освобождён)')
                try:
                    ctx.fallback_from_daemon()
                except CommandError as e:
                    ui.error(f'Локальный UserApi недоступен — watch '
                             f'остановлен: {e}')
                    break
                continue
            except TelegramError as e:
                # Сетевой таймаут — не конец света, продолжаем поллинг
                if getattr(e, 'is_timeout', False):
                    ui.dim('(сеть молчит, продолжаю...)')
                    continue
                raise
            for update in updates:
                ui.print(ui.render_update(update))
                # п191: конвенция курсора — «последний обработанный id»
                # (без +1: фильтр кольца строгий >, прямой Bot API путь
                # конвертирует адаптер _direct); без id не двигаем
                uid = update.get('update_id')
                if uid is not None:
                    offset = uid
                count += 1
            if updates:
                empty_polls = 0
                ctx.config.set_last_offset(offset)
                _remember_chats(ctx, updates)
                _remember_files(ctx, updates)
            else:
                empty_polls += 1
                if ctx.demo and empty_polls >= 2:
                    ui.dim('(демо-режим: фейковые апдейты закончились, стоп)')
                    break
    except KeyboardInterrupt:
        ui.warn(f'\nОстановка. Получено апдейтов: {count}. '
                f'Offset сохранён: {offset}')
        ctx.config.set_last_offset(offset)


def _fmt_member(user):
    """Одна строка участника: имя, @username, отметка бота, id."""
    name = _sender_name(user)
    parts = []
    if user.get('username'):
        parts.append('@' + str(user['username']))
    if user.get('is_bot'):
        parts.append('бот')
    if name is None:
        # без имени id используется как имя — в скобках не дублируем
        name = f'id {user.get("id", "?")}'
    elif user.get('id') is not None:
        parts.append(f'id {user["id"]}')
    return '  ' + name + (' (' + ', '.join(parts) + ')' if parts else '')


def _members_report(api, chat, limit, ui, buf):
    """Отчёт об участниках: число + список до limit человек.

    User-режим: список берётся из Telegram (list_chat_members, у Telethon
    get_participants с лимитом). Bot API списка участников не отдаёт —
    печатаем число и знакомых из сессии chatting (buf; в основном
    режиме buf=None — только число).
    """
    def no_list_report():
        """Списка нет (bot-режим или запрос не удался): число +
        знакомые из этой сессии (buf). Перенос дословный из хвоста
        _members_report."""
        try:
            count = api.get_chat_member_count(chat)
            ui.success(f'Участников: {count}')
        except TelegramError:
            ui.warn('Число участников недоступно (в личном чате его нет)')
        seen = []            # порядок встречи (для вывода)
        seen_set = set()     # membership O(1) вместо скана списка
        for e in (buf or ()):
            w = e.get('who')
            if w and w not in seen_set:
                seen_set.add(w)
                seen.append(w)
        if not seen:
            if not can_list:
                ui.dim('Bot API не отдаёт список участников чата')
            return
        src = ('Telegram участников не вернул — знакомые из этой сессии:'
               if can_list else
               'Bot API список не отдаёт — знакомые из этой сессии:')
        ui.dim(src)
        for w in seen[:limit]:
            ui.print('  ' + w)
        if len(seen) > limit:
            ui.dim(f'  ...и ещё {len(seen) - limit}')

    can_list = hasattr(api, 'list_chat_members')
    shown = []
    if can_list:
        try:
            shown = api.list_chat_members(chat, limit) or []
        except TelegramError as e:
            ui.dim(f'Список участников из Telegram не получен: {e}')
    if shown:
        ui.print(f'Участники (показаны до {limit}):')
        for user in shown:
            ui.print(_fmt_member(user))
        try:
            total = api.get_chat_member_count(chat)
        except TelegramError:
            total = None
        if total is not None and total > len(shown):
            ui.dim(f'  Всего: {total}, показаны {len(shown)}')
        return
    # списка нет (bot-режим или запрос не удался): число + знакомые
    no_list_report()


def _downloads_from_registry():
    """Windows: папка Downloads из реестра (User Shell Folders)."""
    import winreg
    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r'Software\Microsoft\Windows\CurrentVersion\Explorer'
        r'\User Shell Folders')
    try:
        # GUID 'Downloads' из User Shell Folders (может быть REG_EXPAND_SZ)
        val, _ = winreg.QueryValueEx(
            key, '{374DE290-123F-4565-9164-39C4925E467B}')
    finally:
        winreg.CloseKey(key)
    return Path(os.path.expandvars(str(val)))


def _downloads_from_xdg():
    """Linux/macOS: XDG_DOWNLOAD_DIR из ~/.config/user-dirs.dirs."""
    path = Path.home() / '.config' / 'user-dirs.dirs'
    for ln in path.read_text(encoding='utf-8').splitlines():
        ln = ln.strip()
        if ln.startswith('XDG_DOWNLOAD_DIR='):
            raw = ln.split('=', 1)[1].strip().strip('"')
            return Path(os.path.expandvars(os.path.expanduser(raw)))
    raise OSError('XDG_DOWNLOAD_DIR не задан')


def default_download_dir():
    """Папка загрузки по умолчанию: системный Downloads пользователя.

    Порядок: реестр (Windows) / XDG (Linux/macOS) -> ~/Downloads -> ~.
    Ошибки чтения глотаются — источник считается непригодным.
    """
    for getter in (_downloads_from_registry, _downloads_from_xdg):
        try:
            path = getter()
        except (OSError, ImportError, ValueError):
            path = None
        if path is not None and path.is_dir():
            return path
    fallback = Path.home() / 'Downloads'
    return fallback if fallback.is_dir() else Path.home()


@command('file', 'file <file_id> [папка]',
         'Скачать файл по file_id (getFile; лимит Bot API ~20 МБ); '
         'без папки — системный Downloads; Tab дополняет знакомые файлы: '
         'имя_файла/file_id')
def cmd_file(ctx, args, ui):
    """file: скачать файл по file_id (лимит Bot API ~20 МБ)."""
    if not args:
        raise CommandError(
            'Использование: file <file_id> [папка]. Знакомые файлы (Tab) '
            'копятся из updates/watch/chatting, фото чатов и photo/doc; '
            'список — команда files')
    # без явной папки — системная папка загрузок пользователя
    dest_dir = args[1] if len(args) > 1 else str(default_download_dir())
    path, info = ctx.api.download_file(args[0], dest_dir)
    ui.success(f'Сохранено: {path} ({info.get("file_size", "?")} байт)')


@command('filemsg', 'filemsg <chat_id> <message_id> [папка]',
         'Скачать медиа из сообщения чата (user-режим)',
         aliases=('dl',))
def cmd_filemsg(ctx, args, ui):
    """filemsg: скачать медиа из сообщения чата (user-режим)."""
    if len(args) < 2:
        raise CommandError(
            'Использование: filemsg <chat_id> <message_id> [папка]')
    api = ctx.api
    if not hasattr(api, 'download_message'):
        raise CommandError('filemsg доступен только в user-режиме '
                           '(user on / user login)')
    dest_dir = args[2] if len(args) > 2 else '.'
    path, info = api.download_message(args[0], args[1], dest_dir)
    ui.success(f'Сохранено: {path} ({info.get("file_size", "?")} байт)')


@command('voice', 'voice <file_id|файл> [модель]',
         'Распознать речь в текст: file_id — скачать из чата, путь — '
         'локальный файл (user-режим: сначала filemsg, потом voice <путь>). '
         'Один раз: voice setup [модель] — движок и модель скачаются '
         'в <каталог конфига>/models; по умолчанию small. Удалить модель: '
         'voice remove [модель]')
def cmd_voice(ctx, args, ui):
    """voice: распознать речь в текст (setup/remove — управление моделью)."""
    from . import voice as voice_mod
    if args and args[0].lower() == 'setup':
        model = args[1] if len(args) > 1 else None
        try:
            res = voice_mod.setup(ctx.config, model,
                                  notify=lambda msg: ui.dim('   ' + msg))
        except voice_mod.VoiceError as e:
            raise CommandError(str(e)) from None
        ui.success(f'Распознавание готово: модель «{res["model"]}» '
                   f'→ {res["dir"]}')
        return
    if args and args[0].lower() in ('remove', 'rm', 'clean'):
        model = args[1] if len(args) > 1 else None
        try:
            res = voice_mod.remove(ctx.config, model)
        except voice_mod.VoiceError as e:
            raise CommandError(str(e)) from None
        if not res['removed']:
            ui.print('Модели не найдены — удалять нечего '
                     f'({res["dir"]})')
            return
        mb = res['freed'] / (1024 * 1024)
        names = ', '.join(res['removed'])
        ui.success(f'Удалено: {names} — освобождено {mb:.1f} МБ '
                   f'(маркер установки снят)')
        return
    if not args:
        raise CommandError(
            'Использование: voice <file_id|файл> [модель], '
            'voice setup [модель] или voice remove [модель]')
    src, model = args[0], args[1] if len(args) > 1 else None
    try:
        if os.path.exists(src):
            res = voice_mod.transcribe(ctx.config, src, model)
        else:
            # file_id (bot-режим): во временную папку и распознавание
            with tempfile.TemporaryDirectory(prefix='tgcli_voice_') as tdir:
                path, _info = ctx.api.download_file(src, tdir)
                res = voice_mod.transcribe(ctx.config, path, model)
    except voice_mod.VoiceError as e:
        raise CommandError(str(e)) from None
    ui.print('Распознано'
             + (f' (язык: {res["language"]}, модель: {res["model"]})'
                if res.get('language') else '') + ':')
    ui.print('  ' + (res['text'] or '(пусто — речь не услышана)'))


def _tts_remove(ctx, ui, args):
    """tts remove|rm — удаление голоса + квитанция. Перенос дословный
    из cmd_tts."""
    from . import tts as tts_mod
    voice = args[1] if len(args) > 1 else None
    try:
        res = tts_mod.remove(ctx.config, voice)
    except tts_mod.TtsError as e:
        raise CommandError(str(e)) from None
    if not res['removed']:
        ui.print('Голоса не найдены — удалять нечего '
                 f'({res["dir"]})')
        return
    kb = res['freed'] / 1024
    names = ', '.join(res['removed'])
    ui.success(f'Удалено: {names} — освобождено {kb:.0f} КБ '
               '(маркер установки снят)')


@command('tts', 'tts <текст...> [файл.ogg|файл.wav]',
         'Синтез речи (текст → голосовое, Piper): «tts Привет мир» — '
         'синтезирует фразу в tts_out.ogg (или в указанный файл). Один '
         'раз: tts setup [голос] — движок piper-tts и голос скачаются '
         'в <каталог конфига>/models (по умолчанию ru_RU-dmitri-medium); '
         'список голосов: tts voices. Удалить: tts remove [голос]')
def cmd_tts(ctx, args, ui):
    """tts: синтез речи (Piper; setup/voices/remove — управление голосом)."""
    from . import tts as tts_mod
    sub = args[0].lower() if args else ''
    if sub == 'setup':
        voice = args[1] if len(args) > 1 else None
        try:
            res = tts_mod.setup(ctx.config, voice,
                                notify=lambda msg: ui.dim('   ' + msg))
        except tts_mod.TtsError as e:
            raise CommandError(str(e)) from None
        ui.success(f'Синтез речи готов: голос «{res["voice"]}» '
                   f'→ {res["dir"]}')
        return
    if sub in ('remove', 'rm'):
        _tts_remove(ctx, ui, args)
        return
    if sub == 'voices':
        try:
            voices = tts_mod.available_voices()
        except tts_mod.TtsError as e:
            raise CommandError(str(e)) from None
        ui.header(f'Голоса, доступные для скачивания ({len(voices)}):')
        for voice in voices:
            ui.print('  ' + voice)
        return
    if not args:
        raise CommandError(
            'Использование: tts <текст...> [файл.ogg|файл.wav]')
    # хвостовой аргумент — файл вывода, если это .ogg/.wav (расширение
    # задаёт формат: .wav — без кодирования в Opus)
    fmt = None
    if len(args) >= 2 and args[-1].lower().endswith(('.ogg', '.wav')):
        out = args[-1][:-4]
        fmt = args[-1].rsplit('.', 1)[1].lower()
        text_args = args[:-1]
    else:
        out, text_args = 'tts_out', args
    text = ' '.join(text_args)
    try:
        res = tts_mod.synthesize(ctx.config, text, out, fmt=fmt)
    except tts_mod.TtsError as e:
        raise CommandError(str(e)) from None
    ui.success(f'Синтезировано ({res["format"]}, голос «{res["voice"]}»): '
               f'{res["path"]} ({res["bytes"] / 1024:.0f} КБ)')

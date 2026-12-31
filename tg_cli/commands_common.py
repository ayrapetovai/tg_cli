"""Общие хелперы команд (п152, C0302: дословный перенос из
commands.py): разбор аргументов, знакомые чаты/файлы, отправитель,
md→HTML. Нижний слой (api/user_api/stdlib). Ре-экспорт наружу —
commands.py (фасад).
"""

import json
import re
import unicodedata

from .api import TelegramError
from .user_api import UserApi

# Клиентские таймауты bot-опроса через кольцо демона (п185.5):
# симметрично user_events (п185.2) — socket_timeout вызывающего в
# приоритете, иначе серверное ожидание + запас; быстрый вызов без
# ожидания — поллинг-дефолт. Потолок серверного ожидания —
# BOT_EVENTS_MAX_WAIT (agentd_util).
_BOT_EVENTS_POLL_TIMEOUT = 5.0
_BOT_EVENTS_MARGIN = 3.0

class CommandError(Exception):
    """Понятная ошибка пользователя (не баг)."""


def _new_user_api(ctx, notify=None):
    """UserApi с анти-flood настройками из конфига (user throttle)."""
    session = ctx.config.path.parent / 'user.session'
    api = UserApi(session, ctx.config.user_api_id,
                  ctx.config.user_api_hash, notify=notify)
    api.throttle_min, api.throttle_max = ctx.config.throttle
    return api


def _daemon_holds_user_session(ctx):
    """Живой демон с user_login_enabled — владелец user.session
    (USER_ASISTANCE.md §9.1, инвариант одного владельца)? Демон не
    запущен (или без user-логина) / не отвечает (таймаут/протокол) /
    user_login выключен — файл считается свободным: странный сбой не
    должен блокировать легальный логин/работу."""
    if not ctx.config.user_login_enabled:
        return False
    from . import agentd
    try:
        agentd.client_call(ctx.config, 'status', timeout=5.0)
    except agentd.SessionNotRunning:
        return False
    except Exception:
        return False
    return True


def _daemon_user_status(ctx):
    """Блок user_login из статуса демона или None: демон не запущен /
    не отвечает / user_login выключен. Один зонд — потребляется
    маршрутизацией (п185.1) и гардом гонки сессии."""
    if ctx.demo:
        return None
    from . import agentd
    try:
        status = agentd.client_call(ctx.config, 'status', timeout=5.0)
    except Exception:
        return None
    return (status or {}).get('user_login') or None


def _daemon_user_connected(ctx):
    """Демон жив и user-клиент подключён (state == 'connected' — не
    просто enabled; п185.1, решение 1): REPL user-режим — тонкий
    клиент демона (DaemonUserApi — passthrough user_call, унифицированный
    код UserApi на обоих путях); иначе локальный UserApi (автономность
    п182: REPL работает без демона)."""
    ul = _daemon_user_status(ctx)
    return bool(ul) and ul.get('state') == 'connected'


def _user_session_busy_error(ctx):
    """Отказ login/logout из CLI: демон — владелец user.session, логин/
    логоаут гнался бы с ним (USER_ASISTANCE.md §9.1). Текст или None."""
    if _daemon_holds_user_session(ctx):
        return ('демон работает с user_login_enabled — он владелец '
                'user.session: останови демона (agent stop), выполни '
                'команду, затем agent start')
    return None


def _user_session_conflict_warning(ctx):
    """Предупреждение user-режима REPL (старт с --user или user on):
    живой демон с user_login_enabled — владелец user.session, два
    клиента поделят сессию и на выходе получите гонку записей
    (Telethon при disconnect пишет сущности — 'database is locked').
    Демо / демон не запущен — файла не касается, предупреждения нет.
    п185.1: демон жив и user-клиент подключён — REPL маршрутизируется
    через демона (DaemonUserApi не открывает user.session): гонка
    невозможна по построению, предупреждения нет (информационная
    строка — _user_route_info, п185.4)."""
    if ctx.demo:
        return None
    if not ctx.config.user_login_enabled:
        return None
    ul = _daemon_user_status(ctx)
    if ul is None or ul.get('state') == 'connected':
        return None
    return ('демон работает с user_login_enabled — он владелец '
            'user.session: user-режим REPL разделит сессию с '
            'демоном и на выходе получит гонку записей '
            '(database is locked). Останови демона (agent stop) '
            'или работай без --user')


def _user_route_info(ctx):
    """Информационная строка user-режима REPL (п185.4, переработка
    гарда п182): демон жив и user-клиент подключён — REPL
    маршрутизируется через демона (DaemonUserApi — тонкий клиент
    user_call), user.session не открывается локально — гонки нет по
    построению; гард-предупреждение становится неактуальным. Демон
    мёртв / user-клиент не подключён — None (локальный UserApi,
    владение сессией у CLI; конфликт — _user_session_conflict_warning).
    Текст или None."""
    if _daemon_user_connected(ctx):
        return ('user-режим: маршрутизация через демона (тонкий клиент '
                'DaemonUserApi); user.session — у демона')
    return None


def _user_guard_notice(ctx, ui):
    """Гард user-режима REPL (п185.4, переработка гарда п182):
    предупреждение конфликта (демон — владелец user.session,
    локальный клиент разделит сессию) или, при активной
    маршрутизации через демона, информационная строка. Вызывается из
    run_repl и `user on` — одна копия (R0801)."""
    conflict = _user_session_conflict_warning(ctx)
    if conflict:
        ui.warn(conflict)
        return
    route = _user_route_info(ctx)
    if route:
        ui.dim(route)


def _daemon_reachable(ctx):
    """Демон доступен (status отвечает) — зонд маршрутизации bot-
    опроса REPL (п185.5). Демон мёртв / не отвечает — False (прямой
    вызов). Таймаут короткий: зонд в лупах поллинга (watch/receiver)
    — итерация не должна висеть на мёртвом/зависшем демоне."""
    from . import agentd
    try:
        agentd.client_call(ctx.config, 'status', timeout=2.0)
    except Exception:
        return False
    return True


def _bot_events_get(ctx):
    """Поллинг bot-событий REPL (п185.5, решение 5): демон доступен —
    чтение кольца демона (op bot_events, long-pull): второй
    потребитель getUpdates с тем же токеном вырывает апдейты у
    poller-а демона (харнес теряет входящие) — опрос через кольцо его
    исключает; записи остаются прямыми (stateless HTTP, конфликтов
    владения нет). Демон недоступен — прямой ctx.api.get_updates
    (прозрачный фолбэк: лупы перепрашивают маршрут на каждой
    итерации). User/demo-режим — ctx.api.get_updates без изменений
    (user-путь событий — п185.1-4). Возврат fn(offset=None,
    timeout=0, limit=100, socket_timeout=None, mirror_offset=None) →
    кортеж (updates, epoch): epoch — эпоха кольца демона (п210, время
    старта процесса; прямой путь/demo — None; потребитель по смене
    сбрасывает курсор в ноль — _ring_epoch_changed); ошибки демона —
    TelegramError (семантика потребителей: watch/receiver ловят
    TelegramError); смерть демона между зондом и вызовом — прямой
    get_updates внутри fn (фолбэк).
    п190: mirror_offset — курсор зеркала исходящих бота (опц.
    mirror_after op bot_events); прямой путь его игнорирует (Bot API
    не доставляет боту его собственные сообщения).
    п191 (решение владельца 2026-12-30, вариант A): курсор fn —
    «последний обработанный id» (или None): адаптеры кольца
    (bot_events/user_events — фильтр строгий > after) получают его
    как есть; прямой путь Bot API конвертирует в свою конвенцию
    («следующий»: offset=X отдаёт апдейты >= X — конвенция боевого
    поллера демона). Старая конвенция потребителя (+1) корректна для
    прямого пути, но в кольце отсеивала соседнее событие."""
    def _mk_direct(convert):
        def _direct(offset=None, timeout=0, limit=100,
                    socket_timeout=None, mirror_offset=None):
            """Прямой getUpdates (сигнатура fn единая — mirror_offset
            игнорируется: в Bot API своих сообщений бота нет). п191:
            convert=True (bot-режим, демона нет) — курсор «последний
            обработанный id» конвертируется в конвенцию Bot API
            («следующий»); user-режим (DaemonUserApi — кольцо, строгий
            > after) и моки (offset игнорируется) — как есть. п210:
            возврат (updates, epoch) — epoch из
            DaemonUserApi.last_events_epoch (ответ op user_events);
            у локального/demo UserApi атрибута нет — None."""
            updates = ctx.api.get_updates(
                offset=(offset + 1) if (convert and offset) else offset,
                timeout=timeout, limit=limit,
                socket_timeout=socket_timeout)
            return updates, getattr(ctx.api, 'last_events_epoch', None)
        return _direct

    if ctx.demo or ctx.backend != 'bot':
        return _mk_direct(False)
    api = ctx.api
    config = ctx.config

    def _via_daemon(offset=None, timeout=0, limit=100,
                    socket_timeout=None, mirror_offset=None):
        """Кольцо демона: after → update_id (курсор fn — «последний
        обработанный id», фильтр строгий > after); клиентский таймаут —
        socket_timeout вызывающего, иначе серверное ожидание + запас
        (потолок ожидания — BOT_EVENTS_MAX_WAIT). п190: mirror_offset
        (не None) → mirror_after — opt-in курсор синтетики зеркала."""
        from . import agentd
        wait = float(timeout or 0)
        params = {'after': int(offset) if offset else 0,
                  'limit': int(limit or 100), 'timeout': wait}
        if mirror_offset is not None:
            params['mirror_after'] = int(mirror_offset)
        if socket_timeout:
            call_timeout = float(socket_timeout)
        elif wait:
            call_timeout = wait + _BOT_EVENTS_MARGIN
        else:
            call_timeout = _BOT_EVENTS_POLL_TIMEOUT
        try:
            resp = agentd.client_call(config, 'bot_events', params,
                                      timeout=call_timeout)
        except agentd.SessionNotRunning:
            # демон умер между зондом и вызовом — прямой getUpdates
            # (прозрачный фолбэк); п191: курсор «последний обработанный
            # id» → конвенция Bot API («следующий»); п210: кольца нет —
            # epoch None
            return (api.get_updates(
                offset=(offset + 1) if offset else None,
                timeout=timeout, limit=limit,
                socket_timeout=socket_timeout), None)
        except CommandError as e:
            raise TelegramError(str(e)) from None
        # п210: (updates, epoch) — epoch время старта процесса демона;
        # потребитель по её смене сбрасывает курсор (кольцо новое)
        return resp.get('events') or [], resp.get('epoch')

    if not _daemon_reachable(ctx):
        return _mk_direct(True)
    return _via_daemon


def _ring_epoch_changed(saved_epoch, resp_epoch):
    """Перезапуск демона по эпохе кольца (п210): курсоры потребителя
    (seq user-кольца / синтетические id зеркала) принадлежат СТАРОМУ
    кольцу — после перезапуска демона нумерация начинается заново, и
    старый курсор молча отфильтровал бы свежие события (инцидент
    владельца 2027-01-01: ответ бота не дошёл до chatting-сессии).
    Обе эпохи известны и различаются — перезапуск: потребитель
    сбрасывает курсоры в ноль и переспрашивает кольцо. Эпоха ответа
    None (прямой путь/demo) — неизвестна, перезапуском не считается."""
    return (saved_epoch is not None and resp_epoch is not None
            and saved_epoch != resp_epoch)


def _ring_epoch_update(saved_epoch, resp_epoch):
    """Учёт эпохи в лупе поллинга (п210): возврат
    (перезапуск?, эпоха для следующей итерации). Перезапуск —
    _ring_epoch_changed (обе эпохи известны и различаются): курсоры
    принадлежат старому кольцу — потребитель сбрасывает их в ноль.
    Эпоха пишется только если известна: прямой путь (None) сохраняет
    последнюю известную эпоху — перезапуск во время фолбэка
    сравнивается с ней и ловится."""
    if _ring_epoch_changed(saved_epoch, resp_epoch):
        return True, resp_epoch
    return False, resp_epoch if resp_epoch is not None else saved_epoch


# ---- вспомогательные функции -------------------------------------------------
def _int_arg(args, pos, name, default=None):
    if pos >= len(args):
        if default is not None:
            return default
        raise CommandError(f'Не указан аргумент: {name}')
    try:
        return int(args[pos])
    except ValueError:
        raise CommandError(f'{name} должен быть целым числом, '
                           f'получено: {args[pos]!r}') from None


def _chat_id_arg(args):
    """chat_id из args[0] (п152 дедуп: парсинг в _agent_download /
    _agent_msg_op; текст ошибки и from None — дословно как в блоках)."""
    try:
        return int(args[0])
    except ValueError:
        raise CommandError(f'chat_id должен быть целым числом: '
                           f'{args[0]!r}') from None


def _looks_like_chat(token):
    stripped = token.lstrip('-')
    return stripped.isdigit() or token.startswith('@')


def _chat_and_rest(ctx, args):
    """Отделить chat_id от остального; fallback — ID владельца
    (п109: default_chat/setchat удалены, по умолчанию — личка
    владельца)."""
    if args and _looks_like_chat(args[0]):
        return args[0], args[1:]
    owner = ctx.config.owner_id
    if owner is not None:
        return owner, args
    raise CommandError(
        'Не понятен chat_id: укажи его первым аргументом или задай '
        'owner_id в конфиге (по умолчанию — личка владельца)')


def _pop_flag(args, names):
    found = False
    rest = []
    for arg in args:
        if arg in names:
            found = True
        else:
            rest.append(arg)
    return rest, found


def _upd_msg(update):
    """Сообщение из апдейта (message/edited_message/channel_post) или {}.

    Единая точка разбора типа апдейта: все, кому нужно само сообщение
    (реестр чатов/файлов, агентный inbox), берут его отсюда.
    """
    return (update.get('message') or update.get('edited_message')
            or update.get('channel_post') or {})


def _sender_name(user):
    """Имя отправителя: «Имя Фамилия», иначе @username (иначе None)."""
    user = user or {}
    return (' '.join(x for x in (user.get('first_name'), user.get('last_name'))
                     if x)
            or user.get('username'))


def _chat_name(chat):
    """Название чата: title / «Имя Фамилия» / username — первое
    непустое (п207: у личных чатов раньше брался только first_name —
    «Принц» вместо «Принц Кель»)."""
    return chat.get('title') or _sender_name(chat)


def _remember_chats(ctx, updates):
    for update in updates:
        msg = _upd_msg(update)
        chat = msg.get('chat') or {}
        if 'id' in chat:
            ctx.config.remember_chat(chat['id'],
                                     _chat_name(chat) or str(chat['id']),
                                     chat.get('username'))


# Подсказки для автодополнения file_id по типу медиа
_FILE_LABELS = {'video': 'видео', 'video_note': 'видеокружок',
                'voice': 'голосовое', 'audio': 'аудио',
                'animation': 'гифка', 'sticker': 'стикер'}


def _remember_files(ctx, updates):
    """Запомнить file_id из сообщений (для дополнения команды file).

    Подсказка: имя файла (документы) или тип медиа; при наличии — обрезанный
    caption, чтобы различать похожие файлы. file_unique_id (п108) —
    перманентный идентификатор: если Telegram перевыпустит file_id
    того же файла, запись реестра получит новый file_id. Реестр
    (SQLite) пишет себя сам — config.save() не нужен.
    """
    store = ctx.config.runtime
    for update in updates:
        msg = _upd_msg(update)
        caption = (msg.get('caption') or '').strip()[:40]
        doc = msg.get('document')
        if isinstance(doc, dict) and doc.get('file_id'):
            hint = doc.get('file_name') or 'документ'
            if caption:
                hint += f' — {caption}'
            store.remember_file(doc['file_id'],
                                doc.get('file_unique_id'), hint)
        photo = msg.get('photo')
        if isinstance(photo, list) and photo:
            biggest = photo[-1] if isinstance(photo[-1], dict) else None
            if biggest and biggest.get('file_id'):
                hint = 'фото' + (f' — {caption}' if caption else '')
                store.remember_file(biggest['file_id'],
                                    biggest.get('file_unique_id'), hint)
        for key, label in _FILE_LABELS.items():
            media = msg.get(key)
            if isinstance(media, dict) and media.get('file_id'):
                hint = label + (f' — {caption}' if caption else '')
                store.remember_file(media['file_id'],
                                    media.get('file_unique_id'), hint)


# ---- режим agent: постоянная сессия в чате для LLM и скриптов ---------------------
# Архитектура (решение владельца, 2026-12-17): сессия — detached-демон
# (модуль agentd): опрос Telegram, ВЕСЁ состояние (inbox, cursor, метка
# ответа, очередь отложенной отправки, hacks/баны, незнакомцы) — В ПАМЯТИ.
# Команды agent poll/wait/send/... — тонкие СОКЕТ-клиенты демона
# (TCP 127.0.0.1, loopback): адрес — в конфиге (agent_port), auth —
# в keyring (agent_auth, п106); точки встречи (serve.json) нет,
# данные сообщений через файлы не ходят. Живость — по факту
# подключения: отказ = сессия не запущена, таймаут = демон не
# отвечает. Offset у сессии свой —
# updates/watch/chatting не затрагиваются. Каждый ответ команд — один
# JSON-конверт {"ok": true, ...} / {"ok": false, "error": ...} (при
# ошибке код возврата 1). Свои эхо user-режима в inbox не попадают.
# REPL для человека — как был.


def _agent_out(obj):
    """Один JSON-документ в stdout (компактно, кириллица читаемой)."""
    print(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


def _pop_opt(args, name, default=None):
    """Забрать из args опцию с значением: --name val или --name=val."""
    val, rest = default, []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == name and i + 1 < len(args):
            val, i = args[i + 1], i + 2
            continue
        if arg.startswith(name + '='):
            val, i = arg.split('=', 1)[1], i + 1
            continue
        if arg == name:
            raise CommandError(f'Для {name} нужно значение')
        rest.append(arg)
        i += 1
    return rest, val


# --md (agent send): markdown → HTML-сущности Telegram.
# LLM по природе выдаёт markdown, а чат показывает его как есть
# (звёздочки и скобки). Конвертация консервативная: сначала экранируем
# весь текст, потом заменяем разметку — вставленные теги не экранируются
# повторно. Небалансные маркеры остаются как есть; ссылка конвертируется
# только со схемой http/https/tg (остальные остаются литералами).
_MD_URL = r'(?:https?://|tg://)[^\s)]+'
_MD_LANG = re.compile(r'^[A-Za-z0-9_+-]{1,20}$')
# Ячейка-разделитель markdown-таблицы (---, :--:, --:; п94)
_MD_TABLE_SEP = re.compile(r'^:?-+:?$')
# Заголовок markdown: #…###### + пробел + текст (п148)
_MD_HEADING = re.compile(r'^(#{1,6})\s+(.+)$')
# Маркер уровня заголовка (п148): Unicode small caps H + надстрочная
# цифра уровня — выглядит «мелким»; размер шрифта Telegram не меняет.
_MD_HEADING_MARK = {1: 'ʜ¹', 2: 'ʜ²', 3: 'ʜ³',
                    4: 'ʜ⁴', 5: 'ʜ⁵', 6: 'ʜ⁶'}


def _heading_line(line):
    """Строка-заголовок (#…###### + пробел) → маркер уровня ʜ¹-ʜ⁶ в
    начале строки + <b>текст</b> (п148; положение маркера — решение
    владельца 2026-12-27, сначала был в конце). В Telegram нативных
    заголовков нет, ближайший аналог — жирный. Если модель сама
    завернула текст в **жирный**, одинарная оболочка <b>…</b> снимается
    (без вложенных <b>). Не-заголовки — строка как есть."""
    match = _MD_HEADING.match(line)
    if not match:
        return line
    txt = match.group(2).strip()
    if (txt.startswith('<b>') and txt.endswith('</b>')
            and '</b>' not in txt[3:-4]):
        txt = txt[3:-4]
    return f'{_MD_HEADING_MARK[len(match.group(1))]} <b>{txt}</b>'


def _md_cell_width(html, blocks):
    """Ширина отображения ячейки: плейсхолдеры резолвятся, широкие
    восточноазиатские/эмодзи — ширина 2. Перенос дословный из
    md_to_html (_cell_width)."""
    plain = re.sub(r'<[^>]+>', '',
                   re.sub(r'\x00(\d+)\x00',
                          lambda match: blocks[int(match.group(1))], html))
    return sum(2 if unicodedata.east_asian_width(ch) in 'WF'
               else 1 for ch in plain)


def _md_table_cells(line):
    """Ячейки строки таблицы: сплит по |, экранированные — не
    разделитель. Перенос дословный из md_to_html (_table_cells)."""
    text = line.strip()[1:-1].replace('\\|', '\x01')
    return [cell.replace('\x01', '|').strip() for cell in text.split('|')]


def _md_is_table_line(line):
    """Похожа ли строка на строку таблицы (начинается и заканчивается
    на |). Перенос дословный из md_to_html (_is_table_line)."""
    text = line.strip()
    return len(text) >= 2 and text.startswith('|') and text.endswith('|')


def _md_table_html(block, blocks):
    """Выровненный <pre>-блок из строк таблицы: колонки по ширине
    отображения, шапка — жирным. Перенос дословный из md_to_html
    (сборка таблицы, п94)."""
    rows = [_md_table_cells(block[0])]
    rows.extend(_md_table_cells(x) for x in block[2:])
    n_cols = max(len(row) for row in rows)
    widths = [max(_md_cell_width(row[col], blocks) for row in rows if col < len(row))
              for col in range(n_cols)]
    tbl = []
    for k, row in enumerate(rows):
        cells = []
        for col in range(n_cols):
            cell = row[col] if col < len(row) else ''
            cells.append(cell
                         + ' ' * max(widths[col] - _md_cell_width(cell, blocks),
                                     0))
        line = '| ' + ' | '.join(cells) + ' |'
        tbl.append(('<b>' + line + '</b>') if k == 0 else line)
    return '<pre>' + '\n'.join(tbl) + '</pre>'


def _md_tables(text, blocks, stash):
    """Обход строк текста: таблицы → выровненные <pre>-блоки
    (_md_table_html), остальные строки → _heading_line. Перенос
    дословный из md_to_html (п94: детект таблиц — подряд идущие
    строки, начинающиеся и заканчивающиеся на |; вторая строка —
    разделитель ячеек из тире). Возврат склеенного текста."""
    lines = text.split('\n')
    out = []
    i = 0
    while i < len(lines):
        if not _md_is_table_line(lines[i]):
            out.append(_heading_line(lines[i]))
            i += 1
            continue
        block = []
        j = i
        while j < len(lines) and _md_is_table_line(lines[j]):
            block.append(lines[j])
            j += 1
        sep = _md_table_cells(block[1]) if len(block) >= 2 else []
        if len(block) < 2 or not sep or not all(
                _MD_TABLE_SEP.match(cell) for cell in sep):
            out.extend(block)   # не таблица — строки как есть
            i = j
            continue
        html = _md_table_html(block, blocks)
        # Плейсхолдеры внутри блока резолвим сразу: финальный
        # возврат уже вставленное содержимое не пересканирует
        html = re.sub(r'\x00(\d+)\x00',
                      lambda match: blocks[int(match.group(1))], html)
        out.append(stash(html))
        i = j
    return '\n'.join(out)


def md_to_html(text):
    """markdown (разметка LLM) → HTML-сущности для Telegram.

    Поддерживается: **жирный**, __жирный__, *курсив*, _курсив_,
    ~~зачёркнутый~~, `код`, ```блоки```, [текст](url). Жирный/курсив —
    однострочные; вложенность не поддерживается (частный случай LLM-
    вывода). Язык в ```блоке``` становится class="language-XX" (п67):
    Telegram подсвечивает поддерживаемые языки, неподдерживаемые
    молча игнорирует (обычный моноширинный блок).
    Блоки кода и инлайн-код прячутся в плейсхолдеры до остальной
    конвертации — разметка внутри кода остаётся литералом.
    Markdown-таблицы (шапка + разделитель |---| + строки) рисуются
    моноширинным <pre>-блоком с выравниванием колонок (заголовок —
    жирным): в Telegram нативных таблиц нет, а пейпы без выравнивания
    «разъезжаются» в пропорциональном шрифте (п94).
    Заголовки #…###### → маркер уровня ʜ¹-ʜ⁶ в начале строки + <b>текст</b>
    (п148): нативных заголовков в Telegram нет, ближайший аналог —
    жирный; размер шрифта не меняется, маркер уровня — Unicode small caps.
    """
    text = (text.replace('&', '&amp;')
                .replace('<', '&lt;')
                .replace('>', '&gt;'))
    blocks = []

    def _stash(html):
        blocks.append(html)
        return f'\x00{len(blocks) - 1}\x00'

    def _pre(match):
        body = match.group(1).strip('\n')
        lines = body.split('\n')
        # Первая строка-«язык» (если строк >= 2 и она похожа на
        # идентификатор) — класс для подсветки Telegram (п67):
        # <pre><code class="language-XX">. Неподдерживаемые языки
        # Telegram молча игнорирует (блок останется моноширинным);
        # строки-языка нет — обычный <pre>. _MD_LANG гарантирует
        # безопасные для атрибута символы.
        lang = None
        if len(lines) >= 2 and _MD_LANG.match(lines[0].strip()):
            lang = lines[0].strip()
            body = '\n'.join(lines[1:])
        if lang:
            return _stash('<pre><code class="language-' + lang
                          + '">' + body + '</code></pre>')
        return _stash('<pre>' + body + '</pre>')

    text = re.sub(r'```(.*?)```', _pre, text, flags=re.DOTALL)
    text = re.sub(r'`([^`\n]+)`',
                  lambda match: _stash('<code>' + match.group(1) + '</code>'), text)
    text = re.sub(r'\[([^\]\n]+)\]\((' + _MD_URL + r')\)',
                  r'<a href="\2">\1</a>', text)
    text = re.sub(r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'__(?=\S)(.+?)(?<=\S)__', r'<b>\1</b>', text)
    text = re.sub(r'(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)',
                  r'<i>\1</i>', text)
    # Курсив через _: границы — не между буквами/цифрами (snake_case не трогаем)
    text = re.sub(r'(?<!\w)_(?!\s)([^_\n]+?)(?<!\s)_(?!\w)',
                  r'<i>\1</i>', text)
    text = re.sub(r'~~(?=\S)(.+?)(?<=\S)~~', r'<s>\1</s>', text)

    # markdown-таблицы и заголовки строк — _md_tables
    # (перенос дословный)
    text = _md_tables(text, blocks, _stash)

    # Возврат кода на место (плейсхолдеры \x00N\x00 → собранный HTML)
    return re.sub(r'\x00(\d+)\x00', lambda match: blocks[int(match.group(1))], text)

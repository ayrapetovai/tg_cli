"""Живой чат-режим: интерактивная переписка с собеседником (chatting).

Вынесено из commands.py дословно (п82.3): командная механика чата —
cmd_chatting (поток-приёмник входящих, слив вывода, отправка набранных
строк), /-команды чата (_inchat_*: собеседнику не уходят), буфер
сессии (_MemHistory), разбор имён команд (_inchat_resolve).
Регистрация команды 'chatting' — декоратором @command при импорте
модуля; commands.py импортирует его голым импортом в конце файла
(атрибуты не читает), поэтому реестр команд наполняется всегда и
порядок импорта commands / commands_chatting не важен. Общие
хелперы (_members_report, _int_arg, tokenize, ...) импортируются из
commands.py; _fmt_member и _members_report остались там же — их
использует cmd_members.
"""

import os
import queue
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path

from .agentd_util import BOT_MIRROR_ID_BASE
from .api import TelegramError
from .chatting_collect import (_INCHAT_ARG_SPECS,
                               _chatting_collect_args)
from .chatting_info import _buf_info, _inchat_info
from .commands import (CommandError, _bot_events_get, _chat_name, _int_arg,
                       _members_report, _remember_files,
                       _ring_epoch_update, _sender_name,
                       command, default_download_dir, tokenize)
from .ui import Colors
from .user_api_daemon import DaemonLostError


def _can_use_editor():
    """Живая консоль Windows: редактор строки с перерисовкой (chatting)."""
    return os.name == 'nt' and sys.stdin.isatty() and sys.stdout.isatty()


# ---- команды внутри chatting (строки с '/') ---------------------------------------
# обрабатываются клиентом и НЕ уходят собеседнику; имя можно набирать не
# полностью — уникальный префикс, как в основном режиме (resolve_command)
INCHAT_COMMANDS = ('download', 'history', 'quit', 'exit', 'help',
                   'chat', 'members', 'photo', 'edit', 'delete', 'react',
                   'info')

# короткая подсказка в баннере chatting: перечисление команд — задача /help
INCHAT_BANNER = 'В чате есть команды — справка: /help, выход: /exit.'

def _inchat_resolve(word):
    """Разбор команды чата: точное имя или уникальный префикс.

    Возвращает (name | None, ambiguous). Пустое слово (голый '/') даёт
    все команды кандидатами — покажем список.
    """
    w = word.lower()
    if w in INCHAT_COMMANDS:
        return w, []
    matches = [name for name in INCHAT_COMMANDS if name.startswith(w)]
    if len(matches) == 1:
        return matches[0], []
    return None, sorted(matches)


class _MemHistory:
    """deque сессии chatting с лимитами: сообщения + мегабайты (конфиг).

    Запись — словарь _buf_entry; в объём считается строка отрисовки
    (основную память она и занимает). Лимиты — history_max_messages /
    history_max_mb (конфиг; ≤0 — лимит выключен). Переполнение —
    удаляется самое старое; в буфере остаются последние записи.
    """

    def __init__(self, max_messages=0, max_mb=0.0):
        self.dq = deque()
        self.max_messages = max(0, int(max_messages or 0))
        self.max_bytes = int(float(max_mb or 0) * 1024 * 1024)
        self.bytes = 0

    @staticmethod
    def _size(entry):
        return len(str((entry or {}).get('line') or '').encode('utf-8'))

    def append(self, entry):
        """append: запись в deque сессии с обрезкой по лимитам (шт/МБ)."""
        self.dq.append(entry)
        self.bytes += self._size(entry)
        while len(self.dq) > 1 and (
                (self.max_messages and len(self.dq) > self.max_messages)
                or (self.max_bytes and self.bytes > self.max_bytes)):
            self.bytes -= self._size(self.dq.popleft())

    def __len__(self):
        return len(self.dq)

    def __iter__(self):
        return iter(self.dq)

    def __getitem__(self, idx):
        return self.dq[idx]


def _buf_entry(ui, update, msg):
    """Запись буфера сессии chatting: строка + данные медиа + автор.

    kind — тип медиа сообщения ('doc' / 'photo') или None; file —
    (file_id, имя), если file_id известен (Bot API). В user-режиме
    (MTProto) file_id нет: скачивание идёт по id сообщения, там
    важны kind и mid. who — отображаемое имя автора (для /members).
    Буфер отдаёт /history и служит источником для /download и /photo.
    п187.2: text — текст/подпись сообщения дословно (источник
    подстановки для /edit, решение 5); out — своё ли сообщение
    (источник TAB id для /edit и /delete, решение 3).
    п189: date — время сообщения; info — детали для /info
    (_buf_info: ответ/пересылка/реакции/правка/...).
    """
    line = ui.render_chat_message(update)
    fid = name = None
    kind = None
    doc = msg.get('document')
    if isinstance(doc, dict):
        kind = 'doc'
        if doc.get('file_id'):
            fid, name = doc['file_id'], doc.get('file_name')
    else:
        photo = msg.get('photo')
        if isinstance(photo, list) and photo:
            biggest = photo[-1] if isinstance(photo[-1], dict) else None
            if biggest is not None:
                kind = 'photo'
                fid = biggest.get('file_id')
    who = None
    sender = msg.get('from')
    if isinstance(sender, dict):
        who = _sender_name(sender)
    return {'line': line, 'mid': msg.get('message_id'), 'kind': kind,
            'who': who, 'file': (fid, name) if fid else None,
            'text': msg.get('text') or msg.get('caption'),
            'out': bool(msg.get('out')), 'date': msg.get('date'),
            'info': _buf_info(msg)}


class FetchSource:
    """Источник скачивания медиа (п155 R0917): entry — запись
    буфера/реестра ('file' — (file_id, имя) или None, 'mid' — id
    сообщения), src — метка источника для сообщения об успехе.
    Группировка хвоста _inchat_fetch."""

    def __init__(self, entry, src):
        self.entry = entry
        self.src = src


def _inchat_fetch(ctx, chat, args, ui, source):
    """Скачать медиа из записи буфера/реестра в папку (args[0] или Downloads).

    Источник — FetchSource (п155 R0917): запись 'file' — (file_id, имя)
    или None, 'mid' — id сообщения. Файл, уже лежащий в папке
    назначения, повторно не скачивается. user-режим —
    download_message(chat, mid); bot — getFile + download_file по file_id.
    """
    dest = args[0] if args else str(default_download_dir())
    api = ctx.api
    fid, name = source.entry['file']
    mid = source.entry.get('mid')
    if hasattr(api, 'download_message'):        # user-режим (MTProto)
        if mid is None:
            raise CommandError(
                'В user-режиме файл скачивается из сообщения чата; в истории '
                'сессии подходящего файла нет')
        if name and (Path(dest) / name).exists():
            ui.warn(f'Файл {name} уже в папке {dest} — не качаю')
            return
        path, info = api.download_message(chat, mid, dest)
    else:                                       # bot: getFile + download_file
        info0 = api.get_file(fid)
        real_name = Path(str(info0.get('file_path') or name or fid)).name
        if (Path(dest) / real_name).exists():
            ui.warn(f'Файл {real_name} уже в папке {dest} — не качаю')
            return
        path, info = api.download_file(fid, dest)
    ui.success(f'Скачано ({source.src}): {path} '
               f'({info.get("file_size", "?")} байт)')


def _inchat_download(ctx, chat, args, ui, buf):
    """/download [папка]: последний файл истории (документ или фото).

    Источник: последнее сообщение с медиа в буфере сессии; если их не
    было — последний знакомый файл из реестра (files).
    """
    entry = next((e for e in reversed(buf) if e.get('kind')), None)
    if entry is None:
        files = ctx.config.runtime.get_files()
        if not files:
            raise CommandError(
                'Нет файлов в истории этого чата и в реестре файлов '
                '(они копятся из updates/watch/chatting — список: files)')
        fid, hint = next(reversed(files.items()))
        _inchat_fetch(ctx, chat, args, ui,
                      FetchSource({'mid': None, 'file': (fid, None),
                                   'kind': None},
                                  f'реестр файлов ({hint})'))
        return
    _inchat_fetch(ctx, chat, args, ui,
                  FetchSource(entry, 'история сессии'))


def _inchat_photo(ctx, chat, args, ui, buf):
    """/photo [папка]: последнее фото из истории сессии."""
    entry = next((e for e in reversed(buf)
                  if e.get('kind') == 'photo'), None)
    if entry is None:
        raise CommandError(
            'Нет фото в истории этой сессии. Знакомые файлы (в т.ч. фото) '
            '— команда files; конкретный — file <file_id> [папка]')
    _inchat_fetch(ctx, chat, args, ui,
                  FetchSource(entry, 'история сессии, фото'))


def _inchat_history(buf, args, ui):
    """/history [N]: последние N сообщений сессии (по умолчанию 5)."""
    count = _int_arg(args, 0, 'N', default=5)
    if count <= 0:
        raise CommandError('N должно быть целым положительным числом')
    if not buf:
        ui.warn('История пуста: в этой сессии chatting сообщений ещё не было')
        return
    entries = list(buf)[-count:]
    ui.print(f'Последние {len(entries)} сообщ. (сессия chatting):')
    for e in entries:
        if e.get('line'):
            ui.print('  ' + e['line'])
    if len(buf) < count:
        ui.dim(f'В буфере всего {len(buf)}: история ограничена текущей '
               'сессией chatting — сообщения до её начала API не отдаёт')


def _inchat_chat(ctx, chat, ui):
    """/chat: инфо о текущем чате (getChat — оба режима)."""
    info = ctx.api.get_chat(chat)
    cid = info.get('id', chat)
    types = {'private': 'личный чат', 'group': 'группа',
             'supergroup': 'супергруппа', 'channel': 'канал'}
    chat_type = info.get('type')
    title = (info.get('title') or info.get('first_name') or '').strip()
    ui.print(f'Чат: {title or "(без названия)"}')
    ui.print(f'  ID:   {cid}')
    ui.print(f'  Тип: {types.get(chat_type, chat_type or "неизвестен")}')
    if info.get('username'):
        ui.print(f'  Username: @{info["username"]}')


def _inchat_members(ctx, chat, args, ui, buf):
    """/members [N]: участники — число + список до N человек (N=20)."""
    limit = _int_arg(args, 0, 'N', default=20)
    if limit <= 0:
        raise CommandError('N должно быть целым положительным числом')
    _members_report(ctx.api, chat, limit, ui, buf)


def _inchat_edit(ctx, chat, args, ui):
    """/edit <message_id> <новый текст...>: изменить своё сообщение.

    message_id берётся из ленты chatting или /history. Править можно только
    свои сообщения (право Telegram); чужое — ошибка API.
    """
    if not args:
        raise CommandError('Использование: /edit <message_id> <текст...>')
    mid = _int_arg(args, 0, 'message_id')
    text = ' '.join(args[1:]).strip()
    if not text:
        raise CommandError('/edit: пустой новый текст сообщения')
    ctx.api.edit_message_text(chat, mid, text)
    ui.success(f'Отредактировано: сообщение #{mid}')


def _inchat_delete(ctx, chat, args, ui):
    """/delete <message_id>: удалить своё сообщение."""
    if not args:
        raise CommandError('Использование: /delete <message_id>')
    mid = _int_arg(args, 0, 'message_id')
    ctx.api.delete_message(chat, mid)
    ui.success(f'Сообщение #{mid} удалено')


def _inchat_react(ctx, chat, args, ui):
    """/react <message_id> <эмодзи>: поставить реакцию на сообщение.

    В личном чате бот реакцию поставить не может (ограничение Bot API);
    в группах/каналах — зависит от доступных реакций и прав.
    """
    if not args:
        raise CommandError('Использование: /react <message_id> <эмодзи>')
    mid = _int_arg(args, 0, 'message_id')
    if len(args) < 2:
        raise CommandError('/react: не указан эмодзи реакции')
    emoji = args[1]
    ctx.api.set_message_reaction(chat, mid, emoji)
    ui.success(f'Реакция {emoji} на сообщение #{mid} поставлена')


INCHAT_HELP_LINES = (
    'Команды чата (строка с / не уходит собеседнику):',
    '  /download [папка] — скачать последний файл из истории чата:',
    '     берётся последнее сообщение с документом или фото в этой',
    '     сессии; если таких не было — последний знакомый файл из',
    '     реестра (список — команда files в основном режиме). Если файл',
    '     уже лежит в папке назначения, не качает заново. Без папки —',
    '     системный Downloads. Примеры: /download D:\\Загрузки,',
    '     /d "C:\\my docs"',
    '  /photo [папка] — скачать последнее фото из истории сессии',
    '     (без папки — системный Downloads). Пример: /photo D:\\Pictures',
    '  /history [N] — напечатать последние N сообщений этой сессии',
    '     (по умолчанию 5). Пример: /history 20',
    '  /chat — инфо о текущем чате: ID, тип, название, username',
    '  /members [N] — участники: число + список до N человек (N по',
    '     умолчанию 20). User-режим берёт список из Telegram; Bot API',
    '     его не отдаёт — покажет знакомых из этой сессии',
    '  /edit <message_id> <новый текст...> — отредактировать своё',
    '     сообщение (id — в ленте или /history). Пример: /edit 123 текст',
    '  /delete <message_id> — удалить своё сообщение.',
    '     Пример: /delete 123',
    '  /react <message_id> <эмодзи> — поставить реакцию на сообщение.',
    '     Пример: /react 123 👍 (в личном чате бот реакцию не ставит)',
    '  /info <message_id> — карточка сообщения из буфера сессии:',
    '     ответ (с текстом цитируемого), пересылка, реакции (снимок',
    '     при приёме), правка, просмотры, вложение, текст. Пример:',
    '     /info 123. Работает только по сообщениям текущей сессии —',
    '     запросов к Telegram не делает',
    '  /help — эта справка',
    '  /quit, /exit — выйти из chatting (пустая строка и Ctrl+C — тоже)',
    '',
    'Имя команды можно не набирать полностью — работает уникальный',
    'префикс, как в основном режиме: /p, /c, /m, /q, /he (help), /hi',
    '(history), /r (react), /del (delete), /ed (edit). /d (download/',
    'delete) и /e (edit/exit) — неоднозначны, клиент покажет кандидатов;',
    'голый "/" — весь список команд.',
    '',
    'Если обязательный аргумент не набран — включается режим набора',
    'аргументов: приглашения с накоплением «(/edit message_id=) →»;',
    'Tab для message_id — последние 10 записей буфера сессии (/edit и',
    '/delete — только свои сообщения, /react и /info — все); для /edit',
    'текст редактируемого сообщения подставляется в ввод — можно сразу',
    'править. Пустая строка — повтор приглашения; Ctrl+C — отмена',
    'команды (сессия продолжается). Опциональные аргументы режима',
    'набора не требуют: /download, /photo, /history, /members —',
    'значения по умолчанию.',
)


def _inchat_help(ui):
    """/help: справка по командам чата."""
    for ln in INCHAT_HELP_LINES:
        ui.print(ln)


def _chatting_session(ctx, args, ui):
    """Сессия chatting: чат (аргумент или фолбэк owner_id, п109) +
    название (баннер) + свой id (фильтр эха своих сообщений).
    Перенос дословный из cmd_chatting. Возврат (chat, title, my_id).
    п193 (решение владельца 2026-12-30, вариант B): get_chat/get_me —
    best effort; НЕОЖИДАННАЯ ошибка (сырой AttributeError от
    несоединённого клиента — зонд демона моргнул и REPL упал на
    локальный UserApi) не роняет сессию: деградация (title=''/
    my_id=None) + предупреждение. Ожидаемый TelegramError — тихо,
    как и прежде."""
    if args:
        chat = args[0]
    elif ctx.config.owner_id is not None:
        # п109: fallback — личка владельца (default_chat удалён)
        chat = str(ctx.config.owner_id)
    else:
        raise CommandError(
            'Нужен чат: укажи chatting <chat_id> или задай owner_id '
            'в конфиге (по умолчанию — личка владельца)')
    api = ctx.api
    title = ''
    my_id = None
    degraded = False
    try:
        info = api.get_chat(chat)
        title = _chat_name(info) or ''
    except TelegramError:
        pass
    except Exception:  # pylint: disable=broad-except
        degraded = True   # п193: best effort — не роняем REPL
    try:
        my_id = (api.get_me() or {}).get('id')
    except TelegramError:
        pass
    except Exception:  # pylint: disable=broad-except
        degraded = True   # п193: best effort — не роняем REPL
    if degraded:
        ui.warn('chatting: не удалось получить название чата / свой id '
                '— проверь соединение (демон)')
    return chat, title, my_id


def _chatting_unknown_cmd(word, amb, ui):
    """Сообщение о неизвестной/неоднозначной команде чата — перенос
    дословный из cmd_chatting."""
    shown = f'/{word}' if word else '/'
    if amb:
        ui.error(f'Неоднозначная команда "{shown}": '
                 'кандидаты: '
                 + ', '.join('/' + name for name in amb))
    else:
        ui.error(f'Неизвестная команда "{shown}" — '
                 'список команд: /help')


def _chatting_dispatch(ses, flow, name, args):
    """Диспетч команды чата по хендлерам (п187.1: вынесен из
    _chatting_command — режим набора аргументов добавил диспетчу
    веток сверх max-branches)."""
    ctx, chat, ui = ses.ctx, ses.chat, ses.ui
    try:
        if name == 'download':
            _inchat_download(ctx, chat, args, ui, flow.buf)
        elif name == 'photo':
            _inchat_photo(ctx, chat, args, ui, flow.buf)
        elif name == 'chat':
            _inchat_chat(ctx, chat, ui)
        elif name == 'members':
            _inchat_members(ctx, chat, args, ui, flow.buf)
        elif name == 'edit':
            _inchat_edit(ctx, chat, args, ui)
        elif name == 'delete':
            _inchat_delete(ctx, chat, args, ui)
        elif name == 'react':
            _inchat_react(ctx, chat, args, ui)
        elif name == 'info':
            _inchat_info(flow, args, ui)
        elif name == 'help':
            _inchat_help(ui)
        else:
            _inchat_history(flow.buf, args, ui)
    except (CommandError, TelegramError) as e:
        ui.error(e)


def _chatting_command(ses, flow, text):
    """Команда чата (строка с '/'): резолв + диспетч download/photo/
    chat/members/edit/delete/react/info/help, по умолчанию — history.
    Возврат False — выход из REPL (quit/exit), True — продолжить.
    п187.1: рефакторинг — вместо ctx/chat/ui/buf сессия (ses: ctx/ui/
    chat) и поток (flow: buf/editor/pending): режим набора недостающих
    обязательных аргументов (_INCHAT_ARG_SPECS + _chatting_collect_args)
    нужны редактор и очередь pending; диспетч — _chatting_dispatch."""
    ui = ses.ui
    toks = tokenize(text[1:])
    word = toks[0].lower() if toks else ''
    name, amb = _inchat_resolve(word)
    if name in ('quit', 'exit'):
        return False
    if name is None:
        _chatting_unknown_cmd(word, amb, ui)
        return True
    args = toks[1:]
    spec = _INCHAT_ARG_SPECS.get(name)
    if spec is not None and len(args) < len(spec):
        # режим набора аргументов (п187.1): добор недостающих
        # обязательных аргументов интерактивно
        args = _chatting_collect_args(flow, ui, name, args)
        if args is None:
            ui.dim(f'/{name}: команда отменена')
            return True
    _chatting_dispatch(ses, flow, name, args)
    return True


def _chatting_read_line(editor, hist, pending):
    """Строка ввода REPL: редактор (перерисовка) или input(). Перенос
    дословный из cmd_chatting. None — выход из REPL (EOF/Ctrl+C —
    оба пишут '\\n' и останавливают ввод)."""
    try:
        if editor is not None:
            # строка перерисовывается: сообщение собеседника →
            # строка стирается, сообщение печатается, промпт и
            # набранный текст возвращаются; erase_on_enter —
            # отправленная строка стирается, и строка «Вы: ...»
            # встаёт на её место (чат-лента вместо эха ввода)
            return editor.read_line('→ ', history=hist,
                                    pending=pending,
                                    erase_on_enter=True)
        return input('→ ')
    except (EOFError, KeyboardInterrupt):
        sys.stdout.write('\n')
        return None


def _chatting_banner(api, ui, chat, title):
    """Баннер chatting: название чата + примечание об отметках
    прочтения. Перенос дословный из cmd_chatting; п185.4: третья
    ветка — маршрутизация через демона (отметки ring-событий демона,
    латентность — мс; DaemonUserApi не имеет read_notify-колбэка)."""
    ui.info(f'chatting: чат {chat}' + (f' «{title}»' if title else '')
            + '. Набранная строка уходит сразу; '
              'Ctrl+C или пустая строка — выход.')
    if getattr(api, 'via_daemon', False):
        ui.dim('   Отправленные сообщения помечаются временем отправки '
               'и отметкой «прочитано» — через демона (кольцо user-'
               'событий, латентность — мс).')
    elif hasattr(api, 'read_notify'):
        ui.dim('   Отправленные сообщения помечаются временем отправки '
               'и отметкой «прочитано» (MTProto).')
    else:
        ui.dim('   Примечание: Bot API не передаёт факт прочтения — '
               'отметок «прочитано» не будет (в user-режиме есть).')
    ui.dim('   ' + INCHAT_BANNER)


def _chatting_input_setup(pending, ui, stop):
    """Редактор (msvcrt) + поток-дрейнер: без редактора входящие
    строки печатаются сразу. Перенос дословный из cmd_chatting.
    Возврат (editor, drainer)."""
    editor = None
    if _can_use_editor():
        from .editor import MsvcrtEditor
        editor = MsvcrtEditor()
    # Без редактора (stdin/stdout не терминал, например запуск из скрипта)
    # основной поток висит на input() — входящим строкам нельзя копить в
    # очереди до следующего Enter: отдельный поток печатает их сразу,
    # по мере поступления. В редакторе так нельзя (перерисовка строки
    # ввода) — там строки забирает pending ввода.
    drainer = None
    if editor is None:
        def pipe_drainer():
            while not stop.is_set():
                try:
                    line = pending.get(timeout=0.2)
                except queue.Empty:
                    continue
                ui.print(line)

        drainer = threading.Thread(target=pipe_drainer, name='tg-drain',
                                   daemon=True)
        drainer.start()
    return editor, drainer


class _ChattingSession:
    """Состояние сессии chatting: контекст, API, UI, чат, свой id —
    общее для потока приёма и функций отправки."""

    def __init__(self, ctx, api, ui, chat, my_id):
        self.ctx = ctx
        self.api = api
        self.ui = ui
        self.chat = chat
        self.my_id = my_id


class _ChattingFlow:
    """Состояние потока приёма: событие остановки, счётчик принятых,
    очередь отрендеренных строк для redraw ввода, буфер истории
    сессии. editor ставится после _chatting_input_setup."""

    def __init__(self, max_messages, max_mb):
        self.stop = threading.Event()
        self.received = [0]
        self.pending = queue.Queue()   # отрендеренные строки для redraw ввода
        # История сессии: /history и /download (лимиты — конфиг
        # history_max_messages / history_max_mb; ≤0 — без лимита)
        self.buf = _MemHistory(max_messages, max_mb)
        self.editor = None


class _ChattingOut:
    """Состояние отправки: реестр отправленных сообщений, показанные
    отметки «прочитано», блокировка реестра, счётчик отправленного;
    sending — маркеры летящих отправок (гонка эха, п188)."""

    def __init__(self):
        self.sent_msgs = {}   # message_id -> время отправки (сек)
        self.read_shown = set()   # уже показанные отметки «прочитано»
        self.sent_lock = threading.Lock()   # sent_msgs/sending правит main, читает приёмник
        self.sent = 0
        self.sending = []   # летящие отправки: (чат, текст, monotonic-старт)


def _chatting_on_read(chat_id, max_id, ses, flow, out):
    """Собеседник прочитал наши сообщения до max_id (только MTProto).
    Перенос дословный из cmd_chatting (on_read)."""
    if str(chat_id) != str(ses.chat):
        return
    ts = time.strftime('%H:%M:%S', time.localtime())
    with out.sent_lock:
        items = sorted(out.sent_msgs)
    for mid in items:
        if mid <= max_id and mid not in out.read_shown:
            out.read_shown.add(mid)
            flow.pending.put(f'[{ts}] прочитано (сообщ. #{mid})')


def _chatting_fallback(ses):
    """П185.4: демон умер в chatting-сессии — прозрачный фолбэк на
    локальный UserApi (user.session освобождается после смерти
    демона): сброс кеша ctx + обновление снимка сессии (ses.api —
    снимок: receiver и отправка читают его). False — локальный путь
    недоступен (нет api_id/api_hash)."""
    try:
        ses.ctx.fallback_from_daemon()
    except CommandError:
        return False
    ses.api = ses.ctx.api
    return True


def _chatting_receiver_fallback(ses, flow):
    """П185.4: DaemonLostError приёмника — демон умер: сессия
    освобождена, фолбэк на локальный UserApi (приём продолжается —
    локальный UserApi подключится лениво); фолбэк невозможен (нет
    api_id/api_hash) — приём остановлен."""
    if _chatting_fallback(ses):
        flow.pending.put('(демон умер — перехожу на локальный '
                         'UserApi, продолжаю приём...)')
    else:
        flow.pending.put('(демон умер; локальный UserApi недоступен — '
                         'приём остановлен)')
        flow.stop.set()


def _chatting_handle_update(ses, flow, out, update, learned):
    """Один апдейт приёмника: message_read — отметки «прочитано»
    (п185.2; в фолбэке канал молчит — отметки через read_notify);
    сообщение целевого чата — лента и буфер (п188: своё не-эхо
    этой сессии тоже показывается)."""
    read = update.get('message_read')
    if read:
        _chatting_on_read(read.get('chat_id'), read.get('max_id'),
                          ses, flow, out)
        return
    msg = update.get('message') or update.get('edited_message')
    if not msg or str((msg.get('chat') or {}).get('id')) != str(ses.chat):
        return  # сообщения других чатов не показываем
    learned.append(update)   # файл из целевого чата — в реестр
    if _chatting_is_own(ses, msg):
        if _chatting_own_echo(out, ses, msg):
            return  # эхо отправки этой сессии — уже показано
        # своё с другого устройства/тулзы — в ленту и буфер (видит TAB — п187.2)
        entry = _buf_entry(ses.ui, update, msg)
        entry['out'] = True
    else:
        flow.received[0] += 1
        entry = _buf_entry(ses.ui, update, msg)   # история для /history
    flow.buf.append(entry)
    if entry['line']:
        flow.pending.put(entry['line'])


def _chatting_receiver(ses, flow, out):
    """Поток-приёмник: апдейты печатаются по мере поступления, пока
    основной поток ждёт ввода (обработка — _chatting_handle_update;
    своё не-эхо — в ленту, п188). п185.4: DaemonLostError — фолбэк
    на локальный UserApi (приём продолжается)."""
    offset = None
    mirror_seen = 0   # п190: курсор зеркала исходящих бота (синтетика)
    ring_epoch = None   # п210: эпоха кольца демона — валидность курсоров
    learned = []   # апдейты целевого чата для реестра файлов
    while not flow.stop.is_set():
        t0 = time.monotonic()
        try:
            # п185.5: bot-опрос через кольцо демона (иначе второй
            # потребитель getUpdates вырывает апдейты у poller-а);
            # демон недоступен — прямой вызов (прозрачный фолбэк);
            # п190: mirror_offset — opt-in курсор синтетики зеркала
            get = _bot_events_get(ses.ctx)
            updates, resp_epoch = get(offset=offset, timeout=2, limit=100,
                                      socket_timeout=5,
                                      mirror_offset=mirror_seen)
            # п210: демон перезапускался — кольцо новое, курсоры
            # устарели (seq и синтетика считаются от начала процесса:
            # старый курсор молча отфильтровал бы свежие события —
            # инцидент владельца 2027-01-01): сброс в ноль и
            # переспрос; события этого ответа отброшены (их
            # отфильтровал старый курсор)
            restart, ring_epoch = _ring_epoch_update(ring_epoch,
                                                     resp_epoch)
            if restart:
                offset = None
                mirror_seen = 0
                continue
        except DaemonLostError:
            _chatting_receiver_fallback(ses, flow)
            flow.stop.wait(1)
            continue
        except TelegramError as e:
            # сетевая ошибка не фатальна: сообщаем и повторяем
            flow.pending.put(f'(ошибка updates: {e} — повторяю...)')
            flow.stop.wait(2)
            continue
        for update in updates:
            uid = update.get('update_id')
            # п191 (решение владельца 2026-12-30, вариант A): единая
            # конвенция курсора — «последний обработанный id» (без +1):
            # фильтр кольца строгий (> after), последовательные id
            # проходят (старая конвенция Bot API +1 корректна для
            # прямого getUpdates, но в кольце отсеивала соседнее
            # событие — живой тест владельца: потерян второй из двух
            # ответов). Прямой путь конвертирует адаптер _direct
            # (commands_common). Зеркало (п190) — отдельный курсор,
            # та же конвенция; входящий offset синтетикой не двигается
            if uid is None:
                offset = (offset or 0) + 1   # защитно: id есть всегда
            elif uid >= BOT_MIRROR_ID_BASE:
                mirror_seen = max(mirror_seen, uid)
            else:
                offset = uid
            if flow.stop.is_set():
                break
            _chatting_handle_update(ses, flow, out, update, learned)
        if learned:
            _remember_files(ses.ctx, learned)  # конфиг пишет только приёмник
            learned = []   # обработанные не переписывать каждый цикл
        # Мок-режимы отвечают мгновенно — не крутим CPU впустую
        if not updates and time.monotonic() - t0 < 0.5:
            flow.stop.wait(0.25)


def _chatting_drain(ses, flow):
    """Показать накопленные строки (fallback без редактора). Перенос
    дословный из cmd_chatting (drain)."""
    while True:
        try:
            ses.ui.print(flow.pending.get_nowait())
        except queue.Empty:
            return


def _chatting_is_own(ses, msg):
    """п188: сообщение своё — out-флаг (MTProto) или автор == my_id
    (bot-режим: у сообщений бота out-флага нет — решение 1)."""
    frm = msg.get('from') or {}
    return bool(msg.get('out')) or (ses.my_id is not None
                                    and frm.get('id') == ses.my_id)


def _chatting_own_echo(out, ses, msg):
    """п188: своё сообщение — эхо отправки ЭТОЙ сессии? mid в
    sent_msgs или летящая отправка совпала (чат+текст) — эхо
    (send-путь уже напечатал «Вы: ...»); иначе — с другого устройства."""
    mid = msg.get('message_id')
    txt = msg.get('text') or ''
    chat = str(ses.chat)
    with out.sent_lock:
        if mid is not None and mid in out.sent_msgs:
            return True
        return any(m_chat == chat and m_text == txt for m_chat, m_text, _ in out.sending)


def _chatting_send_text(ses, flow, out, line, text):
    """Отправка сообщения в чат: маркер летящей отправки (гонка эха —
    п188), регистрация в sent_msgs, эхо, буфер сессии.
    KeyboardInterrupt/TelegramError всплывают к вызывающей стороне."""
    marker = (str(ses.chat), text, time.monotonic())
    with out.sent_lock:
        out.sending.append(marker)
    try:
        msg = ses.api.send_message(ses.chat, text)
    except BaseException:
        # pylint: disable=broad-except — маркер снимается при любой ошибке
        with out.sent_lock:
            out.sending.remove(marker)
        raise
    out.sent += 1
    mid = msg.get('message_id')
    sent_at = msg.get('date') or time.time()
    # под ОДНОЙ блокировкой: маркер снят и mid записан — окна гонки нет
    with out.sent_lock:
        if marker in out.sending:
            out.sending.remove(marker)
        if mid is not None:
            out.sent_msgs[mid] = sent_at
    ts = time.strftime('%H:%M:%S', time.localtime(sent_at))
    # эхо набранной строки стирается — сообщение встаёт на его
    # место (в редакторе это делает erase_on_enter, здесь — вручную)
    if flow.editor is None:
        _erase_last_input_line(line)
    # своё сообщение — красным, хвост приглушённый; оба цвета
    # зависят от msg_colors (colors off — строка полностью
    # обычный текст)
    ses.ui.print(ses.ui.paint(f'[{ts}] Вы: {text}', Colors.RED,
                              msg_color=True)
                 + ses.ui.paint(f' (отправлено '
                                f'#{mid if mid is not None else "?"})',
                                Colors.GRAY, msg_color=True))
    # своё сообщение — в буфере сессии (для /history)
    _own = {'message': {'message_id': mid,
                        'date': int(sent_at),
                        'chat': {'id': ses.chat}, 'text': text,
                        'out': True}}
    flow.buf.append(_buf_entry(ses.ui, _own, _own['message']))
    if flow.editor is None:
        _chatting_drain(ses, flow)


def _chatting_loop(ses, flow, out, hist, thread):
    """Живой цикл chatting: ввод → отправка / команды чата;
    финализация (join). Перенос дословный из cmd_chatting (R0914);
    ctx/ui/чат — из сессии (ses); редактор + драйнер ставятся здесь
    (_chatting_input_setup)."""
    # Редактор + драйнер — _chatting_input_setup (перенос дословный)
    editor, drainer = _chatting_input_setup(flow.pending, ses.ui,
                                            flow.stop)
    flow.editor = editor

    try:
        while True:
            # ввод — _chatting_read_line (перенос дословный)
            line = _chatting_read_line(editor, hist, flow.pending)
            if line is None:
                break
            text = line.strip()
            if text.startswith('/'):
                # команда чата: собеседнику не уходит, обрабатывает клиент
                # — _chatting_command (п187.1: сессия + поток вместо
                # ctx/chat/ui/buf)
                if not _chatting_command(ses, flow, text):
                    break
                continue
            if not text or text.lower() in ('exit', 'quit', '/exit',
                                            '/quit'):
                break
            try:
                _chatting_send_text(ses, flow, out, line, text)
            except KeyboardInterrupt:
                sys.stdout.write('\n')
                break
            except DaemonLostError:
                # п185.4: демон умер — фолбэк на локальный UserApi;
                # повторить отправку автоматически нельзя (сообщение
                # могло не уйти) — уведомить и продолжить ввод
                if not _chatting_fallback(ses):
                    ses.ui.error('Демон умер и локальный UserApi '
                                 'недоступен — выход из chatting')
                    break
                ses.ui.warn('Демон умер — перехожу на локальный '
                            'UserApi (сообщение могло не уйти — '
                            'повторите отправку)')
            except TelegramError as e:
                ses.ui.error(e)
    finally:
        flow.stop.set()
        thread.join(timeout=1.0)
        if drainer is not None:
            drainer.join(timeout=0.5)


@command('chatting', 'chatting [chat_id]',
         'Живой чат: входящие сообщения появляются сразу, каждая набранная '
         'строка уходит собеседнику. Выход: Ctrl+C, пустая строка или '
         '/quit. Команды чата: /download [папка], /photo [папка], '
         '/history [N], /chat, /members, /edit, /delete, /react, '
         '/info, /help, '
         '/quit, /exit (имя можно не набирать полностью). Если обязательный '
         'аргумент команды не набран — режим набора аргументов (Tab — id '
         'из буфера сессии; для /edit подставляется текст сообщения)',
         aliases=('talk',))
def cmd_chatting(ctx, args, ui):
    # Сессия: чат + название + свой id — _chatting_session (перенос
    # дословный)
    """chatting: инчат-сессия — приём/слив сообщений, /-команды чата."""
    chat, title, my_id = _chatting_session(ctx, args, ui)
    api = ctx.api

    ctx.config.remember_chat(chat, title or str(chat))

    # Держатели состояния: сессия, поток приёма, реестр отправки
    ses = _ChattingSession(ctx, api, ui, chat, my_id)
    flow = _ChattingFlow(ctx.config.history_max_messages,
                         ctx.config.history_max_mb)
    out = _ChattingOut()
    hist = []                 # история сообщений этой сессии chatting

    # Биндер MTProto read_notify: состояние — ses/flow/out (лямбда
    # вместо имени-замыкания — R0914)
    if hasattr(api, 'read_notify'):
        api.read_notify = lambda chat_id, max_id: _chatting_on_read(
            chat_id, max_id, ses, flow, out)

    # Поток приёма — _chatting_receiver (перенос дословный; п185.2:
    # out — ветка message_read)
    thread = threading.Thread(target=_chatting_receiver,
                              args=(ses, flow, out), name='tg-chatting',
                              daemon=True)
    thread.start()

    # Баннер — _chatting_banner (перенос дословный)
    _chatting_banner(api, ui, chat, title)

    _chatting_loop(ses, flow, out, hist, thread)
    _chatting_drain(ses, flow)
    ui.success(f'Выход из chatting: отправлено {out.sent}, '
               f'получено {flow.received[0]}.')


def _erase_last_input_line(typed):
    """Стереть последнюю эхо-строку ввода (фолбэк без msvcrt-редактора).

    input() уже перевёл строку — поднимаемся на одну вверх и стираем её;
    затем вывод отправленного сообщения встаёт на её место. Делается
    только в живом терминале и только если строка точно умещается в
    одну физическую (перенос строки сломал бы «подъём наверх»).
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    width = shutil.get_terminal_size().columns
    if len('→ ') + len(typed) >= width:
        return
    sys.stdout.write('\x1b[1A\r\x1b[K')
    sys.stdout.flush()

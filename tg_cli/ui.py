"""Консольный вывод: цвета, таблицы, форматирование объектов Telegram."""

import os
import sys
import threading
import time


class Colors:
    """ANSI-коды цветов для консольного вывода."""

    RESET = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    RED = '\033[31m'
    GREEN = '\033[32m'
    YELLOW = '\033[33m'
    BLUE = '\033[34m'
    MAGENTA = '\033[35m'
    CYAN = '\033[36m'
    GRAY = '\033[90m'


def _update_date(update):
    """Unix-время апдейта для отображения.

    Приоритет:
      1. update['date'] — время приёма события (ставит user-режим, _push);
      2. время самого сообщения — у апдейтов Bot API верхнеуровневого
         date нет, раньше из-за этого все сообщения показывались как
         03:00:00 (epoch 0 в местном времени);
      3. текущее время — если дат нет вовсе.
    """
    d = update.get('date') or 0
    if not d:
        msg = (update.get('message') or update.get('edited_message')
               or update.get('channel_post') or {})
        d = msg.get('edit_date') or msg.get('date') or 0
    return d or time.time()


class UI:
    """Консольный интерфейс: цветной вывод и запросы у пользователя."""

    def __init__(self, force_color=None):
        # Включаем ANSI-escape-коды в консоли Windows 10+ — прямым
        # вызовом SetConsoleMode, БЕЗ подпроцессов. Раньше тут стоял
        # os.system(''): тот плодил cmd.exe, а в detached-демоне тот
        # получал НОВУЮ сессию консоли — у системного терминала
        # мелькало окно при каждом перезапуске демона (наблюдение
        # владельца, 2026-12-17). Трассировка показала: в демоне
        # isatty() почему-то True (заглушка интерпретатора
        # подсовывает консольные хендлы вместо NUL), так что фильтр
        # по isatty не спасал. Нет консоли — GetConsoleMode отказал,
        # включать нечего.
        if os.name == 'nt':
            try:
                import ctypes
                k32 = ctypes.windll.kernel32
                k32.GetStdHandle.restype = ctypes.c_void_p
                k32.GetConsoleMode.argtypes = [
                    ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
                k32.SetConsoleMode.argtypes = [ctypes.c_void_p,
                                               ctypes.c_uint32]
                handle = k32.GetStdHandle(-11)   # STD_OUTPUT_HANDLE
                mode = ctypes.c_uint32()
                # 0x0004 = ENABLE_VIRTUAL_TERMINAL_PROCESSING
                if handle and k32.GetConsoleMode(handle, ctypes.byref(mode)):
                    k32.SetConsoleMode(handle, mode.value | 0x0004)
            except Exception:
                pass
        if force_color is None:
            self.color = sys.stdout.isatty() and not os.environ.get('NO_COLOR')
        else:
            self.color = force_color
        # Вывод из нескольких потоков (режим chatting: приёмник + ввод)
        self._lock = threading.Lock()
        # раскраска текста сообщений: собеседник зелёный, свой красный
        # (конфиг msg_colors, переключается командой colors)
        self.msg_colors = True

    # ---- базовый вывод ---------------------------------------------------
    def print(self, text='', *codes):  # pylint: disable=keyword-arg-before-vararg
        """print: строка с кодами цвета (под локом — вывод не рвётся)."""
        with self._lock:
            if codes and self.color:
                print(''.join(codes) + str(text) + Colors.RESET)
            else:
                print(text)

    def bold(self, text):
        """bold: жирный текст (без цвета — как есть)."""
        return Colors.BOLD + str(text) + Colors.RESET if self.color else str(text)

    def paint(self, text, color, msg_color=False):
        """Обернуть текст в цвет (если раскраска вообще включена).

        msg_color=True — красить только при настройке msg_colors
        (текст сообщений); обычные цвета (подсказки, статусы) работают
        всегда при включённом цвете.
        """
        text = str(text)
        if not self.color or (msg_color and not self.msg_colors):
            return text
        return color + text + Colors.RESET

    def info(self, text):
        """info: информационная строка (голубая)."""
        self.print(text, Colors.CYAN)

    def success(self, text):
        """success: строка успеха (зелёная)."""
        self.print(text, Colors.GREEN)

    def warn(self, text):
        """warn: предупреждение (жёлтая)."""
        self.print(text, Colors.YELLOW)

    def dim(self, text):
        """dim: приглушённая строка (серая)."""
        self.print(text, Colors.GRAY)

    def error(self, text):
        """error: строка ошибки («ошибка: …», красная)."""
        line = 'ошибка: ' + str(text)
        with self._lock:
            if self.color:
                print(Colors.RED + Colors.BOLD + line + Colors.RESET,
                      file=sys.stderr)
            else:
                print(line, file=sys.stderr)

    def header(self, text):
        """header: заголовок (жирный пурпурный)."""
        self.print(text, Colors.BOLD, Colors.MAGENTA)

    def table(self, headers, rows, max_width=64):
        """Простая таблица с выравниванием по ширине."""
        headers = [str(header) for header in headers]
        rows = [[str(cell) for cell in row] for row in rows]
        if not headers:
            for row in rows:
                self.print('  '.join(row).rstrip())
            return
        widths = [len(header) for header in headers]
        for row in rows:
            for i, cell in enumerate(row[:len(headers)]):
                widths[i] = max(widths[i], min(len(cell), max_width))

        def fmt(cells):
            parts = []
            for i, w in enumerate(widths):
                cell = cells[i] if i < len(cells) else ''
                if len(cell) > w:
                    cell = cell[:w - 1] + '…'
                parts.append(cell.ljust(w))
            return '  '.join(parts).rstrip()

        self.print(self.bold(fmt(headers)))
        for row in rows:
            self.print(fmt(row))

    # ---- форматирование данных Telegram -----------------------------------
    def render_update(self, update):
        """render_update: апдейт Telegram → человекочитаемые строки."""
        ts = time.strftime('%H:%M:%S', time.localtime(_update_date(update)))
        uid = update.get('update_id', '?')
        if 'message' in update:
            return self._render_message(ts, uid, 'сообщ.', update['message'])
        if 'edited_message' in update:
            return self._render_message(ts, uid, 'правк.', update['edited_message'])
        if 'channel_post' in update:
            return self._render_message(ts, uid, 'канал', update['channel_post'])
        if 'callback_query' in update:
            cq = update['callback_query']
            frm = ((cq.get('from') or {}).get('username')
                   or (cq.get('from') or {}).get('first_name') or '?')
            return f'[{ts}] #{uid} callback от {frm}: {cq.get("data", "")}'
        if 'inline_query' in update:
            iq = update['inline_query']
            return f'[{ts}] #{uid} inline-запрос: {iq.get("query", "")}'
        keys = ','.join(k for k in update if k not in ('update_id', 'date'))
        return f'[{ts}] #{uid} обновление: {keys}'

    def render_chat_message(self, update):
        """Компактная строка для режима chatting: время + имя + текст.

        После времени печатается имя: в группах — автор сообщения,
        в личном чате — собеседник, у своих — «Вы» (п190: синтетика
        зеркала демона — «Бот»); если имя взять неоткуда, строка
        остаётся без имени. None — если это не сообщение (другой тип
        апдейта).

        Вся строка красится целиком (msg_colors): входящее — зелёным,
        своё — красным; время и имя входят в раскраску.
        """
        kind = 'message' if 'message' in update else 'edited_message'
        if kind not in update:
            return None
        msg = update[kind]
        ts = time.strftime('%H:%M:%S', time.localtime(_update_date(update)))
        chat = msg.get('chat') or {}
        sender = msg.get('from') or msg.get('sender_chat') or {}
        if msg.get('out'):
            # своё сообщение помечаем явно; п190: синтетика зеркала
            # демона (bot_send) — ответ бота, метка «Бот:»
            name = 'Бот: ' if msg.get('bot_send') else 'Вы: '
        elif chat.get('type') in ('group', 'supergroup', 'channel'):
            name = ((sender.get('first_name') or sender.get('username')
                     or sender.get('title') or '?') + ': ')
        else:
            # личный чат: собеседник (из сообщения или из названия чата)
            who = (sender.get('first_name') or sender.get('username')
                   or chat.get('first_name') or chat.get('title') or '')
            name = (who + ': ') if who else ''
        mark = 'правка: ' if kind == 'edited_message' else ''
        line = f'[{ts}] {mark}{name}{self._content_plain(msg)}'
        color = Colors.RED if msg.get('out') else Colors.GREEN
        return self.paint(line, color, msg_color=True)

    def _render_message(self, ts, uid, kind, msg):
        chat = msg.get('chat') or {}
        cid = chat.get('id', '?')
        title = (chat.get('title') or chat.get('first_name')
                 or chat.get('username') or '')
        sender = msg.get('from') or msg.get('sender_chat') or {}
        sname = (sender.get('username') or sender.get('first_name')
                 or sender.get('title') or '—')
        title_part = f' «{title}»' if title else ''
        # message_id нужен для filemsg — показываем рядом с update_id
        mid = msg.get('message_id')
        uid_part = f'#{uid}' + (f' (msg {mid})' if mid is not None else '')
        return (f'[{ts}] {uid_part} {kind} | чат {cid}{title_part} | '
                f'{sname}: {self.render_content(msg)}')

    def render_content(self, msg):
        """Содержимое сообщения: собеседник — зелёным, своё — красным.

        Цвет текста зависит от настройки msg_colors (команда colors);
        флаг 'out' ставит user-режим (MTProto отдаёт и свои сообщения).
        """
        plain = self._content_plain(msg)
        if not plain:
            return plain
        color = Colors.RED if msg.get('out') else Colors.GREEN
        return self.paint(plain, color, msg_color=True)

    def _content_plain(self, msg):
        if 'text' in msg:
            return msg['text'].replace('\n', ' / ')
        if 'photo' in msg:
            return ('[фото] ' + (msg.get('caption') or '')).rstrip()
        if 'document' in msg:
            name = (msg['document'] or {}).get('file_name', '')
            cap = msg.get('caption')
            return '[документ] ' + name + (f' — {cap}' if cap else '')
        labels = {'animation': 'анимация', 'sticker': 'стикер',
                  'voice': 'голосовое', 'video': 'видео',
                  'video_note': 'видеокружок', 'audio': 'аудио',
                  'location': 'геолокация', 'contact': 'контакт',
                  'venue': 'место', 'dice': 'кубик', 'poll': 'опрос',
                  'game': 'игра'}
        for key, label in labels.items():
            if key in msg:
                extra = msg.get('caption') or ''
                if key == 'poll' and isinstance(msg[key], dict):
                    extra = msg[key].get('question', '')
                return f'[{label}]' + (f' {extra}' if extra else '')
        # пересланное / сервис / фолбэк — единый выход (п153 R0911:
        # хвост if/elif слит, число возвратов сокращено)
        if msg.get('forward_from') or msg.get('forward_origin') or msg.get('forward_sender_name'):
            result = '[пересланное сообщение]'
        elif 'new_chat_members' in msg:
            names = ', '.join(user.get('first_name', '?')
                              for user in msg['new_chat_members'])
            result = f'[сервис] пришли: {names}'
        elif 'left_chat_member' in msg:
            result = '[сервис] вышел: ' + (msg['left_chat_member'] or {}).get('first_name', '?')
        else:
            skip = {'message_id', 'date', 'chat', 'from', 'sender_chat',
                    'forward_date', 'edit_date', 'out'}
            keys = [k for k in msg if k not in skip]
            result = '[' + (keys[0] if keys else 'пусто') + ']'
        return result

    def render_user(self, user):
        """render_user: пользователь → строки для вывода."""
        last = user.get('last_name')
        full_name = (user.get('first_name') or '') + (
            ' ' + last if last else '')
        lines = [
            f'ID:       {user.get("id")}',
            f'Имя:      {full_name}'.rstrip(),
            f'Username: @{user.get("username")}' if user.get('username') else 'Username: —',
            f'Бот:      {"да" if user.get("is_bot") else "нет"}',
        ]
        extras = []
        if user.get('can_join_groups') is not None:
            extras.append(f'в groups: {"да" if user["can_join_groups"] else "нет"}')
        if user.get('supports_inline_queries'):
            extras.append('inline-режим: да')
        if extras:
            lines.append('Особое:   ' + ', '.join(extras))
        return '\n'.join(lines)

    def render_chat(self, chat):
        """render_chat: чат → строки для вывода."""
        lines = [
            f'ID:        {chat.get("id")}',
            f'Тип:       {chat.get("type", "?")}',
        ]
        title = chat.get('title') or chat.get('first_name') or ''
        if title:
            lines.append(f'Название:  {title}')
        if chat.get('username'):
            lines.append(f'Username:  @{chat["username"]}')
        if chat.get('description'):
            lines.append(f'Описание:  {chat["description"]}')
        if chat.get('bio'):
            lines.append(f'Био:       {chat["bio"]}')
        pc = chat.get('photo')
        fid = (pc.get('small_file_id') or pc.get('file_id')
               if isinstance(pc, dict) else None)
        if fid:
            # полный id: его можно скопировать в `file <id>`
            lines.append('Фото:      есть (file_id: ' + str(fid) + ')')
        return '\n'.join(lines)

    def render_file(self, file):
        """render_file: файл → строки для вывода."""
        lines = [
            f'File ID:   {file.get("file_id")}',
            f'Размер:    {file.get("file_size", "?")} байт',
            f'Путь:      {file.get("file_path", "?")}',
        ]
        return '\n'.join(lines)

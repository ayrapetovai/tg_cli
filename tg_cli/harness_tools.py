# -*- coding: utf-8 -*-
"""Файловые инструменты харнеса (фазы 10–12): read / write / edit /
glob / grep / shell; тул python — прямое исполнение Python-кода без
файла на диске (п74); веб-инструменты (п48): webfetch / websearch
(+ достройка SSL-цепочки через crypt32 Windows, п48.1).

По образцу opencode (HARNESS.md, «Файловые инструменты и оболочка»,
дополнение 2): те же входы и лимиты — read: номера строк, offset/limit
с потолком 2000 строк / 50 KB, листинг каталога; write: создание /
перезапись с авто-созданием родительских каталогов; edit: точное
совпадение, уникальность без replaceAll, replaceAll — замена всех
вхождений, учёт CRLF; glob/grep: поиск путей и содержимого (дефолт
лимита 100, пометка усечения как у opencode); shell-тул по
платформе (п113, решение владельца 2026-12-24: имя тула = имя
шелла — Windows powershell / macOS zsh / Linux bash; запуск через
argv); команда с таймаутом (дефолт 120 с, потолок 600 с), по
таймауту — убийство всего дерева процессов (основной слой —
taskkill /T /F / killpg группы; дополнительный — job-объект
KILL_ON_JOB_CLOSE); вывод сверх
лимита — весь в временный файл + превью. Реализация — только
стандартная библиотека Python (os.walk + fnmatch/re + subprocess
вместо ripgrep и шелл-рантайма opencode).

Пути — по всей системе (решение владельца 2026-12-18, confinement
снят): относительные разрешаются от рабочего каталога (harness.workdir
— база удобства и корень поиска по умолчанию), абсолютные — любые.
Строки успеха — английские (модельные, как у opencode); ошибки —
русские (единый конвейер «Ошибка инструмента»). Shell-операции
пишутся в журнал client.log (аудит).
"""
import base64
import difflib
import fnmatch
import hashlib
import json
import os
import re
import signal
import shutil
import subprocess
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from . import file_snapshots
from . import system_chain
from .logging_setup import get_logger

# Потолки страницы read — как MAX_READ_LINES / MAX_READ_BYTES у
# opencode (packages/core/src/tool/read-filesystem.ts)
MAX_READ_LINES = 2000
MAX_READ_BYTES = 50 * 1024

# Дефолтный лимит поиска glob/grep — как DEFAULT_SEARCH_LIMIT у
# opencode (packages/core/src/filesystem.ts)
DEFAULT_SEARCH_LIMIT = 100

# Таймаут обхода каталога в glob/grep — как SEARCH_TIMEOUT_MS у
# opencode (packages/core/src/filesystem.ts): os.walk без дедлайна
# может подвесить воркер харнеса на огромном дереве (C:\,
# node_modules) — тот же класс бага, что shell-инцидент 2026-12-18
# (PROPOSALS.md п31). По исчерпании — ToolError: ошибка инструмента
# превращается в строку для модели, цикл воркера жив.
SEARCH_TIMEOUT = 30.0

# Длинная строка в результатах grep: окно вокруг первого совпадения
# (у opencode — превью строки); остальное отбрасываем
GREP_LINE_WIDTH = 300

# shell (фаза 12): таймауты и лимиты вывода — семантика opencode
# (DEFAULT_TIMEOUT_MS — 2 минуты, MAX_TIMEOUT_MS — 10 минут;
# tool-output: 2000 строк / 50 KB — те же потолки, что у read)
SHELL_DEFAULT_TIMEOUT = 120
SHELL_MAX_TIMEOUT = 600

# Шелл-тул по платформе (п113, решение владельца 2026-12-24): имя
# тула = имя шелла платформы (Windows — powershell, macOS — zsh,
# Linux — bash). Запуск через argv ([shell, флаги, команда]) — строка
# команды не проходит промежуточный парсинг обёртки (класс бага с
# экранированными кавычками — диагностика 2026-12-24). Оверрайд
# harness.shell убран; старое имя 'shell' — совместимый алиас.
def shell_tool_name():
    """Имя шелл-тула текущей платформы (п113)."""
    if sys.platform == 'win32':
        return 'powershell'
    if sys.platform == 'darwin':
        return 'zsh'
    return 'bash'


# UTF-8-префикс для PowerShell (прецедент п44): PS 5.1 в pipe пишет
# вывод в OEM-кодировке — принудительно UTF-8 (кириллица модели
# читаема без скоринга CP). Ставится одной строкой перед командой
# модели; stderr PS остаётся в OEM — его покрывает посрочный декод
# _decode_shell_output (эмпирика 2026-12-24).
_PS_UTF8_PREFIX = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                   "$OutputEncoding=[Text.Encoding]::UTF8; ")

# Известные пути установки pwsh (п114): фолбэк, если PATH не находит —
# установщик winget/Microsoft кладёт pwsh сюда и обновляет машинный
# PATH, но окружение уже запущенного демона может его не содержать
_PS_KNOWN_PATHS = (r'C:\Program Files\PowerShell\7\pwsh.exe',
                   r'C:\Program Files (x86)\PowerShell\7\pwsh.exe')

# Кеш выбора шелла (п114): выбор делается ОДИН раз на процесс (на
# старте демона — prime_shell), результат кешируется по sys.platform.
# Недавно установленный pwsh подхватывается только после перезапуска
# демона (решение владельца 2026-12-25)
_SHELL_SPAWN_CACHE = {}


def _resolve_ps_spawn():
    """(exe, флаги, префикс) для Windows (п114): PowerShell 7+ (pwsh),
    если найден (PATH, затем известные пути), иначе powershell.exe 5.1.
    Мотив: у PS 7.3+ есть $PSNativeCommandArgumentPassing — аргументы
    нативным программам (python, git, ...) передаются с корректным
    экранированием, класс «съеденных кавычек» в python -c "..."
    (диагностика 2026-12-24/25) уходит; плюс &&/|| и быстрый старт.
    PS 7.0–7.2 — legacy-передача аргументов (как у 5.1). Вызывается
    только из _shell_spawn (результат кешируется там же)."""
    pwsh = shutil.which('pwsh')
    if not pwsh:
        pwsh = next((p for p in _PS_KNOWN_PATHS if os.path.exists(p)),
                    None)
    if pwsh:
        return (pwsh, ['-NoProfile', '-Command'], _PS_UTF8_PREFIX)
    return ('powershell.exe', ['-NoProfile', '-Command'], _PS_UTF8_PREFIX)


def _shell_spawn():
    """(exe, флаги, префикс команды) — запуск шелла платформы (п113,
    п114). Windows: PowerShell — pwsh (7+), если есть, иначе
    powershell.exe 5.1 (выбор один раз, кешируется — _resolve_ps_spawn);
    macOS: zsh -c; Linux: bash -c. exe — через PATH, фолбэк /bin/*."""
    plat = sys.platform
    spawn = _SHELL_SPAWN_CACHE.get(plat)
    if spawn is None:
        if plat == 'win32':
            spawn = _resolve_ps_spawn()
        elif plat == 'darwin':
            spawn = (shutil.which('zsh') or '/bin/zsh', ['-c'], '')
        else:
            spawn = (shutil.which('bash') or '/bin/bash', ['-c'], '')
        _SHELL_SPAWN_CACHE[plat] = spawn
    return spawn


def prime_shell():
    """Выбор шелла на старте демона (п114): один раз на процесс
    разрешает шелл платформы (Windows — pwsh при наличии, иначе
    powershell.exe 5.1; результат кешируется в _shell_spawn) и
    возвращает (exe, флаги, префикс). Вызывает AgentDaemon.run."""
    return _shell_spawn()


# Таймаут сбора вывода после убийства дерева процессов (grace): если
# все держатели трубки закрыты — communicate возвращается почти сразу;
# это страховка от вечно живущего осиротевшего держателя
SHELL_KILL_GRACE = 10

# Тул python (п74, 2026-12-21): лимит размера кода (байты UTF-8) —
# защита от случайного мегабайтного дампа (решение владельца 7B);
# превью кода в аудите — первые 500 символов (4A; как %.200s у
# shell-команд — полное восстановление кода из лога не гарантировано)
CODE_MAX_BYTES = 256 * 1024
CODE_PREVIEW_CHARS = 500

# Спавн детей без консольного окна (Windows): демон detached (своей
# консоли нет — DETACHED_PROCESS), и console-app ребёнок (cmd.exe,
# python.exe, taskkill.exe) без CREATE_NO_WINDOW получает новое
# видимое окно на время жизни (Win11: хост Windows Terminal —
# CASCADIA_HOSTING_WINDOW_CLASS; замер зонда 2026-12-21: +2 окна на
# спавн без флага, +0 с флагом; заметил владелец в живом тесте).
# Паттерн — как _NO_WINDOW в agentd.py (вызовы opencode CLI).
# На POSIX getattr даёт 0 — no-op.
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# Убийство дерева процессов по таймауту (инцидент 2026-12-18: демон-
# внук, переживший убитый cmd.exe, держал stdout-трубку —
# subprocess.run висел вечно, воркер харнеса вставал). Два слоя:
# (1) ОСНОВНОЙ — taskkill /T /F (Windows) / killpg группы (POSIX):
#     обходит связи родитель-потомок во время убийства, членство в
#     job не нужно; (2) ДОПОЛНИТЕЛЬНЫЙ — Windows Job Object с флагом
#     KILL_ON_JOB_CLOSE (ctypes из стандартной библиотеки): закрытие
#     хендла убивает процессы job'а — покрывает прямые цепи и сирот
#     после нормального завершения команды.
#     ВАЖНО (эмпирика 2026-12-18): через cmd.exe членство в job НЕ
#     наследуется потомками (сам cmd в job есть — а порождённые им
#     процессы после закрытия job живут) — поэтому для shell-дерева
#     основной слой именно taskkill. subprocess.run с timeout не
#     годится: после убийства дочернего процесса communicate() ждёт
#     EOF трубки, которую держит внук — зависание без таймаута.
if sys.platform == 'win32':
    import ctypes

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOBOBJECT_EXTENDED_LIMIT_INFORMATION = 9  # класс информации

    class _JOB_BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', ctypes.c_longlong),
            ('PerJobUserTimeLimit', ctypes.c_longlong),
            ('LimitFlags', ctypes.c_uint32),
            ('MinimumWorkingSetSize', ctypes.c_size_t),
            ('MaximumWorkingSetSize', ctypes.c_size_t),
            ('ActiveProcessLimit', ctypes.c_uint32),
            ('Affinity', ctypes.c_size_t),
            ('PriorityClass', ctypes.c_uint32),
            ('SchedulingClass', ctypes.c_uint32),
        ]

    class _JOB_IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ('ReadOperationCount', ctypes.c_ulonglong),
            ('WriteOperationCount', ctypes.c_ulonglong),
            ('OtherOperationCount', ctypes.c_ulonglong),
            ('ReadTransferCount', ctypes.c_ulonglong),
            ('WriteTransferCount', ctypes.c_ulonglong),
            ('OtherTransferCount', ctypes.c_ulonglong),
        ]

    class _JOB_EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ('BasicLimitInformation', _JOB_BASIC_LIMIT),
            ('IoInfo', _JOB_IO_COUNTERS),
            ('ProcessMemoryLimit', ctypes.c_size_t),
            ('JobMemoryLimit', ctypes.c_size_t),
            ('PeakProcessMemoryUsed', ctypes.c_size_t),
            ('PeakJobMemoryUsed', ctypes.c_size_t),
        ]
SHELL_PREVIEW_LINES = 500

# Потолок длины строки в read — как MAX_LINE_LENGTH у opencode (усечение
# хвоста с пометкой: одна минифицированная строка не съедает страницу
# и токены). Реальный потолок задаётся конфигом harness.read_line_limit
# (дефолт — это значение; 0 — строки целиком); PROPOSALS.md п32.
MAX_LINE_LENGTH = 2000

# Контекст diff в результате edit (PROPOSALS.md п33): сколько строк
# вокруг изменения показывает unified diff (как у git diff /
# opencode edit). Настройка конфига harness.edit_diff_context
# (дефолт 3; 0 — diff без контекста; выключен — конфиг
# harness.edit_diff=false).
EDIT_DIFF_CONTEXT = 3

# Имена файловых инструментов (как у opencode) + снимки/откат (п35:
# страховка write/edit для файлов вне git-репозитория) + cd (п56:
# смена рабочей директории сессии) + python (п74: прямое исполнение
# Python-кода без файла на диске; переименован из code, v1.48.162) +
# шелл-тул платформы и совместимый алиас 'shell' (п113)
TOOL_NAMES = frozenset({'read', 'write', 'edit', 'glob', 'grep',
                        shell_tool_name(), 'shell', 'python',
                        'snapshots', 'revert', 'cd', 'view_image'})

# Веб-инструменты (п48 PROPOSALS.md, по образцу opencode webfetch/
# websearch): отдельные имена — не файловые (в TOOL_NAMES не входят);
# маршрутизация — agentd._harness_tool (веб-ветка) + web_execute ниже
WEB_TOOL_NAMES = frozenset({'webfetch', 'websearch'})

# webfetch: таймаут, потолок чтения (байты), User-Agent (нейтральный,
# но не python-urllib — часть сайтов режет дефолтный)
WEB_FETCH_TIMEOUT = 30.0
WEB_FETCH_MAX_BYTES = 1024 * 1024
WEB_FETCH_USER_AGENT = 'tg-cli-harness/1.0 (+Mozilla/5.0 compatible)'
# Дефолт усечения текста страницы (символы); реальный потолок —
# конфиг harness.webfetch_max_chars
WEB_FETCH_DEFAULT_CHARS = 20000

# websearch (п48): Tavily — провайдер v1 (docs.tavily.com); без ключа
# — keyless-режим (X-Tavily-Access-Mode: keyless, бесплатно с
# рейт-лимитом; с ключом — Authorization: Bearer, приоритет ключа).
# Лимиты выдачи — как в схеме инструмента (1..10, дефолт 5)
WEB_SEARCH_URL = 'https://api.tavily.com/search'
WEB_SEARCH_TIMEOUT = 30.0
WEB_SEARCH_DEFAULT_RESULTS = 5
WEB_SEARCH_MAX_RESULTS = 10
WEB_SEARCH_SNIPPET_LIMIT = 500


class ToolError(ValueError):
    """Ошибка инструмента: сообщение уходит модели (харнес превращает
    любое исключение в строку результата)."""


def _pos_int(value, name):
    """Целый аргумент >= 1: мусор — ToolError."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ToolError(f'{name}: ожидается целое число')
    if n < 1:
        raise ToolError(f'{name}: ожидается положительное целое число')
    return n


def _resolve(path_str, workdir):
    """Путь -> абсолютный путь. Относительные разрешаются от workdir
    (база удобства; сам workdir — не ограничение), абсолютные — по
    всей системе (решение владельца 2026-12-18: confinement снят)."""
    s = str(path_str or '').strip()
    if not s:
        raise ToolError('path: путь не задан')
    base = os.path.realpath(str(workdir or os.getcwd()))
    p = s if os.path.isabs(s) else os.path.join(base, s)
    return os.path.realpath(p)


def _read_text(abs_path):
    """Файл как текст (utf-8; переводы строк сохраняются дословно);
    бинарный — ToolError."""
    try:
        with open(abs_path, 'r', encoding='utf-8', newline='') as f:
            return f.read()
    except UnicodeDecodeError as e:
        raise ToolError('файл не является текстом (бинарный)') from e
    except OSError as e:
        raise ToolError(f'не удалось прочитать файл: {e}') from e


# view_image (п62 PROPOSALS.md): файл-картинка с диска → глаза модели.
# Картинка видна в течение хода частями запроса (как картинка чата
# п58); результат — dict {'image', 'text'}: цикл (_loop) вытаскивает
# картинку и подставляет её image_url-частями, в историю попадает
# только текстовая метка. Потолок — как у картинки чата
# (data-URL раздувает payload и повторяется каждый раунд хода).
VIEW_IMAGE_MAX_BYTES = 10 * 1024 * 1024

# MIME по сигнатуре байт — надёжнее расширения (photo.jpg может
# оказаться png); webp — контейнер RIFF с меткой WEBP
_VIEW_MAGIC = (
    (b'\x89PNG\r\n\x1a\n', 'image/png'),
    (b'\xff\xd8\xff', 'image/jpeg'),
    (b'GIF87a', 'image/gif'),
    (b'GIF89a', 'image/gif'),
)


def _sniff_mime(data):
    """MIME по первым байтам файла; не картинка — None."""
    for magic, mime in _VIEW_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def view_image_file(arguments, workdir):
    """Путь → картинка как dict {'image': {'name', 'mime', 'url'},
    'text'}. Не картинка / слишком большой / файла нет — ToolError
    (харнес превратит в строку для модели). Читает не более потолок+1
    байта — огромный файл в память не тянем ради отказа."""
    raw = str((arguments or {}).get('path') or '').strip()
    p = _resolve(raw, workdir)
    if not os.path.isfile(p):
        raise ToolError(f'файл не найден: {raw}')
    try:
        with open(p, 'rb') as f:
            data = f.read(VIEW_IMAGE_MAX_BYTES + 1)
    except OSError as e:
        raise ToolError(f'не удалось прочитать файл: {e}') from e
    if len(data) > VIEW_IMAGE_MAX_BYTES:
        mib = VIEW_IMAGE_MAX_BYTES // (1024 * 1024)
        raise ToolError(f'{raw}: файл больше потолка {mib} МБ — не '
                        'показать')
    mime = _sniff_mime(data)
    if mime is None:
        raise ToolError(f'{raw}: не поддерживаемое изображение '
                        '(png/jpeg/gif/webp — по сигнатуре байт)')
    name = os.path.basename(p)
    return {'image': {'name': name, 'mime': mime,
                      'url': 'data:%s;base64,%s' % (
                          mime, base64.b64encode(data).decode('ascii'))},
            'text': (f'Показал себе изображение {name} ({mime}, '
                     f'{len(data)} байт) — картинка в сообщении '
                     'пользователя ниже результата инструмента.')}


def _clip_line(line, line_limit):
    """Усечение длинной строки для read (PROPOSALS.md п32, как
    MAX_LINE_LENGTH у opencode): хвост отбрасывается с пометкой —
    одна минифицированная строка не должна съедать страницу и
    токены. line_limit <= 0 — строка целиком."""
    if line_limit and len(line) > line_limit:
        return line[:line_limit] + '...(truncated)'
    return line


def _read_file(abs_path, offset, limit, line_limit=0):
    """Текстовый файл с номерами строк «<line>: <content>»; страница
    ограничена offset/limit и бюджетом байтов (MAX_READ_BYTES).
    line_limit — потолок длины строки (0 — без усечения); бюджет
    байтов считается по уже усечённым строкам."""
    lines = _read_text(abs_path).splitlines()
    total = len(lines)
    if offset - 1 >= total:
        return (f'(empty range: file has {total} line(s), '
                f'offset {offset} is out of range)')
    end = min(offset - 1 + limit, total)
    out = []
    size = 0
    for i in range(offset - 1, end):
        line = f'{i + 1}: {_clip_line(lines[i], line_limit)}'
        b = len(line.encode('utf-8')) + 1     # +1 — перевод строки
        if out and size + b > MAX_READ_BYTES:
            break
        out.append(line)
        size += b
    shown = len(out)
    result = '\n'.join(out)
    if offset - 1 + shown < total:
        result += (f'\n(truncated: showing lines {offset}..'
                   f'{offset + shown - 1} of {total}; '
                   f'use offset to continue)')
    return result


def _read_dir(abs_dir, offset, limit, line_limit=0):
    """Листинг каталога: по записи в строке (подкаталоги с «/» на
    хвосте); страница ограничена offset/limit; имена — через
    _clip_line (те же потолки, что у строк файла)."""
    try:
        entries = sorted(os.listdir(abs_dir))
    except OSError as e:
        raise ToolError(f'не удалось прочитать каталог: {e}') from e
    total = len(entries)
    page = entries[offset - 1: offset - 1 + limit]
    if not page:
        return (f'(empty range: directory has {total} entries, '
                f'offset {offset} is out of range)')
    lines = [_clip_line(
        n + ('/' if os.path.isdir(os.path.join(abs_dir, n)) else ''),
        line_limit) for n in page]
    result = '\n'.join(lines)
    if offset - 1 + len(page) < total:
        result += (f'\n(truncated: showing entries {offset}..'
                   f'{offset + len(page) - 1} of {total}; '
                   f'use offset to continue)')
    return result


def read_file(arguments, workdir, line_limit=0):
    """read: файл или каталог (семантика opencode read). line_limit —
    потолок длины строки (конфиг harness.read_line_limit; 0 — без
    усечения)."""
    path = arguments.get('path')
    abs_path = _resolve(path, workdir)
    if not os.path.exists(abs_path):
        raise ToolError(f'File not found: {path}')
    offset = 1
    if arguments.get('offset') is not None:
        offset = _pos_int(arguments.get('offset'), 'offset')
    limit = MAX_READ_LINES
    if arguments.get('limit') is not None:
        limit = min(_pos_int(arguments.get('limit'), 'limit'),
                    MAX_READ_LINES)
    if os.path.isdir(abs_path):
        return _read_dir(abs_path, offset, limit, line_limit)
    return _read_file(abs_path, offset, limit, line_limit)


def write_file(arguments, workdir, store=None):
    """write: создание/перезапись (родительские каталоги создаются
    автоматически; семантика opencode write). store — хранилище
    снимков (п35): прежняя версия фиксируется до перезаписи."""
    path = arguments.get('path')
    abs_path = _resolve(path, workdir)
    content = arguments.get('content')
    if not isinstance(content, str):
        raise ToolError('content: ожидается строка')
    existed = os.path.exists(abs_path)
    snap_id = None
    if store is not None and existed:
        snap_id = store.snapshot(abs_path)
    try:
        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(abs_path, 'w', encoding='utf-8', newline='') as f:
            f.write(content)
    except OSError as e:
        raise ToolError(f'не удалось записать файл: {e}') from e
    word = 'Wrote' if existed else 'Created'
    tail = f' (snapshot {snap_id})' if snap_id else ''
    return f'{word} file successfully: {abs_path}{tail}'


def _edit_diff(before, after, context=EDIT_DIFF_CONTEXT):
    """Unified diff «до → после» для результата edit (п33): модель
    видит, что именно изменилось, без лишнего read (экономия итераций
    и токенов; ловля правки не туда на месте). Формат как git diff:
    заголовок ---/+++, блоки @@ с номерами строк; context — строк
    вокруг изменения (0 — только изменённые). Длинная выдача
    ограничена: свыше MAX_DIFF_LINES строк — усечение с пометкой
    (одна правка не должна съедать страницу результата)."""
    lines_before = before.splitlines()
    lines_after = after.splitlines()
    diff = list(difflib.unified_diff(
        lines_before, lines_after,
        fromfile='before', tofile='after', lineterm='', n=context))
    if not diff:
        return ''
    MAX_DIFF_LINES = 200
    if len(diff) > MAX_DIFF_LINES:
        diff = diff[:MAX_DIFF_LINES] + [
            f'... (truncated: {len(diff) - MAX_DIFF_LINES} more '
            'lines; read the file for the full picture)']
    return '\n'.join(diff)


def edit_file(arguments, workdir, store=None, diff_context=None,
              diff_enabled=True):
    """edit: точная замена строки (семантика opencode edit): без
    replaceAll требуется уникальность совпадения; для CRLF-файла
    oldString/newString пробуются как есть и с адаптированными
    переводами строк. store — хранилище снимков (п35): прежняя
    версия фиксируется до правки. diff_context/diff_enabled —
    параметры diff в результате (п33; конфиг harness.edit_diff*)."""
    path = arguments.get('path')
    abs_path = _resolve(path, workdir)
    old = arguments.get('oldString')
    new = arguments.get('newString')
    if not isinstance(old, str) or not isinstance(new, str):
        raise ToolError('oldString/newString: ожидается строка')
    if not old:
        raise ToolError('oldString: не должен быть пустым')
    if old == new:
        raise ToolError('newString должна отличаться от oldString')
    replace_all = bool(arguments.get('replaceAll'))
    if not os.path.exists(abs_path):
        raise ToolError(f'File not found: {path}')
    content = _read_text(abs_path)
    # Сначала точное совпадение; если файл CRLF — вариант с
    # адаптированными переводами строк (opencode учитывает CRLF)
    variants = [(old, new)]
    if '\r\n' in content:

        def _adapt(s):
            return s.replace('\r\n', '\n').replace('\n', '\r\n')

        variants.append((_adapt(old), _adapt(new)))
    old_v, new_v, count = None, None, 0
    for old_v, new_v in variants:
        count = content.count(old_v)
        if count:
            break
    if not count:
        raise ToolError('oldString не найден в файле')
    if '\r\n' in content and new_v and '\n' in new_v.replace('\r\n', ''):
        # Точное совпадение по oldString без переводов строк: new
        # вставляется как есть — для CRLF-файла нормализуем его
        # переводы, иначе в файл попадут LF-строки (ревью п33,
        # решение владельца 2026-12-18)
        new_v = new_v.replace('\r\n', '\n').replace('\n', '\r\n')
    if count > 1 and not replace_all:
        raise ToolError(f'oldString найден {count} раз(а): требуется '
                        'ровно одно совпадение (или replaceAll=true)')
    if replace_all:
        updated = content.replace(old_v, new_v)
        n = count
    else:
        updated = content.replace(old_v, new_v, 1)
        n = 1
    snap_id = None
    if store is not None:
        snap_id = store.snapshot(abs_path)
    try:
        with open(abs_path, 'w', encoding='utf-8', newline='') as f:
            f.write(updated)
    except OSError as e:
        raise ToolError(f'не удалось записать файл: {e}') from e
    tail = f' ({n} replacements)' if n > 1 else ''
    if snap_id:
        tail += f' (snapshot {snap_id})'
    result = f'Edited: {abs_path}{tail}'
    if diff_enabled:
        ctx = EDIT_DIFF_CONTEXT if diff_context is None else diff_context
        diff = _edit_diff(content, updated, context=ctx)
        if diff:
            result += '\n\n' + diff
    return result


def _walk_files(abs_root, hidden, deadline=None):
    """Обход каталога: абсолютные пути файлов отсортированно; каталог
    .git отсекается; точечные файлы/каталоги — только при hidden.

    deadline (time.monotonic) — таймаут обхода (SEARCH_TIMEOUT): проверка
    на каждый каталог; по исчерпании ToolError — зависший os.walk на
    огромном дереве не должен вешать воркер харнеса (PROPOSALS.md п31,
    как SEARCH_TIMEOUT_MS у opencode)."""
    for dirpath, dirnames, filenames in os.walk(abs_root):
        if deadline is not None and time.monotonic() > deadline:
            raise ToolError(
                f'поиск превысил таймаут {SEARCH_TIMEOUT:g} с: дерево '
                f'каталогов слишком большое — сузь path или шаблон')
        dirnames[:] = sorted(n for n in dirnames
                             if n != '.git'
                             and (hidden or not n.startswith('.')))
        for name in sorted(filenames):
            if not hidden and name.startswith('.'):
                continue
            yield os.path.join(dirpath, name)


def _search_root(arguments, workdir):
    """Каталог поиска glob/grep: аргумент path (дефолт — workdir);
    любые пути по всей системе."""
    path_arg = arguments.get('path')
    root = _resolve(path_arg if path_arg not in (None, '') else '.',
                    workdir)
    if not os.path.exists(root):
        raise ToolError(f'File not found: {path_arg}')
    return root


def _rel_path(abs_path, base):
    """Путь результата glob/grep: относительный от base (base —
    workdir). Инцидент 2026-12-21 (п86): Windows ntpath.relpath при
    разных дисках бросает ValueError («path is on mount 'D:', start
    on mount 'C:'») — поиск репозитория на D: при workdir на C: падал
    для модели ошибкой инструмента; теперь кросс-дисковый результат —
    абсолютный путь (слэши как разделитель). POSIX: у posixpath.relpath
    нет концепции «mount» — относительный путь всегда, поведение не
    изменилось."""
    try:
        rel = os.path.relpath(abs_path, base)
    except ValueError:
        rel = abs_path
    return rel.replace(os.sep, '/')


def glob_files(arguments, workdir):
    """glob: поиск путей файлов по шаблону (семантика opencode glob):
    шаблон сопоставляется с относительным путём и с именем файла;
    результат — относительные пути, пометка усечения.

    Ранний отсев (п55.5; прецедент ToolSearch.bounded /
    Stream.take(limit+1) — opencode): обход прекращается при
    достижении лимита (+1 — признак усечения), всё дерево более
    не материализуется (раньше — list(_walk_files)); при усечении
    общее число неизвестно — пометка «showing first N» (трейд-офф
    opencode). Подмножество отсева сортируется (порядок обхода
    детерминирован: dirnames сортируются)."""
    pattern = str(arguments.get('pattern') or '').strip()
    if not pattern:
        raise ToolError('pattern: шаблон не задан')
    root = _search_root(arguments, workdir)
    hidden = bool(arguments.get('hidden'))
    limit = DEFAULT_SEARCH_LIMIT
    if arguments.get('limit') is not None:
        limit = _pos_int(arguments.get('limit'), 'limit')
    if os.path.isfile(root):
        candidates = [root]
    else:
        candidates = _walk_files(root, hidden,
                                 time.monotonic() + SEARCH_TIMEOUT)
    base = os.path.realpath(str(workdir or os.getcwd()))
    rels = []
    truncated = False
    for abs_path in candidates:
        rel = _rel_path(abs_path, base)
        name = abs_path.rsplit(os.sep, 1)[-1]
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern):
            rels.append(rel)
            if len(rels) > limit:
                truncated = True
                break
    rels = rels[:limit]
    rels.sort()
    if not rels:
        return '(no files matched the pattern)'
    result = '\n'.join(rels)
    if truncated:
        result += (f'\n(truncated: showing first {limit} files; '
                   'narrow the pattern or path)')
    return result


def _line_window(line, pos):
    """Окно длинной строки вокруг позиции совпадения (превью как у
    opencode): GREP_LINE_WIDTH символов с многоточиями по краям."""
    if len(line) <= GREP_LINE_WIDTH:
        return line
    start = max(0, pos - GREP_LINE_WIDTH // 2)
    end = min(len(line), start + GREP_LINE_WIDTH)
    start = max(0, end - GREP_LINE_WIDTH)
    prefix = '...' if start > 0 else ''
    suffix = '...' if end < len(line) else ''
    return prefix + line[start:end] + suffix


def _iter_text_lines(abs_path):
    """Построчное чтение файла (п55.5): ленивый итератор вместо
    f.read()+splitlines() — в памяти одна строка, а не весь файл
    (grep раньше читал каждый файл целиком через _read_text без
    потолка размера). Бинарный/нечитаемый — ToolError (вызов
    пропускает файл). Границы строк — универсальные переводы
    (\\r, \\n, \\r\\n); редкие Unicode-разделители splitlines()
    (\\x0b, \\u2028 и т.п.) границей больше не считаются — номера
    строк реальные."""
    try:
        with open(abs_path, 'r', encoding='utf-8') as f:
            for i, line in enumerate(f, 1):
                yield i, line.rstrip('\n')
    except UnicodeDecodeError as e:
        raise ToolError('файл не является текстом (бинарный)') from e
    except OSError as e:
        raise ToolError(f'не удалось прочитать файл: {e}') from e


def grep_files(arguments, workdir):
    """grep: поиск по содержимому файлов (семантика opencode grep):
    регулярное выражение или литерал; результат — строки
    «файл:строка:содержимое».

    Ранний отсев и ленивое чтение (п55.5): файлы читаются
    построчно (_iter_text_lines), дедлайн SEARCH_TIMEOUT
    проверяется на каждом файле; при достижении лимита обход
    прекращается (прецедент ToolSearch.bounded у opencode), общее
    число совпадений при усечении неизвестно — пометка «showing
    first N» (трейд-офф opencode). Совпадения файла буферизуются и
    фиксируются только при успехе: бинарный/нечитаемый файл
    по-прежнему пропускается ЦЕЛИКОМ (частичных совпадений не
    даёт — как раньше)."""
    pattern = arguments.get('pattern')
    if not isinstance(pattern, str) or not pattern:
        raise ToolError('pattern: регулярное выражение или текст не задан')
    literal = bool(arguments.get('literal'))
    case_sensitive = True
    if arguments.get('caseSensitive') is not None:
        case_sensitive = bool(arguments.get('caseSensitive'))
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        rx = re.compile(re.escape(pattern) if literal else pattern, flags)
    except re.error as e:
        raise ToolError(f'некорректное регулярное выражение: {e}') from e
    include = arguments.get('include')
    include = str(include).strip() if include else None
    root = _search_root(arguments, workdir)
    limit = DEFAULT_SEARCH_LIMIT
    if arguments.get('limit') is not None:
        limit = _pos_int(arguments.get('limit'), 'limit')
    base = os.path.realpath(str(workdir or os.getcwd()))
    deadline = time.monotonic() + SEARCH_TIMEOUT
    if os.path.isfile(root):
        candidates = [root]
    else:
        candidates = _walk_files(root, False, deadline)
    matches = []
    truncated = False
    for abs_path in candidates:
        if time.monotonic() > deadline:
            raise ToolError(
                f'поиск превысил таймаут {SEARCH_TIMEOUT:g} с: дерево '
                f'каталогов слишком большое — сузь path или шаблон')
        name = abs_path.rsplit(os.sep, 1)[-1]
        if include and not fnmatch.fnmatch(name, include):
            continue
        rel = _rel_path(abs_path, base)
        file_matches = []
        try:
            for i, line in _iter_text_lines(abs_path):
                m = rx.search(line)
                if m:
                    file_matches.append(
                        f'{rel}:{i}:{_line_window(line, m.start())}')
                    if len(matches) + len(file_matches) > limit:
                        truncated = True
                        break
        except ToolError:
            continue          # бинарный/нечитаемый — файл пропускается
        if truncated:
            break
        matches.extend(file_matches)
    if not matches:
        return '(no matches)'
    matches = matches[:limit]
    result = '\n'.join(matches)
    if truncated:
        result += (f'\n(truncated: showing first {limit} lines; '
                   'refine the pattern or path)')
    return result


def _shell_preview(output):
    """Вывод в лимитах — как есть; иначе весь вывод в временный файл
    + превью (потолки как у opencode tool-output: 2000 строк / 50 KB).
    Возврат: (текст для модели, путь к полному выводу или None)."""
    lines = output.splitlines()
    over = (len(lines) > MAX_READ_LINES
            or len(output.encode('utf-8')) > MAX_READ_BYTES)
    if not over:
        return output, None
    fd, path = tempfile.mkstemp(prefix='tgcli_shell_', suffix='.txt')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(output)
    except OSError as e:
        raise ToolError(f'не удалось сохранить полный вывод: {e}') from e
    preview = '\n'.join(lines[:SHELL_PREVIEW_LINES])
    note = (f'\n[truncated: showing {SHELL_PREVIEW_LINES} of '
            f'{len(lines)} lines; full output saved to {path}]')
    return preview + note, path


# Кодировки вывода shell (п44, 2026-12-18): Windows-команды отдают вывод
# в разных кодировках — встроенные команды cmd и PowerShell пишут OEM
# (cp866), standalone-exe и Python-дети — ANSI (cp1251; эмпирика
# 2026-12-18: shell_run демона ловил обе). Обе single-byte: декод
# «удачный», но кракозябры — простая цепочка фолбэков utf-8 → cpX не
# различает (декодируется всегда). Поэтому: (1) PYTHONIOENCODING=utf-8
# в окружении детей (shell_run) — Python начинает писать utf-8;
# (2) посрочное декодирование: utf-8 strict, иначе OEM/ANSI по
# правдоподобию — декод неверной CP даёт «подозрительные» символы
# (рамки/экзотическая кириллица/Latin-1), скоринг выбирает верный.
# Посрочно потому, что одна команда может смешивать производителей
# (echo в OEM + python в utf-8). Ограничение: очень короткие двусмысленные
# строки (2–3 символа, где обе CP дают обычные буквы — напр. «да»)
# разрешаются порядком кандидатов — OEM первым.

_WIN_CPS = None  # кэш (OEM, ANSI); заполняется при первом вызове


def _win_cps():
    """Системные кодовые страницы (OEM, ANSI) через GetOEMCP/GetACP
    (работают без подключённой консоли — эмпирика 2026-12-18);
    (None, None) — недоступны (тогда старое поведение декода)."""
    global _WIN_CPS
    if _WIN_CPS is None:
        cps = (None, None)
        try:
            k32 = ctypes.windll.kernel32
            cps = (k32.GetOEMCP(), k32.GetACP())
        except (OSError, AttributeError):
            pass
        _WIN_CPS = cps
    return _WIN_CPS


# Символы, нормальные в русском тексте, но вне базовой А-Яа-яЁё — не
# считаем подозрительными (кавычки/тире/№/nbsp/маркер)
_CP_OK_HIGH = frozenset((0xA0, 0xAB, 0xBB, 0x2013, 0x2014, 0x2018,
                         0x2019, 0x201C, 0x201D, 0x2022, 0x2026,
                         0x2116))


def _cp_garbage_score(s):
    """Число «подозрительных» символов строки — мера правдоподобия
    декода неверной CP (0 — чистый текст). Веса: рамки/блоки/геометрия
    (U+2500-U+25FF) — сильный сигнал (калибровка 2026-12-18: cp866
    декодирует ANSI байты как ╥╧╨…); экзотическая кириллица (вне
    базовой А-Яа-яЁё) — средний; Latin-1 и прочая Unicode — слабый."""
    bad = 0
    for ch in s:
        o = ord(ch)
        if o <= 0x7F:
            continue                       # ASCII — одинаков во всех CP
        elif 0x2500 <= o <= 0x25FF:
            bad += 3
        elif 0x400 <= o <= 0x52F:          # кириллический блок
            if (0x410 <= o <= 0x42F or 0x430 <= o <= 0x44F
                    or o in (0x401, 0x451)):
                continue                   # базовая русица
            bad += 2
        elif o in _CP_OK_HIGH:
            continue
        else:
            bad += 1                       # Latin-1 и прочая экзотика
    return bad


def _decode_shell_output(raw):
    """Декод вывода shell (п44): весь буфер как utf-8 strict (быстрый
    путь — utf-8-вывод не меняется); иначе посрочно — utf-8 strict,
    при промахе Windows CP (OEM/ANSI) по правдоподобию. На не-Windows —
    utf-8 с replace (изначальное поведение инструмента). Пустой ввод —
    пустая строка."""
    if not raw:
        return ''
    if sys.platform != 'win32':
        return raw.decode('utf-8', errors='replace')
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        pass
    oem, ansi = _win_cps()
    if oem is None:
        return raw.decode('utf-8', errors='replace')
    encs = []
    for cp in (oem, ansi):
        name = f'cp{cp}'
        if name not in encs:
            encs.append(name)
    out_lines = []
    for line in raw.split(b'\n'):
        try:
            out_lines.append(line.decode('utf-8'))
            continue
        except UnicodeDecodeError:
            pass
        best, best_score = None, None
        for enc in encs:
            try:
                s = line.decode(enc, errors='replace')
            except LookupError:            # неизвестная CP (напр. 65001)
                continue
            score = _cp_garbage_score(s)
            if best_score is None or score < best_score:
                best, best_score = s, score
        out_lines.append(best if best is not None
                         else line.decode('utf-8', errors='replace'))
    return '\n'.join(out_lines)


def _new_kill_job():
    """Создать Windows Job Object с флагом KILL_ON_JOB_CLOSE (хендл;
    None — недоступен; основной слой убийства — taskkill/killpg).
    На POSIX — None (группа процессов через start_new_session)."""
    if sys.platform != 'win32':
        return None
    try:
        k = ctypes.windll.kernel32
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        job = k.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOB_EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        k.SetInformationJobObject.restype = ctypes.c_int
        k.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        if not k.SetInformationJobObject(
                job, _JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info)):
            _close_job(job)
            return None
        return job
    except Exception:
        return None


def _close_job(handle):
    """Закрыть хендл job'а/процесса (best effort: ошибка не критична)."""
    try:
        ctypes.windll.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


def _assign_to_job(job, pid):
    """Поместить процесс в job (дочерние наследуют членство в job).
    False — отказ не критичен: фолбэк taskkill /T /F. Гонка: между
    CreateProcess и присвоением процесс мог успеть породить детей вне
    job — для shell-команд это микросекунды (дочка только стартует)."""
    try:
        k = ctypes.windll.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                  ctypes.c_uint32]
        # PROCESS_TERMINATE | PROCESS_SET_QUOTA
        h = k.OpenProcess(0x0001 | 0x0100, False, int(pid))
        if not h:
            return False
        try:
            k.AssignProcessToJobObject.restype = ctypes.c_int
            k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p,
                                                   ctypes.c_void_p]
            return bool(k.AssignProcessToJobObject(job, h))
        finally:
            _close_job(h)
    except Exception:
        return False


def _kill_tree(proc):
    """Убить дерево процессов по таймауту (основной слой): Windows —
    taskkill /T /F обходит связи родитель-потомок во время убийства
    (членство в job через cmd.exe не наследуется — эмпирика
    2026-12-18); POSIX — SIGKILL группе (start_new_session). Плюс
    proc.kill() прямого потомка на всякий случай."""
    if sys.platform == 'win32':
        try:
            subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                           capture_output=True, timeout=10,
                           creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


# Реестр живых shell/python-процессов (п50: жёсткое прерывание /stop).
# Воркер харнеса последователен — все живые процессы принадлежат
# активному ходу; демон убивает дерево по /stop (kill_live_procs),
# communicate разблокируется, ход прерывается на ближайшем чекпоинте.
_LIVE_LOCK = threading.Lock()
_LIVE_PROCS = []


def _live_register(proc):
    """Процесс в реестр живых (п50): до блокирующего communicate."""
    with _LIVE_LOCK:
        _LIVE_PROCS.append(proc)


def _live_unregister(proc):
    """Процесс из реестра (п50): после communicate (любой исход)."""
    with _LIVE_LOCK:
        try:
            _LIVE_PROCS.remove(proc)
        except ValueError:
            pass


def kill_live_procs():
    """Убить деревья всех живых shell/python-процессов (п50: /stop
    админа). Best effort: мёртвые процессы пропускаются; число
    убитых — в квитанцию демона. Возврат — число убитых."""
    with _LIVE_LOCK:
        procs = list(_LIVE_PROCS)
    killed = 0
    for p in procs:
        try:
            if p.poll() is None:
                _kill_tree(p)
                killed += 1
        except OSError:
            pass
    return killed


def shell_run(arguments, workdir, chat_id=None):
    """shell: выполнение команды в шелле платформы (п113: имя тула =
    имя шелла — Windows powershell / macOS zsh / Linux bash; запуск
    через argv; семантика opencode shell, v1 без фона): команда,
    рабочий каталог (любые пути),
    таймаут в секундах (дефолт 120, потолок 600); stdout+stderr
    объединены; в окружение — TGCLI_CHAT_ID и PYTHONIOENCODING=utf-8;
    вывод декодируется посрочно: utf-8, иначе системная CP (п44);
    аудит в client.log."""
    if not isinstance(arguments, dict):
        arguments = {}
    command = arguments.get('command')
    if not isinstance(command, str) or not command.strip():
        raise ToolError('command: команда не задана')
    cwd = os.path.realpath(str(workdir or os.getcwd()))
    if arguments.get('workdir') not in (None, ''):
        cwd = _resolve(arguments.get('workdir'), workdir)
    timeout = float(SHELL_DEFAULT_TIMEOUT)
    if arguments.get('timeout') is not None:
        try:
            timeout = float(arguments.get('timeout'))
        except (TypeError, ValueError):
            raise ToolError('timeout: ожидается число (секунды)')
        if timeout <= 0:
            raise ToolError('timeout: должно быть положительным числом')
        timeout = min(timeout, float(SHELL_MAX_TIMEOUT))
    env = os.environ.copy()
    if chat_id:
        env['TGCLI_CHAT_ID'] = str(chat_id)
    # п44: Python-дети в pipe по умолчанию пишут ANSI (cp1251) — модель
    # видит кракозябры; принуждаем utf-8 stdio детей (на POSIX и так
    # utf-8 — присваивание no-op)
    env['PYTHONIOENCODING'] = 'utf-8'
    log = get_logger()
    # Старт — до исполнения: висящая команда иначе невидима в диагностике
    # (результат логируется только по завершении; инцидент 2026-12-18:
    # воркер висел на serve 88 с — в логе ни следа)
    log.info('harness shell: старт чат=%s команда=%.200s cwd=%s таймаут=%gs',
             chat_id, command, cwd, timeout)
    # Убийство дерева по таймауту — два слоя (инцидент 2026-12-18:
    # демон-внук пережил убитый cmd.exe, communicate вечно ждал EOF —
    # воркер харнеса встал): taskkill/killpg (основной) + job-объект
    # (дополнительный; через cmd.exe членство не наследуется — см.
    # комментарий к константам выше)
    job = _new_kill_job()
    proc = None
    try:
        # п113: argv-запуск шелла платформы — команда уходит шеллу
        # одним аргументом, без промежуточного парсинга (класс бага с
        # экранированными кавычками — диагностика 2026-12-24)
        exe, flags, cmd_prefix = _shell_spawn()
        proc = subprocess.Popen([exe, *flags, cmd_prefix + command],
                                cwd=cwd, env=env,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                start_new_session=True,
                                creationflags=_NO_WINDOW)
        if job is not None:
            _assign_to_job(job, proc.pid)
        # п50: процесс в реестре живых — /stop убивает дерево немедленно
        _live_register(proc)
        try:
            out = proc.communicate(timeout=timeout)[0]
        except subprocess.TimeoutExpired:
            # Сначала taskkill/killpg (основной слой), затем закрытие
            # хендла job (дополнительный: прямые цепи)
            _kill_tree(proc)
            if job is not None:
                _close_job(job)
                job = None
            try:
                out = proc.communicate(timeout=SHELL_KILL_GRACE)[0]
            except subprocess.TimeoutExpired:
                out = b''
                log.warning('harness shell: чат=%s: вывод после убийства '
                            'не собран (трубку держит осиротевший процесс)',
                            chat_id)
            log.warning('harness shell: чат=%s таймаут %gs команда=%.200s',
                        chat_id, timeout, command)
            raise ToolError(f'команда не завершилась за {timeout:g} с; '
                            'процесс остановлен')
    except OSError as e:
        raise ToolError(f'не удалось запустить команду: {e}') from e
    finally:
        if proc is not None:
            _live_unregister(proc)   # п50: из реестра живых
        if job is not None:
            # Нормальное завершение: закрытие хендла job — процессы
            # job'а (прямые цепи) не переживают команду; осиротевшие
            # через cmd.exe возможны (см. комментарий к константам)
            _close_job(job)
    rc = proc.returncode
    output = _decode_shell_output(out or b'')
    shown, full_path = _shell_preview(output)
    log.info('harness shell: чат=%s команда=%.200s cwd=%s код=%s%s',
             chat_id, command, cwd, rc,
             f' вывод→{full_path}' if full_path else '')
    head = f'exit code: {rc}'
    body = shown if shown else '(no output)'
    return f'{head}\n{body}'


def python_run(arguments, workdir, chat_id=None):
    """python: прямое исполнение Python-кода без файла на диске (п74,
    тикет из чата с ботом, 2026-12-21): код передаётся интерпретатору
    через stdin (python -X utf8 -B -) — без экранирования, без лимита
    командной строки Windows, без __pycache__ (-B, решение 6A).
    stdin внутри скрипта пуст (EOF, решение 1A): данные зашивать в
    код или читать из файлов. Интерпретатор — sys.executable (питон
    демона: telethon и зависимости харнеса на месте, решение 3A).
    stdout и stderr объединены; формат результата как у shell
    (решение 2A): «exit code: N» + вывод; таймаут/убийство дерева/
    посрочный декод/усечение — machinery shell (SHELL_* константы,
    _kill_tree + job object, _decode_shell_output, _shell_preview).
    Права — как у shell, песочницы нет (решение 5A): скрипт может
    писать файлы и ходить в сеть. Код — UTF-8, лимит 256 KB (решение
    7B; одиночные суррогаты — ToolError). Аудит — client.log: старт и
    завершение с числом символов, sha256 и первыми 500 символами
    (решение 4A)."""
    if not isinstance(arguments, dict):
        arguments = {}
    code = arguments.get('code')
    if not isinstance(code, str) or not code:
        raise ToolError('python: код не задан')
    try:
        code_bytes = code.encode('utf-8')
    except UnicodeEncodeError as e:
        raise ToolError(f'python: некорректная кодировка (суррогаты): '
                        f'{e}') from e
    if len(code_bytes) > CODE_MAX_BYTES:
        raise ToolError(f'python: размер превышает лимит '
                        f'({CODE_MAX_BYTES // 1024} KB): '
                        f'{len(code_bytes)} байт')
    # Синтаксический пречек (п76): compile() до спавна процесса —
    # синтаксическая ошибка сразу ToolError с номером строки, без
    # запуска интерпретатора и траты таймаута. Runtime-ошибки (NameError
    # от забытого import sys во вложенном коде, инцидент 2026-12-21)
    # закрывает правило само-ревью в промпте.
    try:
        compile(code_bytes, '<python>', 'exec')
    except SyntaxError as e:
        raise ToolError(f'python: синтаксическая ошибка в строке '
                        f'{e.lineno}: {e.msg}') from e
    cwd = os.path.realpath(str(workdir or os.getcwd()))
    if arguments.get('workdir') not in (None, ''):
        cwd = _resolve(arguments.get('workdir'), workdir)
    timeout = float(SHELL_DEFAULT_TIMEOUT)
    if arguments.get('timeout') is not None:
        try:
            timeout = float(arguments.get('timeout'))
        except (TypeError, ValueError):
            raise ToolError('timeout: ожидается число (секунды)')
        if timeout <= 0:
            raise ToolError('timeout: должно быть положительным числом')
        timeout = min(timeout, float(SHELL_MAX_TIMEOUT))
    env = os.environ.copy()
    if chat_id:
        env['TGCLI_CHAT_ID'] = str(chat_id)
    # п44 (как у shell): принуждаем utf-8 stdio ребёнка; -X utf8 в
    # аргументах — дубль на всякий случай (изолированный режим не
    # включаем: cwd в sys.path нужен — импорт локальных модулей)
    env['PYTHONIOENCODING'] = 'utf-8'
    log = get_logger()
    sha = hashlib.sha256(code_bytes).hexdigest()[:12]
    flat = (code.replace('\r\n', '\n').replace('\r', '\n')
                .replace('\n', '\\n'))
    start_preview = flat[:CODE_PREVIEW_CHARS]
    if len(flat) > CODE_PREVIEW_CHARS:
        start_preview += '…'
    # Старт — до исполнения: висящий скрипт иначе невидим в
    # диагностике (как у shell, инцидент 2026-12-18)
    log.info('harness python: старт чат=%s код=%d симв. sha256=%s '
             'начало=%s cwd=%s таймаут=%gs',
             chat_id, len(code), sha, start_preview, cwd, timeout)
    # Убийство дерева по таймауту — два слоя как у shell: taskkill /T
    # /F (основной) + job object (дополнительный)
    job = _new_kill_job()
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, '-X', 'utf8', '-B', '-'],
                                cwd=cwd, env=env,
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                start_new_session=True,
                                creationflags=_NO_WINDOW)
        if job is not None:
            _assign_to_job(job, proc.pid)
        # п50: процесс в реестре живых — /stop убивает дерево немедленно
        _live_register(proc)
        try:
            out = proc.communicate(input=code_bytes, timeout=timeout)[0]
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            if job is not None:
                _close_job(job)
                job = None
            try:
                out = proc.communicate(timeout=SHELL_KILL_GRACE)[0]
            except subprocess.TimeoutExpired:
                out = b''
                log.warning('harness python: чат=%s: вывод после убийства '
                            'не собран (трубку держит осиротевший '
                            'процесс)', chat_id)
            log.warning('harness python: чат=%s таймаут %gs sha256=%s',
                        chat_id, timeout, sha)
            raise ToolError(f'код не завершился за {timeout:g} с; '
                            'процесс остановлен')
    except OSError as e:
        raise ToolError(f'не удалось запустить интерпретатор: {e}') from e
    finally:
        if proc is not None:
            _live_unregister(proc)   # п50: из реестра живых
        if job is not None:
            _close_job(job)
    rc = proc.returncode
    output = _decode_shell_output(out or b'')
    shown, full_path = _shell_preview(output)
    log.info('harness python: чат=%s sha256=%s (%d симв.) cwd=%s rc=%s%s',
             chat_id, sha, len(code), cwd, rc,
             f' вывод→{full_path}' if full_path else '')
    head = f'exit code: {rc}'
    body = shown if shown else '(no output)'
    return f'{head}\n{body}'


def snapshots_list(arguments, workdir, store=None):
    """snapshots: список зафиксированных снимков файла (п35): путь,
    id, имя исходника, время, размер. Без path — сводка хранилища
    (сколько файлов/снимков/байт)."""
    if store is None:
        raise ToolError('снимки недоступны: хранилище не подключено')
    path = arguments.get('path')
    if not path:
        store.cleanup()
        files = store._index
        total = sum(len(v) for v in files.values())
        return (f'file snapshots: {len(files)} file(s), {total} '
                f'snapshot(s), {store.total_size()} bytes '
                f'({store.root})')
    abs_path = _resolve(path, workdir)
    entries = store.list_snapshots(abs_path)
    if not entries:
        return (f'(no snapshots for {path}: файл не менялся через '
                'write/edit или снимки вытеснены)')
    lines = []
    for e in entries:
        when = time.strftime('%Y-%m-%d %H:%M:%S',
                             time.localtime(e.get('time', 0)))
        lines.append(f'{e["id"]}  {when}  {e.get("size", 0)} bytes  '
                     f'({e.get("name", "")})')
    return f'snapshots for {path}:\n' + '\n'.join(lines)


def revert_file(arguments, workdir, store=None):
    """revert: откат файла к снимку (по умолчанию — последний;
    path + опционально snapshot id). Перед перезаписью фиксируется
    текущая версия — «откатить откат» возможно (ревью фичи 35,
    решение владельца 2026-12-18). Путь вне хранилища/без снимков —
    ToolError."""
    if store is None:
        raise ToolError('снимки недоступны: хранилище не подключено')
    path = arguments.get('path')
    if not path:
        raise ToolError('path: путь к файлу не задан')
    abs_path = _resolve(path, workdir)
    # Цель отката определяется ДО фиксирования текущей версии:
    # иначе «последний» стал бы только что созданной записью
    entries = store.list_snapshots(abs_path)
    target = arguments.get('snapshot')
    if target:
        target = str(target)
        valid = any(e['id'] == target for e in entries)
    else:
        target = entries[-1]['id'] if entries else None
        valid = target is not None
    if valid and os.path.isfile(abs_path):
        store.snapshot(abs_path)
    ok, msg = store.revert(abs_path, target)
    if not ok:
        raise ToolError(msg)
    return f'Reverted: {abs_path} — {msg}'


# ---- веб-инструменты (п48 PROPOSALS.md) -------------------------------------
# webfetch / websearch — по образцу opencode (docs/tools «Web»): чтение
# страницы и поиск. Реализация — только стандартная библиотека
# (urllib + html.parser). Аудит — client.log (как shell). Ошибки —
# ToolError (текст уходит модели строкой «Ошибка инструмента: ...»).
# webfetch при сбое верификации сертификата достраивает цепочку через
# chain-движок Windows (system_chain, п48.1) и повторяет запрос.


class _HtmlToText(HTMLParser):
    """HTML → текст: теги снимаются, script/style/noscript/template
    вырезаются дословно, блочные теги — перевод строки, пробелы
    сворачиваются (суть webfetch — скормить модели текст, не разметку;
    сущности раскрываются convert_charrefs)."""

    _SKIP = frozenset({'script', 'style', 'noscript', 'template'})
    _BLOCK = frozenset({'p', 'div', 'li', 'ul', 'ol', 'tr', 'td', 'th',
                        'table', 'section', 'article', 'header', 'footer',
                        'nav', 'aside', 'main', 'h1', 'h2', 'h3', 'h4',
                        'h5', 'h6', 'blockquote', 'pre', 'br', 'hr'})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self._parts.append('\n')

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self._parts.append('\n')

    def handle_data(self, data):
        if not self._skip_depth:
            self._parts.append(data)

    def text(self):
        raw = ''.join(self._parts)
        lines = [re.sub(r'[ \t\r\f\v]+', ' ', ln).strip()
                 for ln in raw.splitlines()]
        return '\n'.join(ln for ln in lines if ln)


def _http_error_text(e):
    """Тело HTTPError (короткое) — для ToolError: у Tavily при лимите
    приходит инструкция текстом, её полезно показать модели."""
    try:
        body = e.read().decode('utf-8', 'replace')
    except (OSError, ValueError):
        return ''
    body = re.sub(r'\s+', ' ', body).strip()
    return body[:500]


class _RedirectRecorder(urllib.request.HTTPRedirectHandler):
    """Записывает URL редиректов: упавшая верификация может случиться
    на сайте-цели редиректа (другой CA — п48.1)."""

    def __init__(self):
        self.visited = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.visited.append(newurl)
        return super().redirect_request(req, fp, code, msg, headers,
                                        newurl)


def _open_with_chain_fix(url):
    """GET страницы с достройкой цепочки при сбое верификации
    (п48.1). Попытка 1 — стандартный контекст (urlopen); при
    SSLCertVerificationError — цепочка строится ОС (system_chain,
    только Windows), нелистовые сертификаты грузятся якорями в
    SSL-контекст, запрос повторяется через opener с записью
    редиректов (упасть можно и на цели редиректа — достраиваем и
    её). Потолок — 3 попытки, каждый хост достраивается один раз;
    без достройки — исходная ошибка. Бросает ToolError/HTTP-ошибки
    как раньше."""
    timeout = WEB_FETCH_TIMEOUT
    context = None
    recorder = None
    fixed = set()
    for _ in range(3):
        req = urllib.request.Request(
            url, headers={'User-Agent': WEB_FETCH_USER_AGENT,
                          'Accept': '*/*'})
        try:
            if context is None:
                # попытка 1: стандартный путь (urlopen)
                with urllib.request.urlopen(req, timeout=timeout) \
                        as resp:
                    return (resp.headers.get('Content-Type') or '',
                            resp.read(WEB_FETCH_MAX_BYTES + 1))
            opener = urllib.request.build_opener(
                recorder,
                urllib.request.HTTPSHandler(context=context))
            with opener.open(req, timeout=timeout) as resp:
                return (resp.headers.get('Content-Type') or '',
                        resp.read(WEB_FETCH_MAX_BYTES + 1))
        except urllib.error.HTTPError as e:
            detail = _http_error_text(e)
            raise ToolError(f'HTTP {e.code} {e.reason}'
                            + (f': {detail}' if detail else
                               ' — страница не получена')) from e
        except urllib.error.URLError as e:
            reason = e.reason
            if not isinstance(reason, ssl.SSLCertVerificationError):
                raise ToolError(f'сетевая ошибка: {reason}') from e
            # сбой верификации — достроить цепочку упавшего сайта
            failed_url = (recorder.visited[-1]
                          if recorder is not None and recorder.visited
                          else url)
            host = urllib.parse.urlsplit(failed_url).hostname
            if host and host not in fixed:
                ders = system_chain.anchors_for_host(host)
                if ders:
                    fixed.add(host)
                    if context is None:
                        context = ssl.create_default_context()
                    for der in ders:
                        try:
                            context.load_verify_locations(cadata=der)
                        except ssl.SSLError:
                            pass    # якорь не загрузился — повтор
                                    # покажет причину
                    get_logger().info(
                        'harness webfetch: цепочка достроена хост=%s '
                        'якорей=%d', host, len(ders))
                    recorder = _RedirectRecorder()
                    continue
            raise ToolError(f'не удалось проверить сертификат сайта: '
                            f'{reason}') from e
        except OSError as e:      # таймаут socket и прочее
            raise ToolError(f'не удалось получить страницу: {e}') from e
    raise ToolError('не удалось проверить сертификат сайта')


def web_fetch(arguments, fetch_max_chars=WEB_FETCH_DEFAULT_CHARS,
              chat_id=None):
    """webfetch: страница по URL как текст (п48). Только http/https;
    User-Agent; таймаут WEB_FETCH_TIMEOUT; чтение до
    WEB_FETCH_MAX_BYTES; HTML — текст (script/style вырезаны);
    усечение до fetch_max_chars символов с пометкой. Бинарный контент
    (картинки/архивы/видео) — ToolError. При сбое верификации
    сертификата цепочка достраивается ОС (п48.1). Аудит — client.log."""
    if not isinstance(arguments, dict):
        arguments = {}
    url = str(arguments.get('url') or '').strip()
    if not url:
        raise ToolError('url: URL не задан')
    if not url.lower().startswith(('http://', 'https://')):
        raise ToolError('url: схемы http/https не поддерживаются')
    log = get_logger()
    # Старт — до запроса: висящий запрос виден в диагностике (как shell)
    log.info('harness webfetch: старт чат=%s url=%.300s', chat_id, url)
    ctype, data = _open_with_chain_fix(url)
    ctype = ctype.lower()
    # Только текстовый контент: image/*, audio/*, application/
    # octet-stream и т.п. — отклоняем (бинарь модели не нужен)
    text_like = (not ctype
                 or ctype.startswith(('text/', 'application/json',
                                      'application/xml',
                                      'application/xhtml',
                                      'application/javascript'))
                 or 'xml' in ctype)
    if not text_like:
        raise ToolError(f'контент не текстовый ({ctype}) — webfetch '
                        'читает только текст')
    raw = data.decode('utf-8', errors='replace')
    head = raw[:500].lower()
    if 'html' in ctype or head.lstrip().startswith(('<!doctype html',
                                                    '<html')):
        parser = _HtmlToText()
        parser.feed(raw)
        parser.close()
        raw = parser.text()
    if fetch_max_chars and len(raw) > fetch_max_chars:
        raw = (raw[:fetch_max_chars]
               + f'\n...(truncated: показаны первые {fetch_max_chars} '
                 'символов текста страницы)')
    log.info('harness webfetch: чат=%s url=%.300s символов=%d',
             chat_id, url, len(raw))
    return raw or '(страница пуста — после вырезания разметки текста нет)'


def _tavily_search(query, max_results, api_key):
    """Адаптер Tavily (п48): POST https://api.tavily.com/search.
    Без ключа — keyless-режим (заголовок X-Tavily-Access-Mode:
    keyless; бесплатно с рейт-лимитом); с ключом — Authorization:
    Bearer (ключ имеет приоритет — docs.tavily.com/documentation/
    keyless). Результаты нормализуются в {title, url, snippet}."""
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    else:
        headers['X-Tavily-Access-Mode'] = 'keyless'
    body = json.dumps({'query': query,
                       'max_results': max_results}).encode('utf-8')
    req = urllib.request.Request(WEB_SEARCH_URL, data=body,
                                 headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=WEB_SEARCH_TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        detail = _http_error_text(e)
        raise ToolError(f'Tavily: HTTP {e.code} {e.reason}'
                        + (f': {detail}' if detail else '')) from e
    except urllib.error.URLError as e:
        raise ToolError(f'Tavily: сетевая ошибка: {e.reason}') from e
    except OSError as e:
        raise ToolError(f'Tavily: не удалось выполнить запрос: {e}') from e
    except ValueError as e:
        raise ToolError('Tavily: ответ не JSON') from e
    if not isinstance(data, dict):
        raise ToolError('Tavily: неожиданный формат ответа')
    results = []
    for r in data.get('results') or []:
        if not isinstance(r, dict):
            continue
        results.append({
            'title': str(r.get('title') or ''),
            'url': str(r.get('url') or ''),
            'snippet': str(r.get('content') or '')[:WEB_SEARCH_SNIPPET_LIMIT],
        })
    return results


# Реестр провайдеров (конфиг harness.websearch_provider): новый
# провайдер — функция (query, max_results, api_key) → [{title, url,
# snippet}] и запись здесь (п48: Exa/Perplexity — позже без переделки)
_WEBSEARCH_PROVIDERS = {'tavily': _tavily_search}


def web_search(arguments, provider=None, api_key=None, chat_id=None):
    """websearch: поиск в интернете (п48). Провайдер — конфиг
    harness.websearch_provider (дефолт tavily); без ключа — keyless.
    Результат — JSON {query, provider, count, results:[{title, url,
    snippet}]}. Дневной потолок — на стороне демона (_harness_tool).
    Аудит — client.log."""
    if not isinstance(arguments, dict):
        arguments = {}
    query = str(arguments.get('query') or '').strip()
    if not query:
        raise ToolError('query: поисковый запрос не задан')
    max_results = WEB_SEARCH_DEFAULT_RESULTS
    if arguments.get('max_results') is not None:
        max_results = _pos_int(arguments.get('max_results'), 'max_results')
        max_results = min(max_results, WEB_SEARCH_MAX_RESULTS)
    prov = str(provider or '').strip().lower() or 'tavily'
    fn = _WEBSEARCH_PROVIDERS.get(prov)
    if fn is None:
        raise ToolError(f'неизвестный провайдер websearch: {prov} '
                        '(доступны: ' + ', '.join(sorted(_WEBSEARCH_PROVIDERS))
                        + ')')
    log = get_logger()
    log.info('harness websearch: старт чат=%s провайдер=%s запрос=%.200s',
             chat_id, prov, query)
    results = fn(query, max_results, api_key)
    log.info('harness websearch: чат=%s провайдер=%s запрос=%.200s '
             'результатов=%d', chat_id, prov, query, len(results))
    return json.dumps({'query': query, 'provider': prov,
                       'count': len(results), 'results': results},
                      ensure_ascii=False)


def web_execute(name, arguments, provider=None, api_key=None,
                fetch_max_chars=WEB_FETCH_DEFAULT_CHARS, chat_id=None):
    """Диспетч веб-инструмента по имени (п48): webfetch / websearch.
    Вызывается из agentd._harness_tool (параметры — из конфига
    демона). Неизвестное имя — ToolError."""
    key = str(name or '')
    if key == 'webfetch':
        return web_fetch(arguments, fetch_max_chars=fetch_max_chars,
                         chat_id=chat_id)
    if key == 'websearch':
        return web_search(arguments, provider=provider, api_key=api_key,
                          chat_id=chat_id)
    raise ToolError(f'неизвестный веб-инструмент: {name!r}')


def cd_workdir(arguments, workdir, chat_id=None):
    """cd (п56): смена рабочей директории сессии. Аргумент path —
    новый workdir (относительный разрешается от текущего, абсолютный —
    как есть); папка должна существовать. Квитанция: {ok, workdir}.
    Вызывается из agentd._harness_tool, который подставляет новый
    workdir в сессию и возвращает результат модели."""
    args = arguments if isinstance(arguments, dict) else {}
    path = args.get('path')
    if path in (None, ''):
        raise ToolError('path: путь не задан')
    new_wd = _resolve(path, workdir)
    if not os.path.isdir(new_wd):
        raise ToolError(f'каталог не существует: {new_wd}')
    log = get_logger()
    log.info('harness cd: чат=%s workdir %s -> %s', chat_id, workdir, new_wd)
    return json.dumps({'ok': True, 'workdir': new_wd}, ensure_ascii=False)


def execute(name, arguments, workdir, chat_id=None,
            read_line_limit=0, store=None, diff_context=None,
            diff_enabled=True):
    """Диспетч файлового инструмента по имени; неизвестное имя —
    ToolError. chat_id — shell и python;
    read_line_limit — только для read (конфиг harness.read_line_limit);
    store — хранилище снимков (write/edit/snapshots/revert, п35);
    diff_context/diff_enabled — только для edit (п33, конфиг
    harness.edit_diff*)."""
    key = str(name or '')
    if key == shell_tool_name() or key == 'shell':
        # п113: шелл-тул платформы + совместимый алиас 'shell'
        return shell_run(arguments, workdir, chat_id=chat_id)
    fn = {'read': read_file, 'write': write_file, 'edit': edit_file,
          'glob': glob_files, 'grep': grep_files,
          'python': python_run,
          'snapshots': snapshots_list,
          'revert': revert_file, 'cd': cd_workdir,
          'view_image': view_image_file}.get(key)
    if fn is None:
        raise ToolError(f'неизвестный файловый инструмент: {name!r}')
    if key == 'python':
        return fn(arguments, workdir, chat_id=chat_id)
    args = arguments if isinstance(arguments, dict) else {}
    if key == 'cd':
        return fn(args, workdir, chat_id=chat_id)
    if key == 'read':
        return fn(args, workdir, line_limit=read_line_limit)
    if key == 'edit':
        return fn(args, workdir, store=store, diff_context=diff_context,
                  diff_enabled=diff_enabled)
    if key in ('write', 'snapshots', 'revert'):
        return fn(args, workdir, store=store)
    return fn(args, workdir)

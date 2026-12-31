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
пишутся в журнал logs.jsonl (аудит).

П82.4 (2026-12-25, v1.48.227): дословный перенос — процессная механика
и шелл/python-тулзы в harness_proc.py, веб-инструменты в harness_web.py,
общий минимум (ToolError/_pos_int/_resolve) в harness_kernel.py; имена
реэкспортируются отсюда, старые импорты работают как прежде.
"""
import base64
import difflib
import fnmatch
import json
import os
import re
import time

from . import file_snapshots
from . import system_chain
from .harness_kernel import (MAX_READ_BYTES, MAX_READ_LINES, ToolError,
                             _pos_int, _resolve)
from .harness_proc import (CODE_MAX_BYTES, CODE_PREVIEW_CHARS,
                           SHELL_DEFAULT_TIMEOUT, SHELL_KILL_GRACE,
                           SHELL_MAX_TIMEOUT, SHELL_PREVIEW_LINES,
                           _assign_to_job, _close_job, _cp_garbage_score,
                           _decode_shell_output, _kill_tree,
                           _live_register, _live_unregister, _LIVE_LOCK,
                           _LIVE_PROCS, _new_kill_job, _NO_WINDOW,
                           _PS_KNOWN_PATHS, _PS_UTF8_PREFIX,
                           _resolve_ps_spawn, _run_env, _shell_preview,
                           _shell_spawn, _SHELL_SPAWN_CACHE, _win_cps,
                           kill_live_procs, prime_shell, python_run,
                           shell_run, shell_tool_name)
from .harness_web import (WEB_FETCH_DEFAULT_CHARS, WEB_FETCH_MAX_BYTES,
                          WEB_FETCH_TIMEOUT, WEB_FETCH_USER_AGENT,
                          WEB_SEARCH_DEFAULT_RESULTS,
                          WEB_SEARCH_MAX_RESULTS,
                          WEB_SEARCH_SNIPPET_LIMIT, WEB_SEARCH_TIMEOUT,
                          WEB_SEARCH_URL, WEB_TOOL_NAMES, _addr_is_public,
                          _check_url_ssrf, _HtmlToText, _http_error_text,
                          _open_with_chain_fix, _RedirectRecorder,
                          _resolve_host_addrs, _SsrfBlocked,
                          _tavily_search, _WEBSEARCH_PROVIDERS,
                          WebOpts, web_execute, web_fetch, web_search)
from .logging_setup import get_logger

# __all__ — список ре-экспорта (фасад): эти имена
# импортируются потребителями из данного модуля (тесты, mcp, agentd_*);
# внутри модуля не используются — unused-import закрыт
# списком (best practice ре-экспорта).
# Собственное API модуля в список не входит.
__all__ = [
     'CODE_MAX_BYTES', 'CODE_PREVIEW_CHARS', 'SHELL_DEFAULT_TIMEOUT', 'SHELL_KILL_GRACE', 'SHELL_MAX_TIMEOUT',
     'SHELL_PREVIEW_LINES', 'WEB_FETCH_DEFAULT_CHARS', 'WEB_FETCH_MAX_BYTES', 'WEB_FETCH_TIMEOUT',
     'WEB_FETCH_USER_AGENT', 'WEB_SEARCH_DEFAULT_RESULTS', 'WEB_SEARCH_MAX_RESULTS',
     'WEB_SEARCH_SNIPPET_LIMIT', 'WEB_SEARCH_TIMEOUT', 'WEB_SEARCH_URL', 'WEB_TOOL_NAMES', 'WebOpts',
     '_HtmlToText', '_LIVE_LOCK', '_LIVE_PROCS', '_NO_WINDOW', '_PS_KNOWN_PATHS', '_PS_UTF8_PREFIX',
     '_RedirectRecorder', '_SHELL_SPAWN_CACHE', '_SsrfBlocked', '_WEBSEARCH_PROVIDERS', '_addr_is_public',
     '_assign_to_job', '_check_url_ssrf', '_close_job', '_cp_garbage_score', '_decode_shell_output',
     '_http_error_text', '_kill_tree', '_live_register', '_live_unregister', '_new_kill_job',
     '_open_with_chain_fix', '_resolve_host_addrs', '_resolve_ps_spawn', '_run_env', '_shell_preview', '_shell_spawn',
     '_tavily_search', '_win_cps', 'file_snapshots', 'kill_live_procs', 'prime_shell', 'system_chain',
     'web_execute', 'web_fetch', 'web_search',
]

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


def _read_text(abs_path):
    """Файл как текст (utf-8; переводы строк сохраняются дословно);
    бинарный — ToolError."""
    try:
        with open(abs_path, 'r', encoding='utf-8', newline='') as file:
            return file.read()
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
    path = _resolve(raw, workdir)
    if not os.path.isfile(path):
        raise ToolError(f'файл не найден: {raw}')
    try:
        with open(path, 'rb') as file:
            data = file.read(VIEW_IMAGE_MAX_BYTES + 1)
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
    name = os.path.basename(path)
    return {'image': {'name': name, 'mime': mime,
                      'url': f'data:{mime};base64,{base64.b64encode(data).decode("ascii")}'},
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
        line_bytes = len(line.encode('utf-8')) + 1     # +1 — перевод строки
        if out and size + line_bytes > MAX_READ_BYTES:
            break
        out.append(line)
        size += line_bytes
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
        name + ('/' if os.path.isdir(os.path.join(abs_dir, name)) else ''),
        line_limit) for name in page]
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
        with open(abs_path, 'w', encoding='utf-8', newline='') as file:
            file.write(content)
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


def _apply_edit_variants(content, old, new, replace_all):
    """Подстановка oldString→newString в content с учётом CRLF-варианта
    (перенос дословный из edit_file): сначала точное совпадение, для
    CRLF-файла — вариант с адаптированными переводами строк;
    возвращает (updated, count)."""
    variants = [(old, new)]
    if '\r\n' in content:

        def _adapt(text):
            return text.replace('\r\n', '\n').replace('\n', '\r\n')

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
        return content.replace(old_v, new_v), count
    return content.replace(old_v, new_v, 1), 1


def _edit_write(abs_path, updated):
    """Запись отредактированного файла (перенос дословный из
    edit_file, п156 R0914)."""
    try:
        with open(abs_path, 'w', encoding='utf-8', newline='') as file:
            file.write(updated)
    except OSError as e:
        raise ToolError(f'не удалось записать файл: {e}') from e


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
    if not os.path.exists(abs_path):
        raise ToolError(f'File not found: {path}')
    content = _read_text(abs_path)
    updated, count = _apply_edit_variants(
        content, old, new, bool(arguments.get('replaceAll')))
    snap_id = None
    if store is not None:
        snap_id = store.snapshot(abs_path)
    _edit_write(abs_path, updated)
    result = f'Edited: {abs_path}'
    result += f' ({count} replacements)' if count > 1 else ''
    if snap_id:
        result += f' (snapshot {snap_id})'
    if diff_enabled:
        diff = _edit_diff(content, updated,
                          context=(EDIT_DIFF_CONTEXT
                                   if diff_context is None
                                   else diff_context))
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
        dirnames[:] = sorted(name for name in dirnames
                             if name != '.git'
                             and (hidden or not name.startswith('.')))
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
    file.read()+splitlines() — в памяти одна строка, а не весь файл
    (grep раньше читал каждый файл целиком через _read_text без
    потолка размера). Бинарный/нечитаемый — ToolError (вызов
    пропускает файл). Границы строк — универсальные переводы
    (\\r, \\n, \\r\\n); редкие Unicode-разделители splitlines()
    (\\x0b, \\u2028 и т.п.) границей больше не считаются — номера
    строк реальные."""
    try:
        with open(abs_path, 'r', encoding='utf-8') as file:
            for i, line in enumerate(file, 1):
                yield i, line.rstrip('\n')
    except UnicodeDecodeError as e:
        raise ToolError('файл не является текстом (бинарный)') from e
    except OSError as e:
        raise ToolError(f'не удалось прочитать файл: {e}') from e


def _grep_collect(rx, root, base, include, limit):
    """Обход файлов со сбором совпадений grep (перенос дословный из
    grep_files): ранний отсев по include, ленивое построчное чтение,
    дедлайн на каждый файл; совпадения файла буферизуются и фиксируются
    только при успехе (бинарный/нечитаемый файл пропускается ЦЕЛИКОМ).
    Возвращает (matches, truncated)."""
    deadline = time.monotonic() + SEARCH_TIMEOUT
    matches = []
    truncated = False
    # один файл или обход дерева с дедлайном (п156 R0914: candidates —
    # инлайн, одноиспользуемая)
    for abs_path in ([root] if os.path.isfile(root)
                     else _walk_files(root, False, deadline)):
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
                match = rx.search(line)
                if match:
                    file_matches.append(
                        f'{rel}:{i}:{_line_window(line, match.start())}')
                    if len(matches) + len(file_matches) > limit:
                        truncated = True
                        break
        except ToolError:
            continue          # бинарный/нечитаемый — файл пропускается
        if truncated:
            break
        matches.extend(file_matches)
    return matches, truncated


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
    matches, truncated = _grep_collect(rx, root, base, include, limit)
    if not matches:
        return '(no matches)'
    matches = matches[:limit]
    result = '\n'.join(matches)
    if truncated:
        result += (f'\n(truncated: showing first {limit} lines; '
                   'refine the pattern or path)')
    return result


def snapshots_list(arguments, workdir, store=None):
    """snapshots: список зафиксированных снимков файла (п35): путь,
    id, имя исходника, время, размер. Без path — сводка хранилища
    (сколько файлов/снимков/байт)."""
    if store is None:
        raise ToolError('снимки недоступны: хранилище не подключено')
    path = arguments.get('path')
    if not path:
        store.cleanup()
        st = store.stats()    # публичный аксессор (хвост п55.6)
        return (f"file snapshots: {st['files']} file(s), "
                f"{st['snapshots']} snapshot(s), {st['bytes']} bytes "
                f"({store.root})")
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


class ExecOpts:
    """Опции выполнения для диспетча execute (п155 R0917): chat_id —
    shell и python (аудит, п113), read_line_limit — только для read
    (конфиг harness.read_line_limit), store — хранилище снимков
    (write/edit/snapshots/revert, п35), diff_context/diff_enabled —
    только для edit (п33, конфиг harness.edit_diff*)."""

    def __init__(self, chat_id=None, read_line_limit=0, store=None,
                 diff_context=None, diff_enabled=True):
        self.chat_id = chat_id
        self.read_line_limit = read_line_limit
        self.store = store
        self.diff_context = diff_context
        self.diff_enabled = diff_enabled


def execute(name, arguments, workdir, opts=None):
    """Диспетч файлового инструмента по имени; неизвестное имя —
    ToolError. Хвост опций — холдер ExecOpts (п155 R0917): chat_id
    (shell/python), read_line_limit (read), store (снимки),
    diff_context/diff_enabled (edit)."""
    opts = opts or ExecOpts()
    key = str(name or '')
    if key == shell_tool_name() or key == 'shell':
        # п113: шелл-тул платформы + совместимый алиас 'shell'
        return shell_run(arguments, workdir, chat_id=opts.chat_id)
    fn = {'read': read_file, 'write': write_file, 'edit': edit_file,
          'glob': glob_files, 'grep': grep_files,
          'python': python_run,
          'snapshots': snapshots_list,
          'revert': revert_file, 'cd': cd_workdir,
          'view_image': view_image_file}.get(key)
    if fn is None:
        raise ToolError(f'неизвестный файловый инструмент: {name!r}')
    args = arguments if isinstance(arguments, dict) else {}
    # Сигнатура вызова на тул: (объект аргументов, доп. kwargs) —
    # таблица вместо цепочки if (п153 R0911); python принимает
    # arguments как есть (строка кода), прочие — args (dict)
    spec = {
        'python': (arguments, {'chat_id': opts.chat_id}),
        'cd': (args, {'chat_id': opts.chat_id}),
        'read': (args, {'line_limit': opts.read_line_limit}),
        'edit': (args, {'store': opts.store,
                        'diff_context': opts.diff_context,
                        'diff_enabled': opts.diff_enabled}),
        'write': (args, {'store': opts.store}),
        'snapshots': (args, {'store': opts.store}),
        'revert': (args, {'store': opts.store}),
    }
    passed, extra = spec.get(key, (args, {}))
    return fn(passed, workdir, **extra)

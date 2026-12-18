# -*- coding: utf-8 -*-
"""Файловые инструменты харнеса (фазы 10–12): read / write / edit /
glob / grep / shell.

По образцу opencode (HARNESS.md, «Файловые инструменты и оболочка»,
дополнение 2): те же входы и лимиты — read: номера строк, offset/limit
с потолком 2000 строк / 50 KB, листинг каталога; write: создание /
перезапись с авто-созданием родительских каталогов; edit: точное
совпадение, уникальность без replaceAll, replaceAll — замена всех
вхождений, учёт CRLF; glob/grep: поиск путей и содержимого (дефолт
лимита 100, пометка усечения как у opencode); shell: команда в
системном шелле с таймаутом (дефолт 120 с, потолок 600 с), вывод
сверх лимита — весь в временный файл + превью. Реализация — только
стандартная библиотека Python (os.walk + fnmatch/re + subprocess
вместо ripgrep и шелл-рантайма opencode).

Пути — по всей системе (решение владельца 2026-12-18, confinement
снят): относительные разрешаются от рабочего каталога (harness.workdir
— база удобства и корень поиска по умолчанию), абсолютные — любые.
Строки успеха — английские (модельные, как у opencode); ошибки —
русские (единый конвейер «Ошибка инструмента»). Shell-операции
пишутся в журнал client.log (аудит).
"""
import fnmatch
import os
import re
import subprocess
import tempfile

from .logging_setup import get_logger

# Потолки страницы read — как MAX_READ_LINES / MAX_READ_BYTES у
# opencode (packages/core/src/tool/read-filesystem.ts)
MAX_READ_LINES = 2000
MAX_READ_BYTES = 50 * 1024

# Дефолтный лимит поиска glob/grep — как DEFAULT_SEARCH_LIMIT у
# opencode (packages/core/src/filesystem.ts)
DEFAULT_SEARCH_LIMIT = 100

# Длинная строка в результатах grep: окно вокруг первого совпадения
# (у opencode — превью строки); остальное отбрасываем
GREP_LINE_WIDTH = 300

# shell (фаза 12): таймауты и лимиты вывода — семантика opencode
# (DEFAULT_TIMEOUT_MS — 2 минуты, MAX_TIMEOUT_MS — 10 минут;
# tool-output: 2000 строк / 50 KB — те же потолки, что у read)
SHELL_DEFAULT_TIMEOUT = 120
SHELL_MAX_TIMEOUT = 600
SHELL_PREVIEW_LINES = 500

# Имена файловых инструментов (как у opencode)
TOOL_NAMES = frozenset({'read', 'write', 'edit', 'glob', 'grep', 'shell'})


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


def _read_file(abs_path, offset, limit):
    """Текстовый файл с номерами строк «<line>: <content>»; страница
    ограничена offset/limit и бюджетом байтов (MAX_READ_BYTES)."""
    lines = _read_text(abs_path).splitlines()
    total = len(lines)
    if offset - 1 >= total:
        return (f'(empty range: file has {total} line(s), '
                f'offset {offset} is out of range)')
    end = min(offset - 1 + limit, total)
    out = []
    size = 0
    for i in range(offset - 1, end):
        line = f'{i + 1}: {lines[i]}'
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


def _read_dir(abs_dir, offset, limit):
    """Листинг каталога: по записи в строке (подкаталоги с «/» на
    хвосте); страница ограничена offset/limit."""
    try:
        entries = sorted(os.listdir(abs_dir))
    except OSError as e:
        raise ToolError(f'не удалось прочитать каталог: {e}') from e
    total = len(entries)
    page = entries[offset - 1: offset - 1 + limit]
    if not page:
        return (f'(empty range: directory has {total} entries, '
                f'offset {offset} is out of range)')
    lines = [n + ('/' if os.path.isdir(os.path.join(abs_dir, n)) else '')
             for n in page]
    result = '\n'.join(lines)
    if offset - 1 + len(page) < total:
        result += (f'\n(truncated: showing entries {offset}..'
                   f'{offset + len(page) - 1} of {total}; '
                   f'use offset to continue)')
    return result


def read_file(arguments, workdir):
    """read: файл или каталог (семантика opencode read)."""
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
        return _read_dir(abs_path, offset, limit)
    return _read_file(abs_path, offset, limit)


def write_file(arguments, workdir):
    """write: создание/перезапись (родительские каталоги создаются
    автоматически; семантика opencode write)."""
    path = arguments.get('path')
    abs_path = _resolve(path, workdir)
    content = arguments.get('content')
    if not isinstance(content, str):
        raise ToolError('content: ожидается строка')
    existed = os.path.exists(abs_path)
    try:
        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(abs_path, 'w', encoding='utf-8', newline='') as f:
            f.write(content)
    except OSError as e:
        raise ToolError(f'не удалось записать файл: {e}') from e
    word = 'Wrote' if existed else 'Created'
    return f'{word} file successfully: {abs_path}'


def edit_file(arguments, workdir):
    """edit: точная замена строки (семантика opencode edit): без
    replaceAll требуется уникальность совпадения; для CRLF-файла
    oldString/newString пробуются как есть и с адаптированными
    переводами строк."""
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
    if count > 1 and not replace_all:
        raise ToolError(f'oldString найден {count} раз(а): требуется '
                        'ровно одно совпадение (или replaceAll=true)')
    if replace_all:
        updated = content.replace(old_v, new_v)
        n = count
    else:
        updated = content.replace(old_v, new_v, 1)
        n = 1
    try:
        with open(abs_path, 'w', encoding='utf-8', newline='') as f:
            f.write(updated)
    except OSError as e:
        raise ToolError(f'не удалось записать файл: {e}') from e
    tail = f' ({n} replacements)' if n > 1 else ''
    return f'Edited: {abs_path}{tail}'


def _walk_files(abs_root, hidden):
    """Обход каталога: абсолютные пути файлов отсортированно; каталог
    .git отсекается; точечные файлы/каталоги — только при hidden."""
    for dirpath, dirnames, filenames in os.walk(abs_root):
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


def glob_files(arguments, workdir):
    """glob: поиск путей файлов по шаблону (семантика opencode glob):
    шаблон сопоставляется с относительным путём и с именем файла;
    результат — относительные пути, пометка усечения."""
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
        candidates = list(_walk_files(root, hidden))
    base = os.path.realpath(str(workdir or os.getcwd()))
    rels = []
    for abs_path in candidates:
        rel = os.path.relpath(abs_path, base).replace(os.sep, '/')
        name = abs_path.rsplit(os.sep, 1)[-1]
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern):
            rels.append(rel)
    rels.sort()
    if not rels:
        return '(no files matched the pattern)'
    result = '\n'.join(rels[:limit])
    if len(rels) > limit:
        result += (f'\n(truncated: showing {limit} of {len(rels)} files; '
                   'narrow the pattern)')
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


def grep_files(arguments, workdir):
    """grep: поиск по содержимому файлов (семантика opencode grep):
    регулярное выражение или литерал; результат — строки
    «файл:строка:содержимое»."""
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
    if os.path.isfile(root):
        candidates = [root]
    else:
        candidates = list(_walk_files(root, False))
    matches = []
    total = 0
    for abs_path in candidates:
        name = abs_path.rsplit(os.sep, 1)[-1]
        if include and not fnmatch.fnmatch(name, include):
            continue
        try:
            text = _read_text(abs_path)
        except ToolError:
            continue          # бинарный/нечитаемый — пропускаем
        rel = os.path.relpath(abs_path, base).replace(os.sep, '/')
        for i, line in enumerate(text.splitlines(), 1):
            m = rx.search(line)
            if m:
                total += 1
                if len(matches) < limit:
                    matches.append(f'{rel}:{i}:{_line_window(line, m.start())}')
    if not total:
        return '(no matches)'
    result = '\n'.join(matches)
    if total > limit:
        result += (f'\n(truncated: showing {limit} of {total} lines; '
                   'refine the pattern)')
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


def shell_run(arguments, workdir, chat_id=None, shell_exe=None):
    """shell: выполнение команды в системном шелле (семантика opencode
    shell, v1 без фона): команда, рабочий каталог (любые пути),
    таймаут в секундах (дефолт 120, потолок 600); stdout+stderr
    объединены; в окружение — TGCLI_CHAT_ID; аудит в client.log."""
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
    log = get_logger()
    # Старт — до исполнения: висящая команда иначе невидима в диагностике
    # (результат логируется только по завершении; инцидент 2026-12-18:
    # воркер висел на serve 88 с — в логе ни следа)
    log.info('harness shell: старт чат=%s команда=%.200s cwd=%s таймаут=%gs',
             chat_id, command, cwd, timeout)
    try:
        if shell_exe:
            # Override шелла (harness.shell): POSIX-стиль «-c» — для
            # bash/git bash; по умолчанию — системный шелл Windows
            proc = subprocess.run([str(shell_exe), '-c', command],
                                  cwd=cwd, env=env, timeout=timeout,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT)
        else:
            proc = subprocess.run(command, shell=True, cwd=cwd, env=env,
                                  timeout=timeout,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        log.warning('harness shell: чат=%s таймаут %gs команда=%.200s',
                    chat_id, timeout, command)
        raise ToolError(f'команда не завершилась за {timeout:g} с; '
                        'процесс остановлен')
    except OSError as e:
        raise ToolError(f'не удалось запустить команду: {e}') from e
    rc = proc.returncode
    output = (proc.stdout or b'').decode('utf-8', errors='replace')
    shown, full_path = _shell_preview(output)
    log.info('harness shell: чат=%s команда=%.200s cwd=%s код=%s%s',
             chat_id, command, cwd, rc,
             f' вывод→{full_path}' if full_path else '')
    head = f'exit code: {rc}'
    body = shown if shown else '(no output)'
    return f'{head}\n{body}'


def execute(name, arguments, workdir, chat_id=None, shell_exe=None):
    """Диспетч файлового инструмента по имени; неизвестное имя —
    ToolError. chat_id/shell_exe — только для shell."""
    key = str(name or '')
    fn = {'read': read_file, 'write': write_file, 'edit': edit_file,
          'glob': glob_files, 'grep': grep_files,
          'shell': shell_run}.get(key)
    if fn is None:
        raise ToolError(f'неизвестный файловый инструмент: {name!r}')
    if key == 'shell':
        return fn(arguments, workdir, chat_id=chat_id, shell_exe=shell_exe)
    return fn(arguments if isinstance(arguments, dict) else {}, workdir)

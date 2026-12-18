# -*- coding: utf-8 -*-
"""Файловые инструменты харнеса (фаза 10): read / write / edit.

По образцу opencode (HARNESS.md, «Файловые инструменты и оболочка»,
дополнение 2): те же входы и лимиты — read: номера строк, offset/limit
с потолком 2000 строк / 50 KB, листинг каталога; write: создание /
перезапись с авто-созданием родительских каталогов; edit: точное
совпадение, уникальность без replaceAll, replaceAll — замена всех
вхождений, учёт CRLF. Реализация — только стандартная библиотека
Python (без ripgrep и прочих зависимостей).

Пути ограничены рабочим каталогом (harness.workdir): относительные
разрешаются от workdir, абсолютные вне workdir — ошибка. Строки
успеха — английские (модельные, как у opencode); ошибки — русские
(единый конвейер «Ошибка инструмента»).
"""
import os

# Потолки страницы read — как MAX_READ_LINES / MAX_READ_BYTES у
# opencode (packages/core/src/tool/read-filesystem.ts)
MAX_READ_LINES = 2000
MAX_READ_BYTES = 50 * 1024

# Имена файловых инструментов (как у opencode)
TOOL_NAMES = frozenset({'read', 'write', 'edit'})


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
    """Путь -> абсолютный путь внутри workdir (realpath: защита от
    «..»-трассировки). Вне workdir — ToolError."""
    s = str(path_str or '').strip()
    if not s:
        raise ToolError('path: путь не задан')
    base = os.path.realpath(str(workdir or os.getcwd()))
    p = s if os.path.isabs(s) else os.path.join(base, s)
    r = os.path.realpath(p)
    if r != base and not r.startswith(base + os.sep):
        raise ToolError(f'путь вне рабочего каталога: {s}')
    return r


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


def execute(name, arguments, workdir):
    """Диспетч файлового инструмента по имени; неизвестное имя —
    ToolError."""
    fn = {'read': read_file, 'write': write_file,
          'edit': edit_file}.get(str(name or ''))
    if fn is None:
        raise ToolError(f'неизвестный файловый инструмент: {name!r}')
    return fn(arguments if isinstance(arguments, dict) else {}, workdir)

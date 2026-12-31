# -*- coding: utf-8 -*-
"""Процессная механика и шелл/python-тулзы харнеса (п82.4, 2026-12-25,
дословный перенос из harness_tools): выбор шелла платформы (п113/п114:
shell_tool_name, prime_shell), превью вывода и посрочное декодирование,
убийство дерева процессов (taskkill/killpg + job objects), реестр живых
процессов, shell_run/python_run. Зависит от harness_kernel (ToolError,
_resolve) однонаправленно; harness_tools реэкспортирует имена — старые
импорты работают как прежде."""

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading

from .harness_kernel import (MAX_READ_BYTES, MAX_READ_LINES, ToolError,
                             _resolve)
from .logging_setup import get_logger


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
        pwsh = next((candidate for candidate in _PS_KNOWN_PATHS if os.path.exists(candidate)),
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


def _shell_argv(command):
    """argv для Popen: шелл платформы + команда одним аргументом
    (п113: без промежуточного парсинга — класс бага с экранированными
    кавычками, диагностика 2026-12-24). Перенос дословный из
    shell_run (п156 R0914)."""
    exe, flags, cmd_prefix = _shell_spawn()
    return [exe, *flags, cmd_prefix + command]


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
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as file:
            file.write(output)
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
    global _WIN_CPS  # pylint: disable=global-statement (ленивый кеш кодовых страниц)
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


def _cp_garbage_score(text):
    """Число «подозрительных» символов строки — мера правдоподобия
    декода неверной CP (0 — чистый текст). Веса: рамки/блоки/геометрия
    (U+2500-U+25FF) — сильный сигнал (калибровка 2026-12-18: cp866
    декодирует ANSI байты как ╥╧╨…); экзотическая кириллица (вне
    базовой А-Яа-яЁё) — средний; Latin-1 и прочая Unicode — слабый."""
    bad = 0
    for ch in text:
        o = ord(ch)
        if o <= 0x7F:
            continue                       # ASCII — одинаков во всех CP
        if 0x2500 <= o <= 0x25FF:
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
                text = line.decode(enc, errors='replace')
            except LookupError:            # неизвестная CP (напр. 65001)
                continue
            score = _cp_garbage_score(text)
            if best_score is None or score < best_score:
                best, best_score = text, score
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
        # pylint: disable=possibly-used-before-assignment  # _JOB_* — win32-гейт модуля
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
        handle = k.OpenProcess(0x0001 | 0x0100, False, int(pid))
        if not handle:
            return False
        try:
            k.AssignProcessToJobObject.restype = ctypes.c_int
            k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p,
                                                   ctypes.c_void_p]
            return bool(k.AssignProcessToJobObject(job, handle))
        finally:
            _close_job(handle)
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
                           capture_output=True, check=False, timeout=10,
                           creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            # POSIX-сигналы: win32-ветка выше делает это недостижимым
            os.killpg(proc.pid, signal.SIGKILL)  # pylint: disable=no-member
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
    for proc in procs:
        try:
            if proc.poll() is None:
                _kill_tree(proc)
                killed += 1
        except OSError:
            pass
    return killed


def _parse_shell_timeout(arguments):
    """timeout из arguments (перенос дословный из shell_run/python_run):
    дефолт SHELL_DEFAULT_TIMEOUT, потолок SHELL_MAX_TIMEOUT;
    не-число/не-положительное — ToolError."""
    timeout = float(SHELL_DEFAULT_TIMEOUT)
    if arguments.get('timeout') is not None:
        try:
            timeout = float(arguments.get('timeout'))
        except (TypeError, ValueError):
            raise ToolError('timeout: ожидается число (секунды)') from None
        if timeout <= 0:
            raise ToolError('timeout: должно быть положительным числом')
        timeout = min(timeout, float(SHELL_MAX_TIMEOUT))
    return timeout


def _run_env(chat_id):
    """Окружение ребёнка (shell/python общий): TGCLI_CHAT_ID (если чат),
    PYTHONIOENCODING=utf-8, NO_COLOR=1. Перенос дословный из
    shell_run/python_run.
    п44: Python-дети в pipe по умолчанию пишут ANSI
    (cp1251) — модель видит кракозябры; принуждаем utf-8 stdio детей
    (на POSIX и так utf-8 — присваивание no-op).
    п160: NO_COLOR — pwsh 7.x и другие дети, уважающие NO_COLOR
    (rg, git-delta), перестают рендерить ANSI в pipe: escape-коды —
    токен-налог модели и накопление в истории сессии (диагностика
    2026-12-28: ~15 последовательностей на вывод netstat); фолбэк
    powershell.exe 5.1 ANSI в pipe и так не рисует — переменная
    для него безвредна."""
    env = os.environ.copy()
    if chat_id:
        env['TGCLI_CHAT_ID'] = str(chat_id)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['NO_COLOR'] = '1'
    return env


def _run_result(proc, out):
    """Хвост исполнения (shell/python общий): код возврата, посрочный
    декод, усечение, формат «exit code: N» + вывод. Перенос дословный
    из shell_run/python_run. Возврат (текст, код возврата, путь
    полного вывода или None)."""
    rc = proc.returncode
    output = _decode_shell_output(out or b'')
    shown, full_path = _shell_preview(output)
    head = f'exit code: {rc}'
    body = shown if shown else '(no output)'
    return f'{head}\n{body}', rc, full_path


def shell_run(arguments, workdir, chat_id=None):
    """shell: выполнение команды в шелле платформы (п113: имя тула =
    имя шелла — Windows powershell / macOS zsh / Linux bash; запуск
    через argv; семантика opencode shell, v1 без фона): команда,
    рабочий каталог (любые пути),
    таймаут в секундах (дефолт 120, потолок 600); stdout+stderr
    объединены; в окружение — TGCLI_CHAT_ID и PYTHONIOENCODING=utf-8;
    вывод декодируется посрочно: utf-8, иначе системная CP (п44);
    аудит в logs.jsonl."""
    if not isinstance(arguments, dict):
        arguments = {}
    command = arguments.get('command')
    if not isinstance(command, str) or not command.strip():
        raise ToolError('command: команда не задана')
    cwd = os.path.realpath(str(workdir or os.getcwd()))
    if arguments.get('workdir') not in (None, ''):
        cwd = _resolve(arguments.get('workdir'), workdir)
    timeout = _parse_shell_timeout(arguments)
    env = _run_env(chat_id)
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
        # п113: argv-запуск шелла платформы — _shell_argv (перенос
        # дословный: команда уходит шеллу одним аргументом, без
        # промежуточного парсинга)
        # ручной жизненный цикл: communicate+таймаут, kill-tree, job,
        # finally — «with» закрыл бы процесс преждевременно
        proc = subprocess.Popen(_shell_argv(command),  # pylint: disable=consider-using-with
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
                            'процесс остановлен') from None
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
    text, rc, full_path = _run_result(proc, out)
    log.info('harness shell: чат=%s команда=%.200s cwd=%s код=%s%s',
             chat_id, command, cwd, rc,
             f' вывод→{full_path}' if full_path else '')
    return text


def _python_code_bytes(arguments):
    """code → (code, code_bytes) с валидацией (перенос дословный из
    python_run): непустой, без суррогатов, в лимите; синтаксический
    пречек (п76): compile() до спавна процесса — синтаксическая
    ошибка сразу ToolError с номером строки, без запуска
    интерпретатора и траты таймаута. Runtime-ошибки (NameError от
    забытого import sys во вложенном коде, инцидент 2026-12-21)
    закрывает правило само-ревью в промпте."""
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
    try:
        compile(code_bytes, '<python>', 'exec')
    except SyntaxError as e:
        raise ToolError(f'python: синтаксическая ошибка в строке '
                        f'{e.lineno}: {e.msg}') from e
    return code, code_bytes


def _code_preview(code):
    """Первые CODE_PREVIEW_CHARS символов кода для аудита (однострочное
    представление, «…» при усечении). Перенос дословный из python_run
    (п156 R0914)."""
    flat = (code.replace('\r\n', '\n').replace('\r', '\n')
                .replace('\n', '\\n'))
    preview = flat[:CODE_PREVIEW_CHARS]
    if len(flat) > CODE_PREVIEW_CHARS:
        preview += '…'
    return preview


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
    7B; одиночные суррогаты — ToolError). Аудит — logs.jsonl: старт и
    завершение с числом символов, sha256 и первыми 500 символами
    (решение 4A)."""
    if not isinstance(arguments, dict):
        arguments = {}
    code, code_bytes = _python_code_bytes(arguments)
    cwd = os.path.realpath(str(workdir or os.getcwd()))
    if arguments.get('workdir') not in (None, ''):
        cwd = _resolve(arguments.get('workdir'), workdir)
    timeout = _parse_shell_timeout(arguments)
    sha = hashlib.sha256(code_bytes).hexdigest()[:12]
    # Старт — до исполнения: висящий скрипт иначе невидим в
    # диагностике (как у shell, инцидент 2026-12-18); превью кода —
    # _code_preview (перенос дословный)
    get_logger().info('harness python: старт чат=%s код=%d симв. sha256=%s '
                      'начало=%s cwd=%s таймаут=%gs',
                      chat_id, len(code), sha, _code_preview(code),
                      cwd, timeout)
    # Убийство дерева по таймауту — два слоя как у shell: taskkill /T
    # /F (основной) + job object (дополнительный)
    job = _new_kill_job()
    proc = None
    try:
        # ручной жизненный цикл (см. shell): «with» сломал бы таймаут/kill;
        # п44 (как у shell): _run_env; -X utf8 в аргументах спавна —
        # дубль на всякий случай (изолированный режим не включаем:
        # cwd в sys.path нужен — импорт локальных модулей)
        proc = subprocess.Popen([sys.executable, '-X', 'utf8', '-B', '-'],  # pylint: disable=consider-using-with
                                cwd=cwd, env=_run_env(chat_id),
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
                get_logger().warning(
                    'harness python: чат=%s: вывод после убийства '
                    'не собран (трубку держит осиротевший '
                    'процесс)', chat_id)
            get_logger().warning('harness python: чат=%s таймаут %gs sha256=%s',
                                 chat_id, timeout, sha)
            raise ToolError(f'код не завершился за {timeout:g} с; '
                            'процесс остановлен') from None
    except OSError as e:
        raise ToolError(f'не удалось запустить интерпретатор: {e}') from e
    finally:
        if proc is not None:
            _live_unregister(proc)   # п50: из реестра живых
        if job is not None:
            _close_job(job)
    text, rc, full_path = _run_result(proc, out)
    get_logger().info(
        'harness python: чат=%s sha256=%s (%d симв.) cwd=%s rc=%s%s',
        chat_id, sha, len(code), cwd, rc,
        f' вывод→{full_path}' if full_path else '')
    return text

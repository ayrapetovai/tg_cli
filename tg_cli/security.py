"""Проверка и ужесточение прав на чувствительные файлы и папки.

Чувствительное: каталог конфигурации (~/.tg_cli или путь из --config),
сам конфиг (config.jsonc — п122; раньше config.json), history.txt,
сессия user-режима
(user.session* — ключи MTProto), файл сессий харнеса (harness.session*
— история диалогов), файл истории чата (chat_history* — аудит
сообщений), schedule.json (задания планировщика) и models/ (голос/TTS)
(п103 уровень 0, п. а; решение владельца 2026-12-23).

POSIX (Linux/macOS):
    каталог должен быть 0700, файлы — 0600 (только владелец); проверяются
    биты группы и «всех»; исправление — chmod. Новые папки/файлы создаются
    сразу с приватными правами.

Windows:
    проверяется DACL на «рискованных» субъектов с каким-либо доступом:
    Everyone («Все»), Users («Пользователи»), Guests, Authenticated Users,
    INTERACTIVE, LOCAL, ANONYMOUS, пакеты приложений; исправление — icacls:
    явные права только текущему пользователю и SYSTEM, снятие наследования.

Сценарий на старте (cli.main): если права расширены — клиент показывает
проблему и спрашивает; согласие → исправляет и продолжает, отказ →
завершается. Без терминала (pipe/скрипты) при обнаруженной проблеме
сразу выходит с подсказкой для ручного исправления.
"""

import ctypes
import os
import stat
import struct
import subprocess
import sys
from pathlib import Path

# Запуск whoami/icacls без консольного окна (Windows): демон detached
# (своей консоли нет), console-app ребёнок без CREATE_NO_WINDOW
# всплывает окном на мгновение (тот же класс, что harness_tools.
# _NO_WINDOW — фикс 2026-12-21). На POSIX getattr даёт 0 — no-op.
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# --- POSIX: какие биты Mode считаем «лишними» ---------------------------------
DIR_MODE = 0o700    # только владелец: rwx
FILE_MODE = 0o600   # только владелец: rw

DEFAULT_HISTORY = Path.home() / '.tg_cli' / 'history.txt'


def excess_bits(mode, is_dir):
    """Биты прав сверх привилегий владельца (для чистого теста)."""
    want = DIR_MODE if is_dir else FILE_MODE
    return mode & 0o7777 & ~want


def _check_posix(path):
    try:
        st = os.stat(path)
    except OSError as e:
        return [f'{path}: не удалось проверить права ({e})']
    mode = st.st_mode
    is_dir = stat.S_ISDIR(mode)
    extra = excess_bits(mode, is_dir)
    if extra:
        kind = 'папка' if is_dir else 'файл'
        want = oct(DIR_MODE if is_dir else FILE_MODE)[2:]
        return [f'{path}: {kind} mode {oct(mode & 0o7777)[2:]} — '
                f'чтение/запись для группы и всех (нужно {want})']
    return []


def _fix_posix(path):
    path_obj = Path(path)
    os.chmod(path, DIR_MODE if path_obj.is_dir() else FILE_MODE)


# --- Windows: проверка DACL через ctypes ----------------------------------------
_SYNCHRONIZE = 0x00100000  # единственный бит, который не даёт читать/писать


def _sid(revision, authority, *subauthors):
    """Собрать байты SID для сравнения с ACE (identifier authority — 6 байт)."""
    subs = b''.join(struct.pack('<I', subauth) for subauth in subauthors)
    return (bytes([revision, len(subauthors)])
            + authority.to_bytes(6, 'big') + subs)


def _sid_str(sid):
    """SID-байты → строка 'S-rev-auth-sub1-sub2...' (для синтаксиса *SID)."""
    revision, count = sid[0], sid[1]
    authority = int.from_bytes(sid[2:8], 'big')
    subs = [int.from_bytes(sid[8 + 4 * i:12 + 4 * i], 'little')
            for i in range(count)]
    return f'S-{revision}-{authority}-{"-".join(map(str, subs))}'


# Рискованные субъекты: «Все», группы и сервисные учётки с широким доступом
RISKY_SIDS = {
    _sid(1, 1, 0):         'Everyone («Все»)',          # S-1-1-0
    _sid(1, 5, 32, 545):   'BUILTIN\\Users («Пользователи»)',  # S-1-5-32-545
    _sid(1, 5, 32, 546):   'BUILTIN\\Guests («Гости»)',        # S-1-5-32-546
    _sid(1, 5, 11):        'Authenticated Users',       # S-1-5-11
    _sid(1, 5, 4):         'INTERACTIVE',               # S-1-5-4
    _sid(1, 5, 3):         'LOCAL',                     # S-1-5-3
    _sid(1, 5, 7):         'ANONYMOUS LOGON',           # S-1-5-7
    _sid(1, 15, 2, 1):     'ALL APPLICATION PACKAGES',  # S-1-15-2-1
    _sid(1, 15, 3, 1):     'ALL RESTRICTED APP PACKAGES',  # S-1-15-3-1
}


def _mask_is_dangerous(mask):
    """Access mask опасен, если есть хоть какой-то бит кроме SYNCHRONIZE."""
    return bool(mask & ~_SYNCHRONIZE)


class _ACL_HEADER(ctypes.Structure):
    _fields_ = [('AclRevision', ctypes.c_ubyte), ('Sbz1', ctypes.c_ubyte),
                ('AclSize', ctypes.c_ushort), ('AceCount', ctypes.c_ushort),
                ('Sbz2', ctypes.c_ushort)]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [('AceType', ctypes.c_ubyte), ('AceFlags', ctypes.c_ubyte),
                ('AceSize', ctypes.c_ushort)]


ACCESS_ALLOWED_ACE = 0


def _ace_problems(path, base, acl_size, ace_count):
    """Обход ACE дакла: рискованные SID с опасной маской → список
    проблем. Перенос дословный из _check_windows (п156 R0914)."""
    problems = []
    offset = base + ctypes.sizeof(_ACL_HEADER)
    end = base + acl_size
    for _ in range(ace_count):
        if offset >= end:
            break
        hdr = ctypes.cast(offset, ctypes.POINTER(_ACE_HEADER)).contents
        ace_size = hdr.AceSize
        if ace_size < 8:
            break
        if hdr.AceType == ACCESS_ALLOWED_ACE:
            mask = ctypes.cast(offset + 4,
                               ctypes.POINTER(ctypes.c_uint)).contents.value
            sid = ctypes.string_at(offset + 8, ace_size - 8)
            who = RISKY_SIDS.get(sid)
            if who and _mask_is_dangerous(mask):
                problems.append(
                    f'{path}: у "{who}" есть доступ на чтение/запись')
        offset += ace_size
    return problems


def _check_windows(path):
    try:
        advapi32 = ctypes.windll.advapi32
        kernel32 = ctypes.windll.kernel32

        get_info = advapi32.GetNamedSecurityInfoW
        get_info.restype = ctypes.c_ulong
        get_info.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                             ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_void_p)]

        sd = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION=4
        err = get_info(str(path), 1, 4, None, None,
                       ctypes.byref(dacl), None, ctypes.byref(sd))
        if err != 0:
            return [f'{path}: не удалось прочитать ACL (код {err})']

        try:
            if not dacl.value:
                # NULL DACL = полный доступ для всех
                return [f'{path}: отсутствует DACL — полный доступ для всех']
            base = dacl.value
            acl = ctypes.cast(base, ctypes.POINTER(_ACL_HEADER)).contents
            problems = _ace_problems(path, base, acl.AclSize,
                                     acl.AceCount)
        finally:
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_ulong
            kernel32.LocalFree(sd)  # DACL живёт внутри security descriptor
        return problems
    except Exception as e:  # нестандартная ОС/сбой ctypes — не роняем клиент
        return [f'{path}: проверка ACL невозможна ({type(e).__name__}: {e})']


def _current_user():
    """Учётка текущего пользователя ('DOMAIN\\user') для icacls."""
    # env-переменные уже Unicode — без проблем с кодировкой имени
    user = os.environ.get('USERNAME', '').strip()
    domain = os.environ.get('USERDOMAIN', '').strip()
    if user:
        return f'{domain}\\{user}' if domain else user
    try:  # запасной путь: whoami
        out = subprocess.check_output(['whoami'], stderr=subprocess.DEVNULL,
                                      creationflags=_NO_WINDOW)
        return out.decode('mbcs', 'replace').strip()
    except Exception:
        return ''


def _run_icacls(args, required=True):
    """Запустить icacls; при required=False ошибки игнорируются."""
    try:
        subprocess.run(args, check=True, capture_output=True,
                       creationflags=_NO_WINDOW)
    except subprocess.CalledProcessError as e:
        if not required:
            return False
        detail = (e.stderr or b'').decode('mbcs', 'replace').strip()
        raise RuntimeError(f'icacls: {detail or e}') from None
    except OSError as e:
        if not required:
            return False
        raise RuntimeError(f'icacls: {e}') from None
    return True


def _fix_windows(path):
    """Приватный DACL: явные права только владельцу и SYSTEM.

    Порядок важен: сначала выдаём явные права (иначе DACL может опустеть),
    потом снимаем наследование, потом сносим явные «рискованные» ACE
    (шаг best-effort: для отсутствующих SID icacls возвращает код 1332).
    Для каталогов права выдаются с флагами (OI)(CI) — иначе новые файлы
    внутри не унаследуют приватный ACL.
    """
    user = _current_user()
    if not user:
        raise RuntimeError('не удалось определить текущего пользователя')
    path_str = str(path)
    flags = '(OI)(CI)' if Path(path).is_dir() else ''
    # SYSTEM по SID — независимо от языка ОС («SYSTEM»/«СИСТЕМА»)
    _run_icacls(['icacls', path_str, '/grant:r',
                 f'{user}:{flags}F', f'*S-1-5-18:{flags}F'])
    _run_icacls(['icacls', path_str, '/inheritance:r'])
    for sid in sorted(RISKY_SIDS):
        _run_icacls(['icacls', path_str, '/remove', '*' + _sid_str(sid)],
                    required=False)


# --- единый интерфейс -------------------------------------------------------------
def check_permissions(path):
    """Список проблем с правами (пустой список = всё приватно)."""
    if os.name == 'nt':
        return _check_windows(path)
    return _check_posix(path)


def fix_permissions(path):
    """Выставить приватные права: каталог 0700 / файл 0600 (POSIX),
    на Windows — только владелец + SYSTEM (icacls)."""
    if os.name == 'nt':
        _fix_windows(path)
    else:
        _fix_posix(path)


def harden_file(path):
    """Ужесточить права свежего файла при создании (best effort).

    На POSIX — chmod 0600 сразу; на Windows файл наследует ACL каталога,
    а каталог приватизируется при создании или чинится аудитом на старте.
    """
    if os.name == 'posix':
        try:
            os.chmod(path, FILE_MODE)
        except OSError:
            pass


def harden_dir(path):
    """Ужесточить права свежего каталога при создании (best effort).

    Только POSIX: chmod 0700. Существующие каталоги на Windows не трогает
    (их проверяет аудит на старте — с вопросом пользователя).
    """
    if os.name == 'posix':
        try:
            os.chmod(path, DIR_MODE)
        except OSError:
            pass


def create_private_dir(path):
    """Создать каталог (с родителями) сразу с приватными правами.

    Новые каталоги закрываются немедленно: POSIX — chmod 0700; Windows —
    icacls (наследование снимается, права только владельцу и SYSTEM).
    Уже существующие каталоги не трогаются — их проверит аудит на старте.
    """
    dir_path = Path(path)
    missing = []
    q = dir_path
    while True:
        try:
            q.stat()
            break
        except OSError:
            missing.append(q)
            parent = q.parent
            if parent == q:
                break
            q = parent
    dir_path.mkdir(parents=True, exist_ok=True)
    for d in reversed(missing):  # сверху вниз
        if os.name == 'nt':
            try:
                _fix_windows(d)
            except (RuntimeError, OSError):
                pass  # поймает аудит на следующем запуске
        else:
            try:
                d.chmod(DIR_MODE)
            except OSError:
                pass
    return dir_path


def harden_new_db(path, fresh):
    """Созданный сейчас файл SQLite — приватные права на каталог и
    файл (best effort: OSError — пропуск; защита не роняет запись).
    Прецедент: хранилища рядом с конфигом (chat_history, harness.session,
    runtime.db); fresh вычисляется ДО соединения (sqlite3.connect
    файл создаёт)."""
    if not fresh:
        return
    try:
        create_private_dir(os.path.dirname(path))
        harden_file(path)
    except OSError:
        pass


# --- аудит на старте ----------------------------------------------------------------
def sensitive_targets(config):
    """Существующие чувствительные пути: каталог конфига + файлы."""
    targets = []
    base = Path(config.path).parent
    if base.exists():
        targets.append(base)
        cfg = Path(config.path)
        if cfg.exists():
            targets.append(cfg)
        try:
            targets.extend(sorted(base.glob('user.session*')))
            targets.extend(sorted(base.glob('harness.session*')))
            targets.extend(sorted(base.glob('chat_history*')))
            # п103 уровень 0, п. а (решение владельца 2026-12-23):
            # schedule.json (задания планировщика) и models/ (голос/TTS)
            # — тоже чувствительные цели защиты
            targets.extend(sorted(base.glob('schedule.json*')))
            models_dir = base / 'models'
            if models_dir.is_dir():
                targets.append(models_dir)
            # Кастомный файл сессий (harness.session_path): glob по
            # имени файла накрывает и sidecar'ы SQLite (-wal/-shm/
            # -journal); дефолт в каталоге конфига уже покрыт
            # предыдущим glob'ом — не дублируем
            sp = getattr(config, 'harness_session_path', None)
            if sp:
                sp_path = Path(sp)
                if not (sp_path.parent == base
                        and sp_path.name.startswith('harness.session')):
                    if sp_path.parent.exists():
                        targets.extend(
                            sorted(sp_path.parent.glob(sp_path.name + '*')))
            # Кастомный файл истории чата (chat_history_path) — та же
            # логика (sidecar'ы SQLite накрываются glob'ом)
            cp = getattr(config, 'harness_chat_history_path', None)
            if cp:
                cp_path = Path(cp)
                if not (cp_path.parent == base
                        and cp_path.name.startswith('chat_history')):
                    if cp_path.parent.exists():
                        targets.extend(
                            sorted(cp_path.parent.glob(cp_path.name + '*')))
        except OSError:
            pass
    hist = DEFAULT_HISTORY
    if hist.exists():
        targets.append(hist)
        if hist.parent.exists() and hist.parent not in targets:
            targets.append(hist.parent)
    return targets


def _manual_hint():
    if os.name == 'nt':
        return ('icacls <папка> /grant:r "<вы>:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" '
                'и затем icacls <папка> /inheritance:r')
    return 'chmod 700 <папка> && chmod 600 <файлы>'


def audit_permissions(config, ui, prompt=input):
    """Проверить права; при проблеме спросить: да → исправить, нет → выход.

    Возвращает True, если можно продолжать работу.
    """
    targets = sensitive_targets(config)
    problems = []
    for target in targets:
        problems.extend(check_permissions(target))
    if not problems:
        return True

    ui.warn('Чувствительные файлы/папки имеют слишком широкий доступ:')
    for problem in problems:
        ui.print('  • ' + problem)
    hint = _manual_hint()

    if not sys.stdin.isatty():
        ui.error('Нет терминала для запроса — завершаю работу (безопасность). '
                 f'Почините права вручную: {hint}')
        return False
    try:
        answer = (prompt('Исправить права доступа? [y/n]: ') or '').strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ''
    if answer in ('y', 'yes', 'д', 'да'):
        try:
            for target in targets:
                fix_permissions(target)
        except Exception as e:
            ui.error(f'Не удалось исправить права: {e}')
            return False
        # контроль: после исправления проблем быть не должно
        left = []
        for target in targets:
            left.extend(check_permissions(target))
        if left:
            ui.error('Права исправить не удалось, остаются проблемы:')
            for problem in left:
                ui.print('  • ' + problem)
            ui.error(f'Почините вручную: {hint}')
            return False
        ui.success('Права исправлены: доступ только у владельца.')
        return True
    ui.error('Права не исправлены — завершаю работу (безопасность). '
             f'Чтобы починить вручную: {hint}')
    return False

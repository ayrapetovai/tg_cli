#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Установщик tg-cli: uninstall (удаление runtime-файлов
каталога конфига и __pycache__ репозитория).

Кластер uninstall вынесен из installer.py дословно (п152,
C0302 — размер модуля). Публичный do_uninstall ре-экспортируется
из installer.py (использует main и тесты).

Запуск: python installer.py uninstall [--config-dir PATH]
[--dry-run] [--yes]
"""
import os
import shutil
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from tg_cli import __version__, agentd, security  # noqa: E402  # pylint: disable=wrong-import-position
from tg_cli.commands import CommandError  # noqa: E402  # pylint: disable=wrong-import-position
from tg_cli.config import Config  # pylint: disable=wrong-import-position



# Runtime-файлы/каталоги в каталоге конфига — удаляются при uninstall
# (ничто из этого не под контролем версий; каталог репозитория не трогаем)
# chat_history.db* — история чатов + sidecar'ы -wal/-shm (фикс
# 2026-12-21: не покрывалась — после uninstall оставалась полная
# история чатов); mcp-config.jsonc* и легаси harness.mcp.json* —
# кэш отложенных тулов MCP (фикс 2026-12-21: не покрывалась — кэш
# оставался на диске; п124 2026-12-26: переименование в
# mcp-config.jsonc, старое имя чистится как легаси);
# runtime.db* — реестр рантайм-данных (п108 клиент; п108.2 —
# демон-писатель: баны/незнакомцы/очередь/расписание); schedule.json,
# client.log*, harness.usage.json*, agentd.offset.json* — легаси
# (перенесено в runtime.db / журнал переименован в journal.log —
# решение владельца 2026-12-25; файлы остаются только на старых
# установках, чистятся при uninstall)
RUNTIME_FILE_GLOBS = ('config.json*', 'logs.jsonl*', 'journal.log*',
                      'client.log*',
                      'harness.session*',
                      'chat_history.db*', 'mcp-config.jsonc*',
                      'harness.mcp.json*',
                      'user.session*', 'history.txt', 'schedule.json',
                      'harness.usage.json*', 'agentd.offset.json*',
                      'runtime.db*')
RUNTIME_DIRS = ('file_snapshots', 'models')

# Чистка __pycache__ в репозитории: в эти каталоги не спускаемся
# (точка версии, виртуальные окружения — чужая зона, не наше)
_PRUNE_WALK = ('venv', 'node_modules')


def _fmt_size(n):  # pylint: disable=inconsistent-return-statements
    """Человекочитаемый размер байтов."""
    if n < 1024:
        return f'{n} Б'
    for unit in ('КБ', 'МБ', 'ГБ'):
        n /= 1024
        if n < 1024 or unit == 'ГБ':
            return f'{n:.1f} {unit}'


def daemon_status(config_dir):
    """Жив ли демон: (alive, detail).

    Консервативно (решение владельца: жив — отказ в удалении): «не
    жив» только при явном отказе порта (SessionNotRunning). Любой
    другой исход — ответ демона, auth-отказ, таймаут, мусор — на
    порту что-то есть: считаем живым.
    """
    # п122: config.jsonc (прежнее имя config.json не поддерживается —
    # миграция выполнена, код удалён)
    cfg_path = config_dir / 'config.jsonc'
    try:
        cfg = Config(str(cfg_path))
    except Exception as e:  # Config терпим к битому файлу, но на всякий
        return True, f'конфиг не читается ({e}) — консервативно жив'
    try:
        resp = agentd.client_call(cfg, 'status', timeout=5.0)
        return True, f'демон отвечает (pid {resp.get("pid")})'
    except agentd.SessionNotRunning:
        return False, 'порт отказал — демон не запущен'
    except CommandError as e:
        return True, f'на порту {cfg.agent_port} что-то есть: {e}'
    except Exception as e:
        return True, f'проверка дала неожиданный ответ ({e}) — консервативно жив'


def _dir_size(path):
    """Суммарный размер файлов каталога (рекурсивно)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


def _uninstall_config_targets(config_dir):
    """Runtime-цели каталога конфига (перенос дословный из
    collect_uninstall_targets): runtime-файлы (glob'ы) + каталоги
    file_snapshots/ и models/."""
    targets = []
    if config_dir.is_dir():
        for pat in RUNTIME_FILE_GLOBS:
            for p in sorted(config_dir.glob(pat)):
                if p.is_file():
                    try:
                        size = p.stat().st_size
                    except OSError:
                        size = 0
                    targets.append((p, size, 'file'))
        for name in RUNTIME_DIRS:
            d = config_dir / name
            if d.is_dir():
                targets.append((d, _dir_size(d), 'dir'))
    return targets


def _uninstall_repo_targets(repo_dir):
    """__pycache__-цели репозитория (перенос дословный из
    collect_uninstall_targets): скрытые каталоги и venv не трогаем."""
    targets = []
    if repo_dir.is_dir():
        for root, dirs, _files in os.walk(repo_dir):
            keep = []
            for d in dirs:
                if d.startswith('.') or d in _PRUNE_WALK:
                    continue  # .git, .venv и прочее — не наше
                if d == '__pycache__':
                    p = Path(root) / d
                    targets.append((p, _dir_size(p), 'dir'))
                else:
                    keep.append(d)
            dirs[:] = keep
    return targets


def collect_uninstall_targets(config_dir, repo_dir):
    """Что удалить: [(путь, размер_байт, 'file'|'dir')].

    Каталог конфига: runtime-файлы (glob'ы) + каталоги file_snapshots/
    и models/. Репозиторий: __pycache__ (скрытые каталоги и venv не
    трогаем). Файлы под контролем версий не затрагиваются.
    """
    targets = []
    targets.extend(_uninstall_config_targets(config_dir))
    targets.extend(_uninstall_repo_targets(repo_dir))
    return targets


def _purge_keyring_records():
    """Вычистить секретные записи сервиса tg-harness из keyring
    (п103 уровень 1, решение владельца 2026-12-23: purge при
    uninstall). Best-effort: сбой/отсутствие keyring — отчёт,
    удаление файлов не отменяем."""
    try:
        from tg_cli.secrets_store import SecretError, default_store
        n = default_store().purge()
        print(f'  [ok] keyring: purge секретных записей сервиса '
              f'tg-harness ({n} шт.)')
    except SecretError as e:
        print(f'  [!!] keyring не вычищен: {e}')
    except Exception as e:
        print(f'  [!!] keyring не вычищен: {e}')


def _uninstall_delete(targets):
    """Удаление целей-файлов/каталогов (перенос дословный из
    do_uninstall): каталог — rmtree, файл — unlink. Возвращает список
    строк ошибок (best-effort: ошибки не прерывают обход)."""
    errors = []
    for p, _size, kind in targets:
        try:
            if kind == 'dir':
                shutil.rmtree(p)
            else:
                p.unlink()
        except OSError as e:
            errors.append(f'{p}: {e}')
    return errors


def _uninstall_confirmed():
    """Интерактивное подтверждение удаления (перенос дословный из
    do_uninstall): y/yes/д/да — True; прочее/EOF — False."""
    try:
        ans = input('  удалить? [y/N] ').strip().lower()
    except EOFError:
        ans = ''
    return ans in ('y', 'yes', 'д', 'да')


def do_uninstall(config_dir, repo_dir=REPO_DIR, yes=False, dry_run=False):
    """Удаление. Возвращает код возврата (0 — успех/отмена, 1 — отказ)."""
    print(f'Установщик tg-cli v{__version__}: uninstall')
    if config_dir.is_dir():
        alive, detail = daemon_status(config_dir)
        if alive:
            print(f'  [FAIL] демон, похоже, жив — удаление отказано'
                  f' ({detail})')
            print('         сначала останови: python main.py agent stop')
            return 1
        print(f'  [ok] демон не мешает удалению: {detail}')
    else:
        print(f'  [ok] каталога конфига нет: {config_dir}')
    targets = collect_uninstall_targets(config_dir, repo_dir)
    if not targets:
        print('  удалять нечего — чисто')
        _purge_keyring_records()
        return 0
    total = 0
    print('  к удалению:')
    for p, size, _kind in targets:
        print(f'    - {p}  ({_fmt_size(size)})')
        total += size
    print(f'  всего: {len(targets)} шт., {_fmt_size(total)}')
    # История REPL привязана к ~/.tg_cli жёстко (repl.py): при кастомном
    # каталоге конфига она лежит вне его — только пометка, не удаляем
    hist = security.DEFAULT_HISTORY
    if hist.is_file() and hist.parent != Path(config_dir).resolve():
        print(f'  пометка: история REPL {hist} — вне каталога конфига,'
              ' не удалена')
    if dry_run:
        print('  [dry-run] ничего не удалено')
        return 0
    if not yes and not _uninstall_confirmed():
        print('  отменено — ничего не удалено')
        return 0
    errors = _uninstall_delete(targets)
    for msg in errors:
        print(f'  [FAIL] не удалось удалить: {msg}')
    # п103 уровень 1 (решение владельца 2026-12-23): purge записей
    # keyring при uninstall — даже если удаление файлов дало ошибки
    _purge_keyring_records()
    try:
        if config_dir.is_dir() and not any(config_dir.iterdir()):
            config_dir.rmdir()
            print(f'  [ok] каталог {config_dir} — пуст, удалён')
    except OSError:
        pass
    if errors:
        print('  удаление завершено с ошибками')
        return 1
    print('  удаление завершено')
    return 0

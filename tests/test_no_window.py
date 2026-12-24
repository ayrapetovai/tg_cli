# -*- coding: utf-8 -*-
"""Юнит-тесты фикса окон (2026-12-21, п75): все спавны console-app
детей detached-демона обязаны идти с CREATE_NO_WINDOW (на Windows
у detached-демона без флага каждый спавн всплывало видимое окно —
Win11: хост Windows Terminal, CASCADIA_HOSTING_WINDOW_CLASS; замер
зонда: +2 окна на спавн без флага, +0 с флагом; заметил владелец в
живом тесте при использовании тула python).

Проверяет: константу _NO_WINDOW в модулях и что creationflags
доходит до всех точек спавна: shell_run (argv-запуск шелла
платформы, п113), python_run,
_kill_tree (taskkill), McpClient.start, security (whoami/icacls),
voice/tts (pip install). Механика: подмена subprocess.Popen/run/
check_output и os.killpg рекордерами (восстановление в finally).

Запуск: python test_no_window.py (cwd не важен).
"""
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import harness_tools, mcp, security, tts, voice

FAILED = []
TOTAL = 0
WD = str(Path.home())


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


EXPECT = (subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)

# 1. Константы модулей
check('константы: _NO_WINDOW == CREATE_NO_WINDOW (win) / 0 (POSIX)',
      harness_tools._NO_WINDOW == EXPECT
      and security._NO_WINDOW == EXPECT
      and voice._NO_WINDOW == EXPECT
      and tts._NO_WINDOW == EXPECT)


class FakeProc:
    """Заглушка Popen: пишет аргументы/kwargs, «живёт» вечно."""

    instances = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.pid = 999999
        self.returncode = 0
        FakeProc.instances.append(self)

    def communicate(self, input=None, timeout=None):
        return (b'ok', None)

    def kill(self):
        pass


def with_popen(fn):
    """Выполнить fn с подменённым subprocess.Popen (рекордер)."""
    FakeProc.instances = []
    orig = subprocess.Popen
    subprocess.Popen = FakeProc
    try:
        fn()
    finally:
        subprocess.Popen = orig


# 2. shell_run: argv-запуск шелла платформы (п113 — одна ветка)
with_popen(lambda: harness_tools.shell_run({'command': 'echo ok'}, WD))
check('shell_run: creationflags доходит (argv-запуск)',
      bool(FakeProc.instances)
      and FakeProc.instances[-1].kwargs.get('creationflags') == EXPECT)
check('shell_run: argv-список (шелл, флаги, команда), без shell=True',
      bool(FakeProc.instances)
      and isinstance(FakeProc.instances[-1].args[0], list)
      and len(FakeProc.instances[-1].args[0]) >= 3
      and not FakeProc.instances[-1].kwargs.get('shell'))

# 3. python_run
with_popen(lambda: harness_tools.python_run({'code': 'print(1)'}, WD))
check('python_run: creationflags доходит',
      bool(FakeProc.instances)
      and FakeProc.instances[-1].kwargs.get('creationflags') == EXPECT)

# 4. _kill_tree: taskkill (win) / killpg (POSIX)
run_calls = []
killpg_calls = []


def fake_run(*args, **kwargs):
    run_calls.append(kwargs)
    return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')


orig_run = subprocess.run
subprocess.run = fake_run
_has_killpg = hasattr(os, 'killpg')
if _has_killpg:
    orig_killpg = os.killpg
    os.killpg = lambda pid, sig: killpg_calls.append((pid, sig))
try:
    killed = []
    harness_tools._kill_tree(
        SimpleNamespace(pid=999999, kill=lambda: killed.append(1)))
finally:
    subprocess.run = orig_run
    if _has_killpg:
        os.killpg = orig_killpg
if sys.platform == 'win32':
    check('_kill_tree: taskkill с creationflags',
          bool(run_calls)
          and run_calls[0].get('creationflags') == EXPECT)
else:
    check('_kill_tree: POSIX — killpg группы (SIGKILL)',
          killpg_calls == [(999999, signal.SIGKILL)] and not run_calls)
check('_kill_tree: proc.kill прямого потомка', bool(killed))

# 5. McpClient.start: спавн сервера
mcp_calls = []


class BoomPopen:
    def __init__(self, *args, **kwargs):
        mcp_calls.append(kwargs)
        raise OSError('стоп-зонд')


orig_popen = subprocess.Popen
subprocess.Popen = BoomPopen
try:
    try:
        mcp.McpClient('t', ['cmd']).start()
        raised = False
    except mcp.McpError:
        raised = True
finally:
    subprocess.Popen = orig_popen
check('McpClient.start: creationflags доходит',
      raised and bool(mcp_calls)
      and mcp_calls[0].get('creationflags') == EXPECT)

# 6. security: icacls и whoami
sec_calls = []


def boom_run(*args, **kwargs):
    sec_calls.append(kwargs)
    raise OSError('стоп-зонд')


subprocess.run = boom_run
try:
    try:
        security._run_icacls(['icacls', 'x'])
        raised = False
    except RuntimeError:
        raised = True
finally:
    subprocess.run = orig_run
check('security._run_icacls: creationflags доходит',
      raised and bool(sec_calls)
      and sec_calls[0].get('creationflags') == EXPECT)

co_calls = []


def fake_co(*args, **kwargs):
    co_calls.append(kwargs)
    return b'DOMAIN\\user\n'


orig_co = subprocess.check_output
saved_u = os.environ.pop('USERNAME', None)
saved_d = os.environ.pop('USERDOMAIN', None)
subprocess.check_output = fake_co
try:
    if sys.platform == 'win32':
        who = security._current_user()
        ok_who = (who == 'DOMAIN\\user' and bool(co_calls)
                  and co_calls[0].get('creationflags') == EXPECT)
        name_who = 'security._current_user: whoami с creationflags'
    else:
        # п77: whoami/mbcs — Windows-механика; на POSIX _current_user
        # берёт учётку из переменных окружения (без вызова детей)
        os.environ['USERNAME'] = 'user'
        os.environ['USERDOMAIN'] = 'DOMAIN'
        who = security._current_user()
        ok_who = who == 'DOMAIN\\user' and not co_calls
        name_who = ('security._current_user: учётка из переменных '
                    'окружения (POSIX — без whoami)')
finally:
    subprocess.check_output = orig_co
    os.environ.pop('USERNAME', None)
    os.environ.pop('USERDOMAIN', None)
    if saved_u is not None:
        os.environ['USERNAME'] = saved_u
    if saved_d is not None:
        os.environ['USERDOMAIN'] = saved_d
check(name_who, ok_who)

# 7. voice/tts: pip install движка (engine_installed → False)
def setup_check(mod):
    calls = []

    def boom(*args, **kwargs):
        calls.append(kwargs)
        raise OSError('стоп-зонд')

    orig_eng = mod.engine_installed
    mod.engine_installed = lambda: False
    subprocess.run = boom
    try:
        try:
            mod.setup(SimpleNamespace(data={}))
            raised = False
        except OSError:
            raised = True
    finally:
        subprocess.run = orig_run
        mod.engine_installed = orig_eng
    return (raised and bool(calls)
            and calls[0].get('creationflags') == EXPECT)


check('voice.setup: pip install с creationflags', setup_check(voice))
check('tts.setup: pip install с creationflags', setup_check(tts))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
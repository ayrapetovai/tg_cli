"""Detached-запуск демона и ожидание порта (п82.1, вынесено из
agentd.py 2026-12-21).

Кроссплатформенно: Windows — DETACHED_PROCESS + новая группа
процесса; POSIX — новая сессия. Кеш флага (_detached_cached,
consume_detached, detached) остался в agentd.py: тесты пишут в
agentd._detached_cached напрямую. Реэкспорт из agentd.py сохранён.
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path


# Флаг окружения: мы — detached-дочка (родитель его ставит при spawn)
DETACH_ENV = 'TG_CLI_AGENT_DETACHED'


# Фолбэк ожидания порта, если во флаге нет числа (старый родитель)
RESTART_PORT_WAIT = 120.0


def spawn_detached(sub_args, ctx, extra_env=None):
    """Запустить копию себя detached-демоном (agent serve sub_args).

    Аргументы дочери: CLI-запуск — argv как есть (глобальные флаги +
    agent serve …); REPL-запуск — глобальные флаги восстанавливаются
    из состояния сессии (demo/user/config) + agent serve
    sub_args. Секреты через argv не передаются (п103 уровень 1):
    дочь читает их из keyring/env сама. Windows: DETACHED_PROCESS +
    CREATE_NEW_PROCESS_GROUP —
    без консоли, Ctrl+C родителя демона не берёт; POSIX: новая
    сессия (start_new_session). stdio — /dev/null: демон логирует
    в logs.jsonl. extra_env — дополнительные переменные окружения
    (перезапуск: RESTART_WAIT_ENV — дочка ждёт освобождения порта).
    """
    env = dict(os.environ)
    env[DETACH_ENV] = '1'
    if extra_env:
        env.update(extra_env)
    # Интерпретатор: на Windows не наследуем pythonw.exe — демон с
    # DETACHED_PROCESS и так стартует без консоли, а console-образ
    # (python.exe) оставляет ошибки старта видимыми в logs.jsonl
    # (pythonw при падении молчит: только код возврата). Нет рядом
    # python.exe (виртуальные окружения без console-скрипта) — берём
    # sys.executable как есть.
    exe = sys.executable
    if os.name == 'nt' and Path(exe).name.lower() == 'pythonw.exe':
        console = Path(exe).parent / 'python.exe'
        if console.exists():
            exe = str(console)
    argv0 = sys.argv[0] or 'main.py'
    if (os.path.basename(argv0) == '__main__.py'
            and os.path.basename(os.path.dirname(os.path.abspath(argv0)))
            == 'tg_cli'):
        base = [exe, '-m', 'tg_cli']
    else:
        base = [exe, os.path.abspath(argv0)]
    argv = list(sys.argv[1:])
    if 'agent' in argv:
        child = argv          # CLI: повторить запуск целиком
    else:
        # REPL: собрать глобальные флаги из состояния сессии
        child = []
        if ctx.demo:
            child.append('--demo')
        if ctx.backend == 'user':
            child.append('--user')
        from .config import DEFAULT_PATH
        if Path(ctx.config.path) != DEFAULT_PATH:
            child += ['--config', str(ctx.config.path)]
        child += ['agent', 'serve', *sub_args]
    kwargs = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL,
              'stderr': subprocess.DEVNULL, 'env': env}
    if os.name == 'nt':
        kwargs['creationflags'] = (subprocess.DETACHED_PROCESS
                                   | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        kwargs['start_new_session'] = True
    return subprocess.Popen(base + child, **kwargs)


def wait_port_free(port, timeout=RESTART_PORT_WAIT):
    """Ждать освобождения loopback-порта (дочка перезапуска, фаза 16).

    Порт занят — соединение проходит (старый демон ещё принимает);
    освобождён — отказ соединения ИЛИ таймаут: на Windows закрытый
    порт может молча дропаться фаерволом (SYN пропадает — connect
    висит до таймаута; живьём подтверждено). Странная ошибка —
    True: пусть bind сам решает. Таймаут ожидания — False.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            conn = socket.create_connection(('127.0.0.1', port), timeout=0.5)
            conn.close()           # порт занят (старый демон жив) — ждём
        except (ConnectionRefusedError, TimeoutError):
            return True         # порт освобождён
        except OSError:
            return True
        time.sleep(0.3)
    return False

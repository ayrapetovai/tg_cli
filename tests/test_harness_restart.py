# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 16: перезапуск демона без гонки.

Проверяет: wait_port_free (свободен/занят/освобождение в процессе;
на Windows закрытый порт может дропаться фаерволом — таймаут
считается «свободен»); op_restart (квитанция, spawn с флагом
ожидания, защита от повторного запуска, ошибка spawn — флаг
сброшен); дренаж _restart_stop (ждёт пока worker занят, стоп после
простоя, форс-стоп по потолку, очередь держит стоп); белый список
инструментов (restart доступен модели); аргументы — ошибка; фикс
фазы 16 — дочка ждёт порт ДО конструирования демона (порядок
wait -> daemon); фикс 2026-12-18 — флаг RESTART_WAIT потребляется
из environ (не течёт в shell-дети) и потолок дренажа больше
дефолтного таймаута shell; п46 — координация потолков (значение
флага = дренаж + запас, конфиг harness.restart_drain_timeout),
информативный отказ при повторном restart.

Запуск: python test_harness_restart.py (cwd не важен).
"""
import json
import queue
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.agentd import CommandError
from tg_cli.config import Config

TMP = Path(tempfile.gettempdir()) / 'tgcli_restart_unit'
if TMP.exists():
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


# 1. wait_port_free: свободный порт — True (отказ или таймаут
#    фаервола — оба «свободен»)
port = free_port()
check('порт свободен: True', agentd.wait_port_free(port, timeout=2.0))

# 2. wait_port_free: занятый порт (слушаем И принимаем — как демон:
#    backlog демона не переполняется) — False по таймауту; после
#    освобождения — True
holder = socket.socket()
holder.bind(('127.0.0.1', port))
holder.listen(8)
stop_accept = threading.Event()


def _accept_loop():
    while not stop_accept.is_set():
        try:
            conn, _ = holder.accept()
            conn.close()
        except OSError:
            return


acc = threading.Thread(target=_accept_loop, daemon=True)
acc.start()
check('порт занят: False по таймауту',
      agentd.wait_port_free(port, timeout=1.0) is False)
stop_accept.set()
holder.close()
check('порт освобождён: True', agentd.wait_port_free(port, timeout=2.0))

# 3. Демон с фиктивным ctx (harness выключен)
cfg_path = TMP / 'config.json'
cfg_path.write_text(json.dumps(
    {'token': 'X', 'admins': ['42'], 'agent_port': free_port()}),
    encoding='utf-8')
cfg = Config(str(cfg_path))


class FakeApi:
    def get_updates(self, **kw):
        time.sleep(0.05)
        return []

    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


class FakeCtx:
    def __init__(self):
        self.config = cfg
        self.api = FakeApi()
        self.demo = False
        self.backend = 'bot'
        self.token_override = None


def make_daemon():
    return agentd.AgentDaemon(FakeCtx(), None, 'allow')


# 4. op_restart: квитанция; spawn с флагом ожидания
spawned = {}


def fake_spawn(sub_args, ctx, extra_env=None):
    spawned['args'] = (sub_args, ctx, extra_env)
    return type('P', (), {'pid': 999})()


def boom_spawn(*a, **kw):
    raise OSError('нет прав')


real_spawn = agentd.spawn_detached
d = make_daemon()
agentd.spawn_detached = fake_spawn
try:
    resp = d.op_restart({})
finally:
    agentd.spawn_detached = real_spawn
check('op_restart: квитанция restarting',
      resp.get('restarting') is True and resp.get('pid')
      and resp.get('child_pid') == 999
      and resp.get('port') == cfg.agent_port)
check('op_restart: spawn с флагом RESTART_WAIT_ENV',
      set(spawned.get('args', (None, None, {}))[2] or {})
      == {agentd.RESTART_WAIT_ENV})
# п46: значение флага — секунды ожидания порта для дочки
# (дренаж + запас): дочка не сдаётся раньше, чем старый демон
# гарантированно мёртв (координация потолков)
spawn_env = spawned.get('args', (None, None, {}))[2] or {}
try:
    wait_val = float(spawn_env.get(agentd.RESTART_WAIT_ENV, ''))
except (TypeError, ValueError):
    wait_val = -1.0
check('п46: флаг = дренаж + запас (координация потолков)',
      abs(wait_val - (d._drain_timeout + agentd.RESTART_PORT_MARGIN)) < 1e-9)
check('п46: квитанция содержит drain_sec',
      abs(resp.get('drain_sec', -1.0) - d._drain_timeout) < 1e-9)

# 5. Защита от повторного запуска (флаг _restarting)
try:
    d.op_restart({})
    check('op_restart: повтор — ошибка', False)
except CommandError as e:
    check('op_restart: повтор — ошибка', 'уже выполняется' in str(e))

# 6. Ошибка spawn — флаг сброшен, повтор возможен
d._restarting = False    # после п.5 флаг занят — сбрасываем
agentd.spawn_detached = boom_spawn
try:
    d.op_restart({})
    check('op_restart: spawn-ошибка — CommandError', False)
except CommandError as e:
    check('op_restart: spawn-ошибка — CommandError',
          'замену демона' in str(e))
finally:
    agentd.spawn_detached = real_spawn
check('op_restart: после ошибки spawn флаг сброшен',
      d._restarting is False)
agentd.spawn_detached = fake_spawn
try:
    d.op_restart({})
    check('op_restart: после ошибки spawn повтор работает', True)
finally:
    agentd.spawn_detached = real_spawn

# 7. Дренаж: worker занят — стоп не срабатывает сразу; свободен — стоп
#    (потолок — self._drain_timeout из конфига, п46)
d7 = make_daemon()
d7._drain_timeout = 0.5
d7._harness_busy = True
t = threading.Thread(target=d7._restart_stop, daemon=True)
t.start()
time.sleep(0.2)
check('дренаж: worker занят — демон жив', not d7.stop_event.is_set())
d7._harness_busy = False
t.join(timeout=3.0)
check('дренаж: после простоя — стоп', d7.stop_event.is_set())

# 8. Форс-стоп по потолку (worker занят вечно)
d8 = make_daemon()
d8._drain_timeout = 0.5
d8._harness_busy = True
t2 = threading.Thread(target=d8._restart_stop, daemon=True)
t2.start()
t2.join(timeout=3.0)
check('дренаж: потолок — форс-стоп', d8.stop_event.is_set())

# 9. Очередь: запись в очередь тоже держит стоп
d9 = make_daemon()
d9._harness_q = queue.Queue()
d9._harness_q.put(('1', {'text': 'x'}))
t3 = threading.Thread(target=d9._restart_stop, daemon=True)
t3.start()
time.sleep(0.2)
check('дренаж: очередь непуста — демон жив',
      not d9.stop_event.is_set())
d9._harness_q.get_nowait()
t3.join(timeout=3.0)
check('дренаж: очередь опустела — стоп', d9.stop_event.is_set())

# 10. Аргументы restart — ошибка; форма сокета (op/auth) — ок
d10 = make_daemon()
try:
    d10.op_restart({'x': 1})
    check('op_restart: аргументы — ошибка', False)
except CommandError as e:
    check('op_restart: аргументы — ошибка', 'нет аргументов' in str(e))
agentd.spawn_detached = fake_spawn
try:
    r10 = d10.op_restart({'op': 'restart', 'auth': 'секрет'})
    check('op_restart: форма сокета (op/auth) — ок',
          r10.get('restarting') is True)
finally:
    agentd.spawn_detached = real_spawn

# 11. Белый список инструментов: restart доступен модели
check('белый список: restart в HARNESS_TOOL_NAMES',
      'restart' in agentd.HARNESS_TOOL_NAMES)
names = {t['function']['name'] for t in agentd.HARNESS_TOOL_SCHEMAS}
check('схема: restart есть в HARNESS_TOOL_SCHEMAS', 'restart' in names)

# 12. Вызов инструмента моделью: _harness_tool('restart') -> оп
d12 = make_daemon()
agentd.spawn_detached = fake_spawn
try:
    r = d12._harness_tool('restart', {})
    check('_harness_tool: restart -> квитанция',
          r.get('restarting') is True)
finally:
    agentd.spawn_detached = real_spawn

# 13. Фикс фазы 16: дочка перезапуска ждёт освобождения порта ДО
#    конструирования демона — SessionStore грузит историю в __init__,
#    загрузка обязана случиться после полной смерти старого демона
import os
from tg_cli import commands as commands_mod

order = []
real_wait = agentd.wait_port_free
real_daemon_cls = agentd.AgentDaemon
agentd.wait_port_free = lambda port, timeout=None: (
    order.append('wait'), True)[1]


class FakeDaemonCls:
    def __init__(self, *a, **kw):
        order.append('daemon')

    def run(self):
        pass


agentd.AgentDaemon = FakeDaemonCls
(TMP / 'cfg13.json').write_text(json.dumps(
    {'token': 'x', 'agent_port': free_port()}), encoding='utf-8')
cfg13 = Config(str(TMP / 'cfg13.json'))
ctx13 = SimpleNamespace(config=cfg13, api=FakeApi(), exit_code=0)
os.environ[agentd.RESTART_WAIT_ENV] = '1'
consumed = None
try:
    commands_mod._agent_serve(ctx13, ['--open'], None)
    # Захват ДО safety-pop в finally: проверка должна падать без фикса
    consumed = agentd.RESTART_WAIT_ENV not in os.environ
finally:
    os.environ.pop(agentd.RESTART_WAIT_ENV, None)
    agentd.wait_port_free = real_wait
    agentd.AgentDaemon = real_daemon_cls
check('фикс 16: порядок wait -> конструирование демона',
      order == ['wait', 'daemon'])
# Фикс 2026-12-18: флаг потребляется из environ — не течёт в дочерние
# процессы (shell-инструменты харнеса наследуют всё окружение;
# инцидент: осиротевшая serve-дочка с унаследованным флагом «воскресла»
# после форс-стопа и стала живым демоном)
check('фикс 2026-12-18: RESTART_WAIT_ENV потреблён из environ',
      consumed is True)

# 14. Инвариант: потолок дренажа > дефолтного таймаута shell —
#     рестарт не форс-стопит ход посреди дефолтной команды
#     (инцидент 2026-12-18: воркер висел на serve, дренаж 90 с истёк)
from tg_cli.harness_tools import SHELL_DEFAULT_TIMEOUT

check('дренаж: потолок > дефолтного таймаута shell',
      agentd.RESTART_DRAIN_TIMEOUT > SHELL_DEFAULT_TIMEOUT)

# 15. п46: повторный restart — информативный отказ: что держит дренаж
#     (занятый ход / очередь) и сколько до форс-стопа. Сухое «уже
#     выполняется» модель принимала за вечное зависание (жалоба
#     «капризный restart-tool»: 3 вызова за сессию)
d15 = make_daemon()
d15._restarting = True
d15._restart_deadline = time.time() + 60
d15._harness_busy = True
try:
    d15.op_restart({})
    check('п46: повтор при занятом ходе — ошибка', False)
except CommandError as e:
    msg = str(e)
    check('п46: подсказка: «уже выполняется»', 'уже выполняется' in msg)
    check('п46: подсказка: чем держит (занят ход)', 'занят ход' in msg)
    check('п46: подсказка: сколько до форс-стопа',
          'форс-стоп через' in msg
          and any(ch.isdigit() for ch in msg))
d15b = make_daemon()
d15b._restarting = True
d15b._restart_deadline = time.time() + 5
d15b._harness_q = queue.Queue()
d15b._harness_q.put(('1', {'text': 'x'}))
try:
    d15b.op_restart({})
    check('п46: повтор при очереди — ошибка', False)
except CommandError as e:
    check('п46: подсказка: очередь держит', 'очередь: 1' in str(e))
d15c = make_daemon()
d15c._restarting = True
d15c._restart_deadline = time.time() - 1    # потолок уже превышен
try:
    d15c.op_restart({})
    check('п46: повтор после потолка — ошибка', False)
except CommandError as e:
    check('п46: подсказка: демон завершается', 'завершается' in str(e))

# 16. п46: конфиг harness.restart_drain_timeout — дефолт зеркалит
#     константу, мусор — дефолт, значение доходит до демона
from tg_cli.config import HARNESS_DEFAULTS

check('п46: дефолт конфига == RESTART_DRAIN_TIMEOUT',
      HARNESS_DEFAULTS['restart_drain_timeout'] == agentd.RESTART_DRAIN_TIMEOUT)
check('п46: свойство без секции harness — дефолт',
      cfg.harness_restart_drain_timeout == agentd.RESTART_DRAIN_TIMEOUT)
p16 = TMP / 'cfg16.json'
p16.write_text(json.dumps({'token': 'x', 'admins': ['777'],
                           'harness': {'restart_drain_timeout': 42}}),
              encoding='utf-8')
check('п46: значение из конфига',
      Config(str(p16)).harness_restart_drain_timeout == 42.0)
p16b = TMP / 'cfg16b.json'
p16b.write_text(json.dumps({'token': 'x', 'admins': ['777'],
                            'harness': {'restart_drain_timeout': 'мусор'}}),
               encoding='utf-8')
check('п46: мусор в конфиге — дефолт',
      Config(str(p16b)).harness_restart_drain_timeout
      == agentd.RESTART_DRAIN_TIMEOUT)
# демон берёт потолок из конфига (harness выключен — конфиг-секция
# без enabled: валидна, Harness не строится)
p16c = TMP / 'cfg16c.json'
p16c.write_text(json.dumps({'token': 'X', 'admins': ['42'],
                            'agent_port': free_port(),
                            'harness': {'enabled': False,
                                        'restart_drain_timeout': 42}}),
               encoding='utf-8')
ctx16 = SimpleNamespace(config=Config(str(p16c)), api=FakeApi(),
                        demo=False, backend='bot', token_override=None)
d16 = agentd.AgentDaemon(ctx16, None, 'allow')
check('п46: демон берёт потолок дренажа из конфига',
      d16._drain_timeout == 42.0)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

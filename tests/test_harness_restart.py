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
дефолтного таймаута shell; п50 ч.2 — эффективный потолок дренажа
на остановке = max(конфиг harness.restart_drain_timeout,
SHELL_MAX_TIMEOUT), «демон выбирает больший таймаут» (решение
владельца 2026-12-22); п46 — координация потолков (значение
флага = дренаж + запас, конфиг harness.restart_drain_timeout),
информативный отказ при повторном restart; п59 — гонка TIME_WAIT на
порту перезапуска (повторы bind у server_socket, отказ сразу при
живом слушателе) и traceback сбоя запуска в journal.log (тихая смерть
detached-дочки); фича 2026-12-22 — отчёт о перезапуске в чат бота
(флаг RESTART_REPORT_ENV = pid старого демона, _report_restart,
проводка _agent_serve); п105 — handshake перед стопом старого
демона (замена умерла — перезапуск отменяется, старый демон
продолжает работу и уведомляет чат админа; жива — стоп после
grace; стабы без poll() — стоп как раньше). п104′ — перезапуск с
продолжением (решение владельца 2026-12-25): аргумент continue,
цель (ключ сессии хода) в ENV RESTART_CONT_ENV, инжект «продолжай
работу» на старте нового демона (_inject_continuation), проводка
_agent_serve, схема тула. п141 (решение владельца 2026-12-27):
continue — ОБЯЗАТЕЛЬНЫЙ аргумент restart (схема required + отказ
оп без него — глитч 2026-12-27: restart с {} потерял план
молча); CLI agent restart передаёт continue=False явно.

Запуск: python test_harness_restart.py (cwd не важен).
"""
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, agentd_proto
from tg_cli.agentd import CommandError
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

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
    {'token': 'X', 'owner_id': '42', 'agent_port': free_port()}),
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
    resp = d.op_restart({'continue': False})
finally:
    agentd.spawn_detached = real_spawn
check('op_restart: квитанция restarting',
      resp.get('restarting') is True and resp.get('pid')
      and resp.get('child_pid') == 999
      and resp.get('port') == cfg.agent_port)
check('op_restart: spawn с флагами RESTART_WAIT_ENV и '
      'RESTART_REPORT_ENV',
      set(spawned.get('args', (None, None, {}))[2] or {})
      == {agentd.RESTART_WAIT_ENV, agentd.RESTART_REPORT_ENV})
# п46: значение флага — секунды ожидания порта для дочки
# (дренаж + запас): дочка не сдаётся раньше, чем старый демон
# гарантированно мёртв (координация потолков)
spawn_env = spawned.get('args', (None, None, {}))[2] or {}
try:
    wait_val = float(spawn_env.get(agentd.RESTART_WAIT_ENV, ''))
except (TypeError, ValueError):
    wait_val = -1.0
check('п46: флаг = дренаж + запас (координация потолков)',
      abs(wait_val - (d._run._drain_timeout + agentd.RESTART_PORT_MARGIN)) < 1e-9)
check('п46: квитанция содержит drain_sec',
      abs(resp.get('drain_sec', -1.0) - d._run._drain_timeout) < 1e-9)
# фича 2026-12-22: отчёт о перезапуске — второй флаг спавна:
# pid старого демона (замена пошлёт отчёт в чат бота)
check('фича 2026-12-22: RESTART_REPORT_ENV = pid старого демона',
      spawn_env.get(agentd.RESTART_REPORT_ENV) == str(os.getpid()))

# 4.1 п141 (решение владельца 2026-12-27): continue — ОБЯЗАТЕЛЬНЫЙ
#      аргумент: вызов без него (глитч 2026-12-27: {} вместо
#      continue:true — план потерялся молча) отклоняется с
#      подсказкой, а не тихим перезапуском
d41 = make_daemon()
try:
    d41.op_restart({})
    check('п141: op_restart без continue — ошибка (не тихий рестарт)',
          False)
except CommandError as e:
    msg41 = str(e)
    check('п141: op_restart без continue — ошибка с подсказкой',
          'обязателен' in msg41 and 'продолжай работу' in msg41)
try:
    d41.op_restart({'continue': None})
    check('п141: continue=null — ошибка (тихий только явным false)',
          False)
except CommandError as e:
    check('п141: continue=null — ошибка «логический аргумент»',
          'логический' in str(e))
check('п141: отказ без continue не трогает _restarting',
      d41._restart._restarting is False)

# 5. Защита от повторного запуска (флаг _restarting)
try:
    d.op_restart({'continue': False})
    check('op_restart: повтор — ошибка', False)
except CommandError as e:
    check('op_restart: повтор — ошибка', 'уже выполняется' in str(e))

# 6. Ошибка spawn — флаг сброшен, повтор возможен
d._restart._restarting = False    # после п.5 флаг занят — сбрасываем
agentd.spawn_detached = boom_spawn
try:
    d.op_restart({'continue': False})
    check('op_restart: spawn-ошибка — CommandError', False)
except CommandError as e:
    check('op_restart: spawn-ошибка — CommandError',
          'замену демона' in str(e))
finally:
    agentd.spawn_detached = real_spawn
check('op_restart: после ошибки spawn флаг сброшен',
      d._restart._restarting is False)
agentd.spawn_detached = fake_spawn
try:
    d.op_restart({'continue': False})
    check('op_restart: после ошибки spawn повтор работает', True)
finally:
    agentd.spawn_detached = real_spawn

# 7. Дренаж: worker занят — стоп не срабатывает сразу; свободен — стоп
#    (потолок — self._drain_timeout из конфига, п46)
d7 = make_daemon()
d7._run._drain_timeout = 0.5
d7._turn._harness_busy = True
t = threading.Thread(target=d7._restart_stop, daemon=True)
t.start()
time.sleep(0.2)
check('дренаж: worker занят — демон жив', not d7.stop_event.is_set())
d7._turn._harness_busy = False
t.join(timeout=3.0)
check('дренаж: после простоя — стоп', d7.stop_event.is_set())

# 8. Форс-стоп по потолку (worker занят вечно)
d8 = make_daemon()
d8._run._drain_timeout = 0.5
d8._turn._harness_busy = True
t2 = threading.Thread(target=d8._restart_stop, daemon=True)
t2.start()
t2.join(timeout=3.0)
check('дренаж: потолок — форс-стоп', d8.stop_event.is_set())

# 9. Очередь: запись в очередь тоже держит стоп
d9 = make_daemon()
d9._turn._harness_q = queue.Queue()
d9._turn._harness_q.put(('1', {'text': 'x'}))
t3 = threading.Thread(target=d9._restart_stop, daemon=True)
t3.start()
time.sleep(0.2)
check('дренаж: очередь непуста — демон жив',
      not d9.stop_event.is_set())
d9._turn._harness_q.get_nowait()
t3.join(timeout=3.0)
check('дренаж: очередь опустела — стоп', d9.stop_event.is_set())

# 10. Аргументы restart — ошибка; форма сокета (op/auth) — ок
d10 = make_daemon()
try:
    d10.op_restart({'x': 1})
    check('op_restart: аргументы — ошибка', False)
except CommandError as e:
    check('op_restart: аргументы — ошибка',
          'только аргумент continue' in str(e))
agentd.spawn_detached = fake_spawn
try:
    r10 = d10.op_restart({'op': 'restart', 'auth': 'секрет',
                          'continue': False})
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
#     (п141: continue обязателен — без него ошибка, не тихий рестарт)
d12 = make_daemon()
agentd.spawn_detached = fake_spawn
try:
    r = d12._harness_tool('restart', {'continue': False})
    check('_harness_tool: restart continue=false -> квитанция',
          r.get('restarting') is True)
    try:
        d12._harness_tool('restart', {})
        check('_harness_tool: restart без continue — ошибка (п141)',
              False)
    except CommandError as e:
        check('_harness_tool: restart без continue — ошибка (п141)',
              'обязателен' in str(e))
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
    {'token': 'x', 'agent_port': free_port(),
     'owner_id': '42'}), encoding='utf-8')
cfg13 = Config(str(TMP / 'cfg13.json'))
ctx13 = SimpleNamespace(config=cfg13, api=FakeApi(), exit_code=0)
os.environ[agentd.RESTART_WAIT_ENV] = '1'
consumed = None
try:
    commands_mod._agent_serve(ctx13, [], None)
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
from tg_cli.harness_tools import SHELL_DEFAULT_TIMEOUT, SHELL_MAX_TIMEOUT

check('дренаж: потолок > дефолтного таймаута shell',
      agentd.RESTART_DRAIN_TIMEOUT > SHELL_DEFAULT_TIMEOUT)
check('п50 ч.2: потолок дренажа < максимума shell — max решает демон',
      agentd.RESTART_DRAIN_TIMEOUT < SHELL_MAX_TIMEOUT)

# 15. п46: повторный restart — информативный отказ: что держит дренаж
#     (занятый ход / очередь) и сколько до форс-стопа. Сухое «уже
#     выполняется» модель принимала за вечное зависание (жалоба
#     «капризный restart-tool»: 3 вызова за сессию)
d15 = make_daemon()
d15._restart._restarting = True
d15._restart._restart_deadline = time.time() + 60
d15._turn._harness_busy = True
try:
    d15.op_restart({'continue': False})
    check('п46: повтор при занятом ходе — ошибка', False)
except CommandError as e:
    msg = str(e)
    check('п46: подсказка: «уже выполняется»', 'уже выполняется' in msg)
    check('п46: подсказка: чем держит (занят ход)', 'занят ход' in msg)
    check('п46: подсказка: сколько до форс-стопа',
          'форс-стоп через' in msg
          and any(ch.isdigit() for ch in msg))
d15b = make_daemon()
d15b._restart._restarting = True
d15b._restart._restart_deadline = time.time() + 5
d15b._turn._harness_q = queue.Queue()
d15b._turn._harness_q.put(('1', {'text': 'x'}))
try:
    d15b.op_restart({'continue': False})
    check('п46: повтор при очереди — ошибка', False)
except CommandError as e:
    check('п46: подсказка: очередь держит', 'очередь: 1' in str(e))
d15c = make_daemon()
d15c._restart._restarting = True
d15c._restart._restart_deadline = time.time() - 1    # потолок уже превышен
try:
    d15c.op_restart({'continue': False})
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
p16.write_text(json.dumps({'token': 'x', 'owner_id': '777',
                           'harness': {'restart_drain_timeout': 42}}),
              encoding='utf-8')
check('п46: значение из конфига',
      Config(str(p16)).harness_restart_drain_timeout == 42.0)
p16b = TMP / 'cfg16b.json'
p16b.write_text(json.dumps({'token': 'x', 'owner_id': '777',
                            'harness': {'restart_drain_timeout': 'мусор'}}),
               encoding='utf-8')
check('п46: мусор в конфиге — дефолт',
      Config(str(p16b)).harness_restart_drain_timeout
      == agentd.RESTART_DRAIN_TIMEOUT)
# демон берёт потолок из конфига (harness выключен — конфиг-секция
# без enabled: валидна, Harness не строится); п50 ч.2 (решение
# владельца 2026-12-22): эффективный потолок — max(конфиг,
# SHELL_MAX_TIMEOUT): «при остановке демон выбирает больший таймаут»
p16c = TMP / 'cfg16c.json'
p16c.write_text(json.dumps({'token': 'X', 'owner_id': '42',
                            'agent_port': free_port(),
                            'harness': {'enabled': False,
                                        'restart_drain_timeout': 42}}),
               encoding='utf-8')
ctx16 = SimpleNamespace(config=Config(str(p16c)), api=FakeApi(),
                        demo=False, backend='bot', token_override=None)
d16 = agentd.AgentDaemon(ctx16, None, 'allow')
check('п50 ч.2: конфиг 42 < максимума shell — потолок = 600',
      d16._run._drain_timeout == float(SHELL_MAX_TIMEOUT))
# дефолтный конфиг (150) — потолок тоже 600 (максимум shell больше)
ctx16d = SimpleNamespace(config=cfg, api=FakeApi(),
                         demo=False, backend='bot', token_override=None)
d16d = agentd.AgentDaemon(ctx16d, None, 'allow')
check('п50 ч.2: дефолтный конфиг — потолок = max(конфиг, shell max)',
      d16d._run._drain_timeout == float(SHELL_MAX_TIMEOUT))
# конфиг больше максимума shell — побеждает конфиг (max в обе стороны)
p16e = TMP / 'cfg16e.json'
p16e.write_text(json.dumps({'token': 'X', 'owner_id': '42',
                            'agent_port': free_port(),
                            'harness': {'enabled': False,
                                        'restart_drain_timeout': 900}}),
               encoding='utf-8')
ctx16e = SimpleNamespace(config=Config(str(p16e)), api=FakeApi(),
                         demo=False, backend='bot', token_override=None)
d16e = agentd.AgentDaemon(ctx16e, None, 'allow')
check('п50 ч.2: конфиг 900 > максимума shell — потолок = 900',
      d16e._run._drain_timeout == 900.0)

# 17. п59: гонка TIME_WAIT на порту перезапуска (инцидент 2026-12-19) —
#     замена после restart умирала тихо: bind не проходил (остаток
#     TIME_WAIT старого демона), а её stderr — /dev/null. server_socket:
#     живой слушатель — отказ сразу (прежняя семантика); остаток
#     TIME_WAIT — повторы bind до дедлайна; сбой запуска — traceback
#     в journal.log.

# 17.1 Живой слушатель: CommandError сразу, без повторов (быстро)
port17 = free_port()
holder17 = socket.socket()
holder17.bind(('127.0.0.1', port17))
holder17.listen(8)
t0 = time.time()
try:
    agentd.server_socket(SimpleNamespace(agent_port=port17),
                         bind_retry=3.0)
    check('server_socket: живой слушатель — ошибка', False)
except CommandError as e:
    check('server_socket: живой слушатель — ошибка «порт занят»',
          'порт' in str(e) and 'занят' in str(e))
check('server_socket: живой слушатель — отказ без ожидания',
      time.time() - t0 < 2.0)
holder17.close()

# 17.2 Порт занят сокетом без listen (bound, не слушает): connect
#      отказывает (слушателя нет), bind не проходит — как остаток
#      TIME_WAIT. Освобождаем порт через 0.3 с — server_socket должен
#      дождаться (повтор через шаг 1 с) и забиндиться
port17b = free_port()
holder17b = socket.socket()
holder17b.bind(('127.0.0.1', port17b))


def _release17():
    time.sleep(0.3)
    holder17b.close()


threading.Thread(target=_release17, daemon=True).start()
result17 = {}


def _serve17():
    try:
        result17['sock'] = agentd.server_socket(
            SimpleNamespace(agent_port=port17b), bind_retry=10.0)
    except Exception as e:
        result17['err'] = e


th17 = threading.Thread(target=_serve17)
th17.start()
th17.join(timeout=15.0)
check('server_socket: TIME_WAIT-остаток — bind через повтор',
      'sock' in result17)
if 'sock' in result17:
    srv17 = result17['sock']
    cli17 = socket.create_connection(('127.0.0.1', port17b), timeout=2.0)
    cli17.close()
    srv17.close()
    check('server_socket: повторный сокет слушает и принимает', True)
else:
    print('   ошибка:', result17.get('err'))
    check('server_socket: повторный сокет слушает и принимает', False)

# 17.3 Механизм повторов (фейковый сокет-модуль): bind не проходит
#      N раз — server_socket повторяет (шаг), на повторах ставит
#      SO_REUSEADDR; connect-проба отказала (слушателя нет)
class _FakeSock:
    made = []
    fail_times = 0

    def __init__(self, *a):
        self.reuse = False
        self.listening = False
        _FakeSock.made.append(self)

    def setsockopt(self, level, opt, val):
        if opt == socket.SO_REUSEADDR:
            self.reuse = True

    def bind(self, addr):
        if _FakeSock.fail_times > 0:
            _FakeSock.fail_times -= 1
            raise OSError(10048, 'address already in use')

    def listen(self, n):
        self.listening = True

    def close(self):
        pass


class _FakeSocketMod:
    AF_INET = socket.AF_INET
    SOCK_STREAM = socket.SOCK_STREAM
    SOL_SOCKET = socket.SOL_SOCKET
    SO_REUSEADDR = socket.SO_REUSEADDR
    socket = _FakeSock

    @staticmethod
    def create_connection(addr, timeout=None):
        raise ConnectionRefusedError(10061, 'refused')


# п82.1: серверный код переехал в agentd_proto — мишени патчей там
real_sock_mod = agentd_proto.socket
real_sleep = time.sleep
sleeps17 = []
_FakeSock.made = []
_FakeSock.fail_times = 2
agentd_proto.socket = _FakeSocketMod
time.sleep = lambda s: sleeps17.append(s)
try:
    s17 = agentd.server_socket(SimpleNamespace(agent_port=12345),
                               bind_retry=30.0)
    check('повторы bind: прошёл после 2 отказов',
          len(_FakeSock.made) == 3 and s17.listening)
    check('повторы bind: SO_REUSEADDR только на повторах',
          not _FakeSock.made[0].reuse
          and _FakeSock.made[1].reuse and _FakeSock.made[2].reuse)
    check('повторы bind: шаг между попытками',
          sleeps17 == [agentd.BIND_RETRY_STEP] * 2)
except Exception as e:
    print('   ', e)
    check('повторы bind: прошёл после 2 отказов', False)
    check('повторы bind: SO_REUSEADDR только на повторах', False)
    check('повторы bind: шаг между попытками', False)
finally:
    agentd_proto.socket = real_sock_mod
    time.sleep = real_sleep

# 17.4 Дедлайн: слушателя нет, bind не проходит вечно — ошибка после
#      дедлайна (бюджет), а не бесконечные повторы
_FakeSock.made = []
_FakeSock.fail_times = 10 ** 6
agentd_proto.socket = _FakeSocketMod
try:
    agentd.server_socket(SimpleNamespace(agent_port=12346),
                         bind_retry=0.0)
    check('дедлайн bind: бюджет 0 — ошибка сразу', False)
except CommandError:
    check('дедлайн bind: бюджет 0 — ошибка сразу',
          len(_FakeSock.made) == 1)
# бюджет 0.2 с, шаг запатчен в 0.05 с (п60: без реальных секунд —
# быстрый тест): попытки каждые 0.05 с, пока время не превысит бюджет —
# ошибка после дедлайна, а не бесконечные повторы
_FakeSock.made = []
real_step = agentd_proto.BIND_RETRY_STEP
agentd_proto.BIND_RETRY_STEP = 0.05
t0 = time.time()
try:
    agentd.server_socket(SimpleNamespace(agent_port=12346),
                         bind_retry=0.2)
    check('дедлайн bind: бюджет выдержан — ошибка', False)
except CommandError:
    check('дедлайн bind: бюджет выдержан — ошибка',
          4 <= len(_FakeSock.made) <= 8 and time.time() - t0 < 2.0)
finally:
    agentd_proto.socket = real_sock_mod
    agentd_proto.BIND_RETRY_STEP = real_step

# 17.5 Константы повторов: бюджет покрывает TIME_WAIT этой машины
#      (подтверждено ≥1 мин), шаг — секунды
check('константы повторов bind',
      agentd.BIND_RETRY_SEC >= 30.0 and 0 < agentd.BIND_RETRY_STEP <= 2.0)

# 17.6 Сбой запуска до главного цикла — traceback в journal.log: у
#      detached-дочки stdio — /dev/null, без записи в лог сбой старта
#      тих (перезапуск «съедал» демона — инцидент 2026-12-19)
import logging

cap17 = []


class _Capture17(logging.Handler):
    def emit(self, record):
        cap17.append(record)


log17 = logging.getLogger('tg_cli')
h17 = _Capture17()
log17.addHandler(h17)
real_daemon_cls17 = agentd.AgentDaemon


class _BoomDaemon:
    def __init__(self, *a, **kw):
        pass

    def run(self):
        raise OSError(10048, 'имитация: bind не прошёл (TIME_WAIT)')


agentd.AgentDaemon = _BoomDaemon
(TMP / 'cfg17.json').write_text(json.dumps(
    {'token': 'x', 'agent_port': free_port(),
     'owner_id': '42'}), encoding='utf-8')
ctx17 = SimpleNamespace(config=Config(str(TMP / 'cfg17.json')),
                        api=FakeApi(), exit_code=0)
raised17 = False
try:
    commands_mod._agent_serve(ctx17, [], None)
except OSError:
    raised17 = True
finally:
    agentd.AgentDaemon = real_daemon_cls17
    log17.removeHandler(h17)
check('сбой запуска: исключение продублировано наверх', raised17)
check('сбой запуска: traceback в journal.log',
      any(r.levelno >= logging.ERROR
          and 'сбой запуска' in r.getMessage()
          and r.exc_info is not None for r in cap17))

# 18. фича 2026-12-22: отчёт о перезапуске в чат бота — демон с
#     restart_report_from шлёт отчёт в чат подтверждения (личка
#     первого админа): «pid старого → pid новый, версия»; без
#     флага — тишина; сбой отправки — warning в лог (демон не
#     падает); проводка _agent_serve: флаг → конструктор демона
#     (restart_report_from), потреблён из environ

class _ReportApi:
    def __init__(self, boom=False):
        self.sent = []
        self.boom = boom

    def get_updates(self, **kw):
        time.sleep(0.05)
        return []

    def send_message(self, chat, text, **kw):
        if self.boom:
            raise OSError('сеть отвалилась')
        self.sent.append((chat, text))
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


class _ReportCtx:
    def __init__(self, boom=False):
        self.config = cfg
        self.api = _ReportApi(boom=boom)
        self.demo = False
        self.backend = 'bot'
        self.token_override = None


d18 = agentd.AgentDaemon(_ReportCtx(), None, 'allow',
                         start=agentd.StartOpts(restart_report_from='111'))
d18._report_restart()
check('отчёт: ушёл в чат админа',
      len(d18.ctx.api.sent) == 1
      and d18.ctx.api.sent[0][0] == cfg.owner_id)
note18 = d18.ctx.api.sent[0][1] if d18.ctx.api.sent else ''
check('отчёт: формат — pid старого → pid новый + версия',
      f'Демон перезапущен: pid 111 → pid {os.getpid()}' in note18
      and f'версия v{agentd.__version__}' in note18)
d18b = agentd.AgentDaemon(_ReportCtx(), None, 'allow')
d18b._report_restart()
check('отчёт: без флага — ничего не отправлено',
      len(d18b.ctx.api.sent) == 0)
cap18 = []


class _Capture18(logging.Handler):
    def emit(self, record):
        cap18.append(record)


log18 = logging.getLogger('tg_cli')
h18 = _Capture18()
log18.addHandler(h18)
try:
    d18c = agentd.AgentDaemon(_ReportCtx(boom=True), None, 'allow',
                              start=agentd.StartOpts(restart_report_from='111'))
    d18c._report_restart()
    raised18 = False
except Exception:
    raised18 = True
finally:
    log18.removeHandler(h18)
check('отчёт: сбой отправки — демон не падает', raised18 is False)
check('отчёт: сбой отправки — warning в лог',
      any(r.levelno >= logging.WARNING
          and 'отчёт о перезапуске' in r.getMessage()
          for r in cap18))
# проводка _agent_serve: флаг → конструктор демона; потреблён из
# environ (тот же паттерн, что фикс 2026-12-18 для RESTART_WAIT_ENV)
real_wait18 = agentd.wait_port_free
real_daemon_cls18 = agentd.AgentDaemon
agentd.wait_port_free = lambda port, timeout=None: True


class FakeDaemonCls18:
    kw = {}

    def __init__(self, *a, **kw):
        FakeDaemonCls18.kw = kw

    def run(self):
        pass


agentd.AgentDaemon = FakeDaemonCls18
os.environ[agentd.RESTART_REPORT_ENV] = '111'
consumed18 = None
try:
    commands_mod._agent_serve(ctx13, [], None)
    # Захват до safety-pop в finally: проверка должна падать без проводки
    consumed18 = agentd.RESTART_REPORT_ENV not in os.environ
finally:
    os.environ.pop(agentd.RESTART_REPORT_ENV, None)
    agentd.wait_port_free = real_wait18
    agentd.AgentDaemon = real_daemon_cls18
st18 = FakeDaemonCls18.kw.get('start')
check('отчёт: _agent_serve передаёт флаг демону '
      '(restart_report_from)',
      st18 is not None and st18.restart_report_from == '111')
check('отчёт: флаг потреблён из environ', consumed18 is True)

# 19. п105 (решение владельца 2026-12-24): handshake перед стопом
#     старого демона — замена умерла: перезапуск отменяется, старый
#     демон продолжает работу (уведомление в чат админа); жива —
#     стоп как раньше (после grace); стабы без poll() — без проверок

class _Proc19:
    """Фейковая замена демона: poll() — скрипт кодов возврата
    (None — жив; список исчерпан — жив)."""

    def __init__(self, codes):
        self._codes = list(codes)
        self.pid = 4242

    def poll(self):
        return self._codes.pop(0) if self._codes else None


class _AbortApi19:
    def __init__(self, boom=False):
        self.sent = []
        self.boom = boom

    def get_updates(self, **kw):
        time.sleep(0.05)
        return []

    def send_message(self, chat, text, **kw):
        if self.boom:
            raise OSError('сеть отвалилась')
        self.sent.append((chat, text))
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


class _AbortCtx19:
    def __init__(self, boom=False, config=None):
        self.config = config if config is not None else cfg
        self.api = _AbortApi19(boom=boom)
        self.demo = False
        self.backend = 'bot'
        self.token_override = None


# 19.1 Замена умерла во время дренажа — отмена: старый демон жив,
#      флаг сброшен, уведомление в чат админа с кодом возврата
d19 = agentd.AgentDaemon(_AbortCtx19(), None, 'allow')
d19._run._drain_timeout = 0.3
d19._restart._restart_handshake_grace = 0.5
d19._turn._harness_busy = True            # дренаж держит
d19._restart._restarting = True
d19._restart._restart_proc = _Proc19([1])    # замена уже мертва
t19 = threading.Thread(target=d19._restart_stop, daemon=True)
t19.start()
t19.join(timeout=5.0)
check('п105: замена умерла — стоп не случился',
      not d19.stop_event.is_set())
check('п105: перезапуск отменён — флаг _restarting сброшен',
      d19._restart._restarting is False and d19._restart._restart_proc is None)
check('п105: уведомление в чат админа (код возврата)',
      len(d19.ctx.api.sent) == 1
      and d19.ctx.api.sent[0][0] == cfg.owner_id
      and 'Перезапуск не удался' in d19.ctx.api.sent[0][1]
      and 'код возврата 1' in d19.ctx.api.sent[0][1])

# 19.2 Замена жива (poll — None): после grace стоп как раньше
d19b = agentd.AgentDaemon(_AbortCtx19(), None, 'allow')
d19b._run._drain_timeout = 0.2
d19b._restart._restart_handshake_grace = 0.4
d19b._restart._restarting = True
d19b._restart._restart_proc = _Proc19([])
t19b = threading.Thread(target=d19b._restart_stop, daemon=True)
t19b.start()
t19b.join(timeout=5.0)
check('п105: замена жива — стоп после grace',
      d19b.stop_event.is_set())
check('п105: замена жива — уведомлений нет',
      len(d19b.ctx.api.sent) == 0)

# 19.3 Смерть внутри окна grace (жив, жив, умер) — отмена
d19c = agentd.AgentDaemon(_AbortCtx19(), None, 'allow')
d19c._run._drain_timeout = 0.1
d19c._restart._restart_handshake_grace = 1.5
d19c._restart._restarting = True
d19c._restart._restart_proc = _Proc19([None, None, 3])
t19c = threading.Thread(target=d19c._restart_stop, daemon=True)
t19c.start()
t19c.join(timeout=5.0)
check('п105: смерть в окне grace — отмена',
      not d19c.stop_event.is_set() and d19c._restart._restarting is False)
check('п105: смерть в окне grace — уведомление (код 3)',
      len(d19c.ctx.api.sent) == 1
      and 'код возврата 3' in d19c.ctx.api.sent[0][1])

# 19.4 Сбой отправки уведомления — демон не падает, warning в лог
cap19 = []


class _Capture19(logging.Handler):
    def emit(self, record):
        cap19.append(record)


log19 = logging.getLogger('tg_cli')
h19 = _Capture19()
log19.addHandler(h19)
d19d = agentd.AgentDaemon(_AbortCtx19(boom=True), None, 'allow')
d19d._run._drain_timeout = 0.1
d19d._restart._restarting = True
d19d._restart._restart_proc = _Proc19([5])
raised19 = False
try:
    d19d._restart_stop()      # прямой вызов: дренаж мгновенный
except Exception:
    raised19 = True
finally:
    log19.removeHandler(h19)
check('п105: сбой отправки — демон не падает', raised19 is False)
check('п105: сбой отправки — warning в лог',
      any(r.levelno >= logging.WARNING
          and 'перезапуск отменён' in r.getMessage()
          for r in cap19))
check('п105: сбой отправки — отмена держится',
      not d19d.stop_event.is_set())

# 19.5 Админы не настроены — _confirm_chat None: warning, без падения
p19e = TMP / 'cfg19e.json'
p19e.write_text(json.dumps({'token': 'X',
                            'agent_port': free_port()}), encoding='utf-8')
d19e = agentd.AgentDaemon(_AbortCtx19(config=Config(str(p19e))),
                          None, 'allow')
d19e._run._drain_timeout = 0.1
d19e._restart._restarting = True
d19e._restart._restart_proc = _Proc19([6])
raised19e = False
try:
    d19e._restart_stop()
except Exception:
    raised19e = True
check('п105: админы не настроены — без падения', raised19e is False)
check('п105: админы не настроены — отмена держится, отправки нет',
      not d19e.stop_event.is_set() and d19e._restart._restarting is False
      and len(d19e.ctx.api.sent) == 0)

# 19.6 Стаб без poll() — проверок нет, стоп как раньше
#      (стабы старых тестов: объекты только с pid)
d19f = make_daemon()
d19f._run._drain_timeout = 0.1
d19f._restart._restart_proc = type('P', (), {'pid': 1})()
raised19f = False
try:
    d19f._restart_stop()
except Exception:
    raised19f = True
check('п105: стаб без poll — без падения, стоп как раньше',
      raised19f is False and d19f.stop_event.is_set())

# 19.7 После отмены — повторный restart работает (флаг сброшен)
d19._turn._harness_busy = False
agentd.spawn_detached = fake_spawn
try:
    r19 = d19.op_restart({'continue': False})
    check('п105: после отмены — повторный restart работает',
          r19.get('restarting') is True)
finally:
    agentd.spawn_detached = real_spawn

# 20. п104′ (решение владельца 2026-12-25): перезапуск с продолжением
#     — аргумент continue: ключ сессии вызывающего хода едет в ENV
#     (RESTART_CONT_ENV), новый демон на старте инжектит в его очередь
#     «продолжай работу» (_inject_continuation); без флага — тихий
#     перезапуск. Цель: сессия хода (личный чат — chat_id, групповой —
#     «chat:author»); без контекста хода — личка владельца

# 20.1 continue=True в контексте хода — цель: ключ сессии
d20 = make_daemon()
d20._turn_ctx._harness_chat = '555'
d20._turn_ctx._harness_session_key = '555:777'
agentd.spawn_detached = fake_spawn
try:
    r20 = d20.op_restart({'continue': True})
finally:
    agentd.spawn_detached = real_spawn
env20 = spawned.get('args', (None, None, {}))[2] or {}
check('п104′: continue=True — RESTART_CONT_ENV = ключ сессии хода',
      env20.get(agentd.RESTART_CONT_ENV) == '555:777')
check('п104′: квитанция содержит continuation',
      r20.get('continuation') == '555:777')

# 20.2 Без контекста хода (сокет/CLI) — фолбэк: личка владельца
d20b = make_daemon()
agentd.spawn_detached = fake_spawn
try:
    r20b = d20b.op_restart({'continue': True})
finally:
    agentd.spawn_detached = real_spawn
env20b = spawned.get('args', (None, None, {}))[2] or {}
check('п104′: без контекста хода — цель личка владельца (owner_id)',
      env20b.get(agentd.RESTART_CONT_ENV) == cfg.owner_id
      and r20b.get('continuation') == cfg.owner_id)

# 20.3 continue=False/нет — тихий перезапуск: флага нет
d20c = make_daemon()
agentd.spawn_detached = fake_spawn
try:
    r20c = d20c.op_restart({'continue': False})
finally:
    agentd.spawn_detached = real_spawn
env20c = spawned.get('args', (None, None, {}))[2] or {}
check('п104′: continue=False — без RESTART_CONT_ENV',
      agentd.RESTART_CONT_ENV not in env20c
      and r20c.get('continuation') is None)

# 20.4 continue не-булевый — ошибка
d20d = make_daemon()
try:
    d20d.op_restart({'continue': 'да'})
    check('п104′: continue не-булевый — ошибка', False)
except CommandError as e:
    check('п104′: continue не-булевый — ошибка',
          'логический' in str(e))

# 20.5 Владелец не задан и контекста нет — тихий рестарт, warning
p20i = TMP / 'cfg20i.json'
p20i.write_text(json.dumps({'token': 'X',
                            'agent_port': free_port()}),
                encoding='utf-8')
d20i = agentd.AgentDaemon(
    SimpleNamespace(config=Config(str(p20i)), api=FakeApi(),
                    demo=False, backend='bot', token_override=None),
    None, 'allow')
agentd.spawn_detached = fake_spawn
try:
    r20i = d20i.op_restart({'continue': True})
finally:
    agentd.spawn_detached = real_spawn
env20i = spawned.get('args', (None, None, {}))[2] or {}
check('п104′: цель не определена — тихий перезапуск, без флага',
      agentd.RESTART_CONT_ENV not in env20i
      and r20i.get('continuation') is None)

# 20.6 _inject_continuation: флаг есть — запись в очередь (маркер,
#      admin=True, pid старого→новый); составной ключ — group+автор
d20e = make_daemon()
d20e._core.harness = object()      # стаб «харнес включён»
d20e._turn._harness_q = queue.Queue()
d20e._restart._restart_continue_chat = '555'
d20e._restart._restart_report_from = '111'
d20e._inject_continuation()
chat20, ev20 = d20e._turn._harness_q.get_nowait()
check('п104′: инжект — чат + запись «продолжай работу»',
      chat20 == '555'
      and ev20['text'].startswith(agentd.RESTART_CONT_MARK)
      and 'pid 111 →' in ev20['text']
      and 'продолжай работу' in ev20['text']
      and ev20.get('admin') is True)
d20e2 = make_daemon()
d20e2._core.harness = object()
d20e2._turn._harness_q = queue.Queue()
d20e2._restart._restart_continue_chat = '-100:42'
d20e2._inject_continuation()
chat20b, ev20b = d20e2._turn._harness_q.get_nowait()
check('п104′: инжект — групповой ключ разобран (chat_id + автор)',
      chat20b == '-100' and ev20b.get('author_id') == '42'
      and ev20b.get('chat_type') == 'group')
# Без флага — очередь пуста
d20f = make_daemon()
d20f._turn._harness_q = queue.Queue()
d20f._inject_continuation()
check('п104′: без флага — очередь пуста', d20f._turn._harness_q.empty())
# Харнес выключен — warning, без падения
cap20 = []


class _Capture20(logging.Handler):
    def emit(self, record):
        cap20.append(record)


log20 = logging.getLogger('tg_cli')
h20 = _Capture20()
log20.addHandler(h20)
d20g = make_daemon()
d20g._restart._restart_continue_chat = '555'
raised20 = False
try:
    d20g._inject_continuation()
except Exception:
    raised20 = True
finally:
    log20.removeHandler(h20)
check('п104′: харнес выключен — без падения, warning в лог',
      raised20 is False
      and any(r.levelno >= logging.WARNING
              and 'запись потеряна' in r.getMessage()
              for r in cap20))

# 20.7 Проводка _agent_serve: флаг → конструктор демона
#      (restart_continue_chat), потреблён из environ
agentd.wait_port_free = lambda port, timeout=None: True


class FakeDaemonCls20:
    kw = {}

    def __init__(self, *a, **kw):
        FakeDaemonCls20.kw = kw

    def run(self):
        pass


real_daemon_cls20 = agentd.AgentDaemon
agentd.AgentDaemon = FakeDaemonCls20
os.environ[agentd.RESTART_CONT_ENV] = '555'
consumed20 = None
try:
    commands_mod._agent_serve(ctx13, [], None)
    # Захват до safety-pop в finally: проверка должна падать без проводки
    consumed20 = agentd.RESTART_CONT_ENV not in os.environ
finally:
    os.environ.pop(agentd.RESTART_CONT_ENV, None)
    agentd.wait_port_free = real_wait
    agentd.AgentDaemon = real_daemon_cls20
st20 = FakeDaemonCls20.kw.get('start')
check('п104′: _agent_serve передаёт флаг демону '
      '(restart_continue_chat)',
      st20 is not None and st20.restart_continue_chat == '555')
check('п104′: флаг потреблён из environ', consumed20 is True)

# 20.8 Схема тула: continue — булев и ОБЯЗАТЕЛЬНЫЙ (п141:
#      required); вызов модели _harness_tool('restart',
#      {'continue': True}) — цель из хода
schema20 = next(t for t in agentd.HARNESS_TOOL_SCHEMAS
                if t['function']['name'] == 'restart')
params20 = schema20['function']['parameters']
check('п104′+п141: схема — continue булев, ОБЯЗАТЕЛЬНЫЙ (required)',
      params20['properties'].get('continue', {}).get('type') == 'boolean'
      and 'continue' in params20.get('required', []))
d20h = make_daemon()
d20h._turn_ctx._harness_chat = '555'
agentd.spawn_detached = fake_spawn
try:
    r20h = d20h._harness_tool('restart', {'continue': True})
finally:
    agentd.spawn_detached = real_spawn
check('п104′: _harness_tool restart continue=True — цель из хода',
      r20h.get('restarting') is True and r20h.get('continuation') == '555')

# 21. п141: CLI agent restart передаёт continue=False явно
#      (аргумент обязательный; CLI-рестарт тихий — отчёт о замене
#      приходит как раньше)
import io
from contextlib import redirect_stdout

real_client21 = agentd.client_call
cap21 = {}


def fake_client21(config, op, params=None, timeout=None):
    cap21['op'] = op
    cap21['params'] = params
    return {'pid': 111, 'child_pid': 222, 'port': 333, 'drain_sec': 444}


agentd.client_call = fake_client21
try:
    buf21 = io.StringIO()
    with redirect_stdout(buf21):
        commands_mod._agent_restart(SimpleNamespace(config=cfg), [], None)
finally:
    agentd.client_call = real_client21
receipt21 = json.loads(buf21.getvalue())
check('п141: CLI agent restart — continue=False явно',
      cap21.get('params') == {'continue': False}
      and receipt21.get('ok') is True and receipt21.get('pid') == 111)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

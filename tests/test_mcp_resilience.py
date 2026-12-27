# -*- coding: utf-8 -*-
"""Юнит-тесты живучести MCP (tg_cli/mcp.py + agentd, HARNESS.md
«MCP: план поддержки», фаза 4).

Матрица: числа backoff (холодный старт 2с × 4ⁿ, 6 попыток и
капитуляция; реконнект 1/2/4/8 с, потолок 10 — числа opencode
resilience.ts); отложенные тулзы mcp-config.jsonc (JSONC: чтение
до соединений с комментариями, TTL 30 дней, битый файл, сохранение
при успехе с хирургией — комментарии выживают, disabled не
воскрешает, одновременная запись двух серверов; п124 — миграция
из harness.mcp.json);
вызов лежащего сервера — честная ошибка модели; капитуляция после
N попыток; реконнект после смерти сервера; grace хода (медленный
сервер не блокирует сессию); остановка при дренаже (супервайзеры
не восстают, в логе запись «остановлен»); интеграция: ход с
медленным сервером проходит,
agent status содержит mcp-блок.

Фейковый MCP-сервер — скрипт JSON-RPC по stdio (режимы: ok, slow —
handshake 3 с). Сети нет, живой ~/.tg_cli не трогаётся.
Запуск: python test_mcp_resilience.py (cwd не важен).
"""
import json
import logging
import os
import shutil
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

from tg_cli import agentd
from tg_cli import jsonc
from tg_cli import mcp as mcp_mod
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli.logging_setup import get_logger
from tg_cli.mcp import McpManager, McpManagerOpts
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_mcp_resilience'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir()

FAKE = TMP / 'fake_resilience_server.py'
FAKE.write_text('''# -*- coding: utf-8 -*-
"""Фейковый MCP-сервер для тестов живучести (stdio JSON-RPC)."""
import json
import os
import sys
import time

MODE = os.environ.get('FAKE_MCP_MODE', 'ok')


def send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + '\\n')
    sys.stdout.flush()


def recv():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)


def tool(name):
    return {'name': name, 'description': 'тул ' + name,
            'inputSchema': {'type': 'object', 'properties': {}}}


while True:
    msg = recv()
    method = msg.get('method')
    rid = msg.get('id')
    if method == 'initialize':
        if MODE == 'slow':
            time.sleep(3)   # медленный handshake — тест grace
        send({'jsonrpc': '2.0', 'id': rid,
              'result': {'protocolVersion': '2025-03-26',
                         'capabilities': {'tools': {}},
                         'serverInfo': {'name': 'fake-res',
                                        'version': '0'}}})
    elif method == 'notifications/initialized':
        pass
    elif method == 'tools/list':
        send({'jsonrpc': '2.0', 'id': rid,
              'result': {'tools': [tool('echo'), tool('crash')]}})
    elif method == 'tools/call':
        params = msg.get('params') or {}
        if params.get('name') == 'crash':
            os._exit(1)
        send({'jsonrpc': '2.0', 'id': rid,
              'result': {'content': [{'type': 'text', 'text': 'ок'}]}})
    elif rid is not None:
        send({'jsonrpc': '2.0', 'id': rid,
              'error': {'code': -32601, 'message': 'Method not found'}})
''', encoding='utf-8')

failures = []


def check(name, cond):
    print(('[ok]  ' if cond else '[FAIL]') + ' ' + name)
    if not cond:
        failures.append(name)


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


# 1. Числа backoff (чистые функции; числа — opencode resilience.ts)
check('холодный backoff: 2с × 4ⁿ',
      [mcp_mod.cold_retry_delay(k) for k in range(1, 6)]
      == [2.0, 8.0, 32.0, 128.0, 512.0])
check('холодный backoff: первая попытка — без ожидания',
      mcp_mod.cold_retry_delay(0) == 0.0)
check('холодный backoff: капитуляция после COLD_ATTEMPTS',
      mcp_mod.cold_retry_delay(mcp_mod.COLD_ATTEMPTS) is None
      and mcp_mod.COLD_ATTEMPTS == 6)
check('реконнект: 1/2/4/8 с, потолок 10',
      [mcp_mod.lost_retry_delay(k) for k in range(1, 7)]
      == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0])


# 2. Отложенные тулзы: чтение до соединений, TTL, вызов лежащего
tools = [{'name': 'echo', 'description': 'эхо',
          'inputSchema': {'type': 'object', 'properties': {}}}]
now = time.time()
RET = TMP / 'mcp-config.jsonc'
# п124: файл — JSONC; комментарий в файле не мешает чтению
RET.write_text('// отложенные тулзы (тест JSONC)\n'
               + json.dumps(
                   {'live': {'tools': tools, 'ts': now},
                    'stale': {'tools': tools,
                              'ts': now - 31 * 86400}}),
               encoding='utf-8')
sink = []
mgr = McpManager({'live': {'command': ['tgcli-нет']},
                  'stale': {'command': ['tgcli-нет']}},
                 opts=McpManagerOpts(retained_path=RET, sink=sink))
check('retained: JSONC (комментарии) — схемы видны до соединений, '
      'протухшее выбито',
      [s['function']['name'] for s in sink] == ['mcp__live__echo'])
try:
    mgr.call('mcp__live__echo', {})
    check('retained: вызов лежащего сервера — честная ошибка', False)
except CommandError as e:
    check('retained: вызов лежащего сервера — честная ошибка',
          'не подключён' in str(e))
mgr.stop_all()

RET.write_text('-totalный мусор {{{', encoding='utf-8')
mgr = McpManager({}, opts=McpManagerOpts(retained_path=RET))
check('retained: битый файл — пусто, без падения',
      mgr.tool_count == 0)
mgr.stop_all()

# 2b. disabled-сервер: схемы из отложенных тулзов не воскрешаем
RET3 = TMP / 'retained_disabled.json'
RET3.write_text(json.dumps(
    {'off': {'tools': tools, 'ts': now},
     'a': {'tools': tools, 'ts': now}}), encoding='utf-8')
sink = []
mgr = McpManager({'off': {'command': ['tgcli-нет'], 'disabled': True},
                  'a': {'command': ['tgcli-нет']}},
                 opts=McpManagerOpts(retained_path=RET3, sink=sink))
check('retained: disabled-сервер — схемы не воскрешаем',
      [s['function']['name'] for s in sink] == ['mcp__a__echo'])
mgr.stop_all()

# 2c. Два сервера подключаются одновременно: записи ОБЕИХ в файле
# (read-modify-write под локом — иначе записи затираются)
RET4 = TMP / 'retained_two.json'
sink = []
mgr = McpManager({'srv1': {'command': [sys.executable, str(FAKE)]},
                  'srv2': {'command': [sys.executable, str(FAKE)]}},
                 opts=McpManagerOpts(retained_path=RET4, sink=sink))
mgr.start_all()
ok = wait_for(lambda: mgr.tool_count == 4, timeout=15)
data = jsonc.loads(RET4.read_text(encoding='utf-8')) \
    if RET4.exists() else {}
check('retained: одновременные подключения — обе записи в файле',
      ok and sorted(data) == ['srv1', 'srv2'])
mgr.stop_all()

# 2d. п124: миграция старого кэша (harness.mcp.json → mcp-config.jsonc):
# нового файла нет, старый есть — содержимое переформатировано и
# перенесено; чтение с TTL как обычно
mig_dir = TMP / 'mig'
mig_dir.mkdir()
old_ret = mig_dir / 'harness.mcp.json'
new_ret = mig_dir / 'mcp-config.jsonc'
now2 = time.time()
old_ret.write_text(json.dumps(
    {'live': {'tools': tools, 'ts': now2},
     'stale': {'tools': tools, 'ts': now2 - 31 * 86400}}),
    encoding='utf-8')
sink = []
mgr = McpManager({'live': {'command': ['tgcli-нет']}},
                 opts=McpManagerOpts(retained_path=new_ret, sink=sink))
mig = jsonc.loads(new_ret.read_text(encoding='utf-8')) \
    if new_ret.is_file() else {}
check('миграция: старый файл → новый (indent, данные и ts целы)',
      not old_ret.exists() and new_ret.is_file()
      and sorted(mig) == ['live', 'stale']
      and abs(mig.get('live', {}).get('ts', 0) - now2) < 120)
check('миграция: чтение с TTL — свежая схема видна до соединений',
      [s['function']['name'] for s in sink] == ['mcp__live__echo'])
mgr.stop_all()

# 3. Отложенные тулзы: сохранение при удачном подключении
RET2 = TMP / 'retained_save.json'
sink = []
mgr = McpManager({'fake': {'command': [sys.executable, str(FAKE)]}},
                 opts=McpManagerOpts(retained_path=RET2, sink=sink))
mgr.start_all()
check('retained: сохранены тулы успешного списка',
      wait_for(lambda: RET2.exists(), timeout=10))
data = jsonc.loads(RET2.read_text(encoding='utf-8'))
check('retained: структура записи {tools, ts}',
      isinstance(data.get('fake'), dict)
      and [t['name'] for t in data['fake']['tools']] == ['echo', 'crash']
      and data['fake']['ts'] > time.time() - 60)
check('retained: тулы подключённого сервера в реестре',
      wait_for(lambda: mgr.tool_count == 2, timeout=10))
mgr.stop_all()

# 3b. п124: запись — хирургическая (JSONC): комментарий владельца в
# неизменённом фрагменте выживает, новый сервер добавляется
RET5 = TMP / 'retained_jsonc.jsonc'
RET5.write_text('{\n  // комментарий владельца\n  "a": '
                + json.dumps({'tools': tools, 'ts': now}) + '\n}\n',
                encoding='utf-8')
sink = []
mgr = McpManager({'fake': {'command': [sys.executable, str(FAKE)]}},
                 opts=McpManagerOpts(retained_path=RET5, sink=sink))
mgr.start_all()
ok = wait_for(lambda: RET5.exists()
              and '"fake"' in RET5.read_text(encoding='utf-8'),
              timeout=10)
text5 = RET5.read_text(encoding='utf-8')
check('JSONC: хирургическая запись — комментарий выжил, сервер добавлен',
      ok and '// комментарий владельца' in text5
      and sorted(jsonc.loads(text5)) == ['a', 'fake'])
mgr.stop_all()


# 4. Холодный backoff и капитуляция (константы ускорены под тест)
old_backoff = mcp_mod.COLD_BACKOFF
old_attempts = mcp_mod.COLD_ATTEMPTS
mcp_mod.COLD_BACKOFF = (0.05, 0.05, 0.05, 0.05, 0.05)
mcp_mod.COLD_ATTEMPTS = 3
try:
    mgr = McpManager({'bad': {'command': ['tgcli-нет-xyz']}})
    mgr.start_all()
    ok = wait_for(lambda: 'bad' in mgr.failed, timeout=10)
    time.sleep(0.4)   # все 3 попытки с паузами 0.05 к этому моменту закончились
    st1 = mgr.status().get('bad', {}).get('status')
    time.sleep(0.4)
    st2 = mgr.status().get('bad', {}).get('status')
    check('капитуляция: статус failed и попытки не продолжаются',
          ok and st1 == 'failed' and st2 == 'failed')
    mgr.stop_all()
finally:
    mcp_mod.COLD_BACKOFF = old_backoff
    mcp_mod.COLD_ATTEMPTS = old_attempts


# 5. Реконнект после смерти сервера
sink = []
mgr = McpManager({'fake': {'command': [sys.executable, str(FAKE)]}},
                 opts=McpManagerOpts(sink=sink))
mgr.start_all()
check('реконнект: сервер подключён',
      wait_for(lambda: mgr.tool_count == 2, timeout=10))
try:
    mgr.call('mcp__fake__crash', {})
except CommandError:
    pass    # сервер умер посреди вызова — ожидаемо
check('реконнект: связь восстановилась',
      wait_for(lambda: mgr.status().get('fake', {}).get('status')
               == 'connected' and mgr.tool_count == 2, timeout=15))
mgr.stop_all()


# 6. Grace хода: медленный сервер не блокирует сессию
sink = []
mgr = McpManager({'slow': {'command': [sys.executable, str(FAKE)],
                           'env': {'FAKE_MCP_MODE': 'slow'}}},
                 opts=McpManagerOpts(sink=sink))
mgr.start_all()
t0 = time.time()
mgr.wait_grace()
elapsed = time.time() - t0
check('grace: первая попытка — ждём до 2 с', 1.5 <= elapsed < 2.6)
check('grace: сервер всё ещё подключается',
      mgr.status().get('slow', {}).get('status') == 'connecting')
check('grace: медленный сервер всё же подключился',
      wait_for(lambda: mgr.status().get('slow', {}).get('status')
               == 'connected', timeout=10))
t0 = time.time()
mgr.wait_grace()
check('grace: подключённый сервер — без ожидания',
      time.time() - t0 < 0.3)
mgr.stop_all()


# 7. Остановка при дренаже: супервайзеры не восстают; в логе —
# запись «остановлен» на каждый погашенный сервер (аудит живого
# цикла: по логам видно, что сервер остановлен при рестарте)
sink = []
mgr = McpManager({'fake': {'command': [sys.executable, str(FAKE)]}},
                 opts=McpManagerOpts(sink=sink))
mgr.start_all()
ok = wait_for(lambda: mgr.tool_count == 2, timeout=10)
client = (mgr.resolve('mcp__fake__echo') or (None, None, None))[1]
alive_before = ok and client is not None and client.alive
records = []


class _Cap(logging.Handler):
    def emit(self, record):
        records.append(record.getMessage())


cap = _Cap()
log = get_logger()
# уровень как у живого демона (setup_logging ставит INFO; в тестовом
# процессе логгер не настраивался — effective WARNING, info бы
# отбрасывался до handler'ов)
old_level = log.level
log.setLevel(logging.INFO)
log.addHandler(cap)
mgr.stop_all()
log.removeHandler(cap)
log.setLevel(old_level)
mgr.stop_all()   # идемпотентность
time.sleep(0.7)  # опрос живости (0.5 с) + backoff — не восстать ли
check('дренаж: сервер и супервайзеры остановлены',
      alive_before and not client.alive and not mgr._conc.threads
      and mgr.tool_count == 0
      and mgr.status().get('fake', {}).get('status') == 'stopped')
check('дренаж: в логе запись «остановлен» (одна на сервер)',
      [m for m in records if 'остановлен' in m]
      == ['mcp fake: остановлен'])


# 8. Интеграция: ход с медленным сервером проходит; статус — mcp-блок
ADMIN_ID = '777'
CHAT = '100'


class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({'messages': [dict(m) for m in messages],
                           'tools': tools})
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return item


def txt(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


_n_dirs = [0]


def make_daemon(mode=None):
    _n_dirs[0] += 1
    d_dir = TMP / f'resil_d{_n_dirs[0]}'
    d_dir.mkdir(exist_ok=True)
    srv = {'command': [sys.executable, str(FAKE)]}
    if mode:
        srv['env'] = {'FAKE_MCP_MODE': mode}
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID,
                'harness': {'enabled': True, 'api_key': 'k',
                            'model': 'm', 'mcp': {'slow': srv}}}
    p = d_dir / 'cfg.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False),
                 encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI()
    d = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=api),
                           {'888'}, 'allow')
    return d, api


d, api = make_daemon(mode='slow')
llm = FakeLLM([txt('ответ')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([{'update_id': 1, 'message': {
    'message_id': 1, 'date': 1700000001,
    'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
    'from': {'id': ADMIN_ID, 'first_name': 'Юзер'}, 'text': 'привет'}}])
check('демон: ход с медленным сервером прошёл (grace не блокирует)',
      wait_for(lambda: len(api.sent) == 1, timeout=10)
      and api.sent[0][1] == 'ответ')
st = d.op_status({})
check('демон: agent status — mcp-блок с сервером',
      st.get('mcp', {}).get('slow', {}).get('status')
      in ('connecting', 'connected', 'failed'))
check('демон: отложенный файл демона — mcp-config.jsonc рядом с конфигом',
      (Path(d.cfg.path).parent / 'mcp-config.jsonc').exists())
d.shutdown()

print()
if failures:
    print(f'ПРОВАЛ: {len(failures)}: {failures}')
    sys.exit(1)
print('ВСЕ ТЕСТЫ ЖИВУЧЕСТИ ПРОШЛИ')

# -*- coding: utf-8 -*-
"""Юнит-тесты MCP-клиента (tg_cli/mcp.py, HARNESS.md «MCP: план
поддержки», фаза 2).

Фейковый MCP-сервер — скрипт, говорящий JSON-RPC по stdio (реальные
трубки, реальный spawn); режимы через FAKE_MCP_MODE: ok (эхо-тул,
boom — isError, crash — смерть посреди вызова, hang — зависание),
garbage (мусор в stdout до handshake), badproto (чужая
protocolVersion), listchanged (уведомление list_changed после
initialized + второй список из двух тулов), pages (пагинация
nextCursor).

Матрица: handshake + tools/list; вызов эхо-тула; isError; смерть
сервера посреди вызова (соединение потеряно, повторный вызов —
ошибка); таймаут висящего вызова + остановка висячего сервера;
list_changed → перезапрос списка; мусор в stdout; чужая
protocolVersion; пагинация; остановка идемпотентна.

Сети нет, живой демон и реальный ~/.tg_cli не трогаются — всё во
временном каталоге. Запуск: python test_mcp.py (cwd не важен).
"""
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.mcp import McpClient, McpClientOpts, McpError

TMP = Path(tempfile.gettempdir()) / 'tgcli_mcp_test'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir()

# Фейковый MCP-сервер: JSON-RPC по stdio, режимы — FAKE_MCP_MODE
FAKE = TMP / 'fake_mcp_server.py'
FAKE.write_text('''# -*- coding: utf-8 -*-
"""Фейковый MCP-сервер для тестов (stdio JSON-RPC)."""
import json
import os
import sys
import time

MODE = os.environ.get('FAKE_MCP_MODE', 'ok')
_list_calls = 0


def send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + '\\n')
    sys.stdout.flush()


def recv():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)


def tool(name, desc):
    return {'name': name, 'description': desc,
            'inputSchema': {'type': 'object',
                            'properties': {'text': {'type': 'string'}},
                            'required': ['text']}}


if MODE == 'garbage':
    sys.stdout.write('not json\\n???<html>\\n')
    sys.stdout.flush()

while True:
    msg = recv()
    method = msg.get('method')
    rid = msg.get('id')
    if method == 'initialize':
        ver = '2024-11-05' if MODE == 'badproto' else '2025-03-26'
        send({'jsonrpc': '2.0', 'id': rid,
              'result': {'protocolVersion': ver,
                         'capabilities': {'tools': {}},
                         'serverInfo': {'name': 'fake', 'version': '0'}}})
    elif method == 'notifications/initialized':
        if MODE == 'listchanged':
            send({'jsonrpc': '2.0',
                  'method': 'notifications/tools/list_changed'})
    elif method == 'tools/list':
        _list_calls += 1
        cursor = (msg.get('params') or {}).get('cursor')
        if MODE == 'listchanged':
            tools = ([tool('echo', 'first')] if _list_calls == 1
                     else [tool('echo', 'echo'), tool('extra', 'second')])
        elif MODE == 'pages' and cursor is None:
            send({'jsonrpc': '2.0', 'id': rid,
                  'result': {'tools': [tool('echo', 'p1')],
                             'nextCursor': 'p2'}})
            continue
        elif MODE == 'pages':
            tools = [tool('extra', 'p2')]
        else:
            tools = [tool('echo', 'echo')]
        send({'jsonrpc': '2.0', 'id': rid, 'result': {'tools': tools}})
    elif method == 'tools/call':
        params = msg.get('params') or {}
        name = params.get('name')
        args = params.get('arguments') or {}
        if name == 'boom':
            send({'jsonrpc': '2.0', 'id': rid,
                  'result': {'content': [{'type': 'text', 'text': 'oops'}],
                             'isError': True}})
        elif name == 'crash':
            sys.stderr.write('падаю (тест crash)\\n')
            sys.stderr.flush()
            os._exit(1)
        elif name == 'hang':
            time.sleep(60)
            send({'jsonrpc': '2.0', 'id': rid, 'result': {}})
        else:
            send({'jsonrpc': '2.0', 'id': rid,
                  'result': {'content': [{'type': 'text',
                                          'text': str(args.get('text'))}]}})
    elif rid is not None:
        send({'jsonrpc': '2.0', 'id': rid,
              'error': {'code': -32601, 'message': 'Method not found'}})
''', encoding='utf-8')

failures = []


def check(name, cond):
    print(('[ok]  ' if cond else '[FAIL]') + ' ' + name)
    if not cond:
        failures.append(name)


def make_client(mode, **kw):
    return McpClient('fake', [sys.executable, str(FAKE)],
                     opts=McpClientOpts(env={'FAKE_MCP_MODE': mode}, **kw))


# 1. Handshake + tools/list
c = make_client('ok')
c.start()
check('handshake: тул echo получен', len(c.tools) == 1
      and c.tools[0]['name'] == 'echo')
check('handshake: сервер жив', c.alive)
c.stop()
check('stop: сервер остановлен', not c.alive)
c.stop()   # идемпотентность
check('stop: повтор идемпотентен', True)

# 2. Вызов эхо-тула
c = make_client('ok')
c.start()
res = c.call_tool('echo', {'text': 'привет'})
check('вызов эхо: текст вернулся',
      res['content'][0]['text'] == 'привет')
c.stop()

# 3. isError в результате (интерпретация — фаза 3; клиент отдаёт как есть)
c = make_client('ok')
c.start()
res = c.call_tool('boom')
check('isError: результат отдан как есть', res.get('isError') is True)
c.stop()

# 4. Смерть сервера посреди вызова: соединение потеряно, повтор — ошибка
c = make_client('ok')
c.start()
try:
    c.call_tool('crash')
    check('crash: вызов упал McpError', False)
except McpError as e:
    check('crash: вызов упал McpError', 'потеряно' in str(e))
check('crash: клиент мёртв', not c.alive)
try:
    c.call_tool('echo', {'text': 'x'})
    check('crash: повторный вызов — ошибка', False)
except McpError:
    check('crash: повторный вызов — ошибка', True)
c.stop()

# 5. Таймаут висящего вызова; остановка висящего сервера
c = make_client('ok', call_timeout=1)
c.start()
t0 = time.time()
try:
    c.call_tool('hang')
    check('hang: таймаут сработал', False)
except McpError as e:
    check('hang: таймаут сработал', 'не ответил' in str(e))
check('hang: таймаут в пределах секунды+запас', time.time() - t0 < 5)
c.stop()
check('hang: висячий сервер остановлен', not c.alive)

# 6. tools/list_changed → перезапрос списка в отдельном потоке
c = make_client('listchanged')
c.start()
deadline = time.time() + 5
while time.time() < deadline and len(c.tools) < 2:
    time.sleep(0.1)
check('list_changed: список обновлён до двух тулов', len(c.tools) == 2)
c.stop()

# 7. Мусор в stdout до handshake — клиент жив
c = make_client('garbage')
c.start()
check('garbage: handshake сквозь мусор', len(c.tools) == 1)
c.stop()

# 8. Чужая protocolVersion — принимаем как есть (старт прошёл)
c = make_client('badproto')
c.start()
check('badproto: старт прошёл', len(c.tools) == 1)
c.stop()

# 9. Пагинация tools/list (nextCursor)
c = make_client('pages')
c.start()
names = sorted(t['name'] for t in c.tools)
check('пагинация: собраны обе страницы', names == ['echo', 'extra'])
c.stop()

# 10. Ошибка запуска: команда не существует
c = McpClient('нет', ['tgcli-нет-такого-сервера-xyz'])
try:
    c.start()
    check('запуск: нет команды — McpError', False)
except McpError as e:
    check('запуск: нет команды — McpError', 'не удалось запустить' in str(e))
check('запуск: после отказа клиент не жив', not c.alive)

print()
if failures:
    print(f'ПРОВАЛ: {len(failures)}: {failures}')
    sys.exit(1)
print('ВСЕ ЮНИТ-ТЕСТЫ ПРОШЛИ')

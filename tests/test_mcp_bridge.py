# -*- coding: utf-8 -*-
"""Юнит-тесты моста MCP к харнесу (tg_cli/mcp.py + agentd, HARNESS.md
«MCP: план поддержки», фаза 3).

Матрица: санитизация имён (всё кроме [a-zA-Z0-9_-] → «_»; лимит 64 —
усечка с хвостом-хэшем; разделитель «__» — foo+bar_baz не сливается
с foo_bar+baz); конвертация результата (text-блоки склеиваются,
не-текст — флаг); McpManager (схемы в формате OpenAI, inputSchema
как есть, sink — копия на месте, модульный список не мутируется,
disabled пропускается, отказ запуска не останавливает остальные,
коллизия имён после санитизации — тул пропущен); диспетчер демона
(админ вызывает echo; isError и смерть сервера посреди вызова —
строка ошибки модели, цикл жив; неизвестное имя — ошибка;
не-админу — схемы не передаются и вызов запрещён); list_changed —
схемы обновлены в копии демона; shutdown — MCP-дочки остановлены.

Фейковый MCP-сервер — скрипт JSON-RPC по stdio (FAKE_MCP_MODE:
ok — тулы echo/boom/crash, listchanged — уведомление после
initialized + второй список). Сети нет, живой ~/.tg_cli не
трогается. Запуск: python test_mcp_bridge.py (cwd не важен).
"""
import json
import os
import re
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
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli.mcp import (MCP_NAME_MAX, McpManager, McpManagerOpts,
                        mcp_tool_name, result_text, sanitize_name)
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_mcp_bridge'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir()

# Фейковый MCP-сервер: JSON-RPC по stdio; режим — FAKE_MCP_MODE
FAKE = TMP / 'fake_bridge_server.py'
FAKE.write_text('''# -*- coding: utf-8 -*-
"""Фейковый MCP-сервер для тестов моста (stdio JSON-RPC)."""
import json
import os
import sys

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


TOOLS = [tool('echo', 'эхо текста'),
         tool('boom', 'всегда ошибка'),
         tool('crash', 'убивает сервер')]

while True:
    msg = recv()
    method = msg.get('method')
    rid = msg.get('id')
    if method == 'initialize':
        send({'jsonrpc': '2.0', 'id': rid,
              'result': {'protocolVersion': '2025-03-26',
                         'capabilities': {'tools': {}},
                         'serverInfo': {'name': 'fake-bridge',
                                        'version': '0'}}})
    elif method == 'notifications/initialized':
        if MODE == 'listchanged':
            send({'jsonrpc': '2.0',
                  'method': 'notifications/tools/list_changed'})
    elif method == 'tools/list':
        _list_calls += 1
        tools = TOOLS
        if MODE == 'listchanged' and _list_calls == 1:
            tools = [tool('echo', 'первый')]
        send({'jsonrpc': '2.0', 'id': rid, 'result': {'tools': tools}})
    elif method == 'tools/call':
        params = msg.get('params') or {}
        name = params.get('name')
        args = params.get('arguments') or {}
        if name == 'boom':
            send({'jsonrpc': '2.0', 'id': rid,
                  'result': {'content': [{'type': 'text',
                                          'text': 'взорвали'}],
                             'isError': True}})
        elif name == 'crash':
            sys.stderr.write('падаю (тест моста)\\n')
            sys.stderr.flush()
            os._exit(1)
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


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def wait_mcp(mgr, count, timeout=10.0):
    """Дождаться подключения серверов: старт асинхронный (фаза 4 —
    потоки-супервайзеры), соединения возникают не мгновенно."""
    return wait_for(lambda: mgr.tool_count >= count, timeout=timeout)


ADMIN_ID = '777'
ALLOW_ID = '888'
CHAT = '100'


# 1. Санитизация и имена тулов модели
check('sanitize: спецсимволы → _',
      sanitize_name('foo bar!baz') == 'foo_bar_baz')
check('sanitize: дефис и _ сохраняются',
      sanitize_name('a-b_c') == 'a-b_c')
check('имя: формат mcp__сервер__тул',
      mcp_tool_name('srv', 'tool') == 'mcp__srv__tool')
check('разделитель __: foo+bar_baz не сливается с foo_bar+baz',
      mcp_tool_name('foo', 'bar_baz') != mcp_tool_name('foo_bar', 'baz'))
ln = mcp_tool_name('s' * 50, 't' * 50)
check('имя: лимит 64 — усечка', len(ln) == MCP_NAME_MAX == 64)
check('имя: префикс цел + хвост-хэш',
      ln[:55] == 'mcp__' + 's' * 50
      and ln[55] == '_' and re.fullmatch('[0-9a-f]{8}', ln[56:]))
check('имя: детерминированность',
      mcp_tool_name('s' * 50, 't' * 50) == ln)
check('имя: разные длинные — разные хэши',
      mcp_tool_name('s' * 50, 'u' * 50) != ln)


# 2. Конвертация результата tools/call
t, nt = result_text({'content': [{'type': 'text', 'text': 'а'},
                                 {'type': 'text', 'text': 'б'}]})
check('результат: text-блоки склеены', t == 'а\nб' and not nt)
t, nt = result_text({'content': [{'type': 'image', 'data': 'x'}]})
check('результат: не-текст — флаг', t == '' and nt)
t, nt = result_text({'content': [{'type': 'text', 'text': 'ок'},
                                 {'type': 'image'}]})
check('результат: смешанный — текст + флаг', t == 'ок' and nt)
t, nt = result_text({})
check('результат: пустой — пустая строка без флага',
      t == '' and not nt)


# 3. McpManager: схемы, sink, disabled, отказ, коллизия
sink = []
mgr = McpManager({'fake': {'command': [sys.executable, str(FAKE)]}},
                 opts=McpManagerOpts(base_schemas=[{'type': 'function',
                                'function': {'name': 'base'}}],
                 sink=sink))
mgr.start_all()          # старт асинхронный (фаза 4)
check('менеджер: sink = встроенные + mcp-схемы',
      wait_mcp(mgr, 3) and
      [s['function']['name'] for s in sink] ==
      ['base', 'mcp__fake__echo', 'mcp__fake__boom',
       'mcp__fake__crash'])
sch = next(s for s in sink
           if s['function']['name'] == 'mcp__fake__echo')
check('менеджер: inputSchema сервера — как есть',
      sch['function']['parameters'] ==
      {'type': 'object',
       'properties': {'text': {'type': 'string'}},
       'required': ['text']})
check('менеджер: описание — с сервера',
      sch['function']['description'] == 'эхо текста')
check('менеджер: модульный список схем не мутирован',
      all(not s['function']['name'].startswith('mcp__')
          for s in agentd.HARNESS_TOOL_SCHEMAS))
check('менеджер: реестр диспетчера', mgr.tool_count == 3
      and mgr.resolve('mcp__fake__echo')[0] == 'fake')
mgr.stop_all()

sink2 = []
mgr2 = McpManager({'off': {'command': [sys.executable, '-c', 'pass'],
                           'disabled': True},
                   'bad': {'command': ['tgcli-нет-такого-сервера']},
                   'fake': {'command': [sys.executable, str(FAKE)]}},
                  opts=McpManagerOpts(sink=sink2))
mgr2.start_all()          # отказ не должен бросать
check('менеджер: disabled пропуск, отказ — backoff, остальные стартуют',
      wait_mcp(mgr2, 3) and
      wait_for(lambda: 'bad' in mgr2.failed, timeout=10))
mgr2.stop_all()

sink3 = []
mgr3 = McpManager({'a.b': {'command': [sys.executable, str(FAKE)]},
                   'a_b': {'command': [sys.executable, str(FAKE)]}},
                  opts=McpManagerOpts(sink=sink3))
mgr3.start_all()
# финал: сервер 'a.b' (меньше в сортировке) выиграл — его тулы в
# реестре под именем mcp__a_b__echo; тулзы 'a_b' пропущены
check('менеджер: коллизия имён после санитизации — пропуск '
      '(первый выиграл)',
      wait_for(lambda: mgr3.tool_count == 3
               and (mgr3.resolve('mcp__a_b__echo') or ('',))[0] == 'a.b',
               timeout=10))
mgr3.stop_all()


# 4. Диспетчер демона (фаза 3): вызов, ошибки, гейты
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
        if isinstance(item, Exception):
            raise item
        return item


def txt(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def tool(name, arguments):
    return {'text': None,
            'tool_calls': [{'id': 'c1', 'name': name,
                            'arguments': arguments}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def upd(uid, author_id, text='привет'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': author_id, 'first_name': 'Юзер'}, 'text': text}}


# Каждому демону свой каталог: файл сессий живёт рядом с конфигом
_n_dirs = [0]


def make_daemon(mode=None):
    _n_dirs[0] += 1
    d_dir = TMP / f'bridge_d{_n_dirs[0]}'
    d_dir.mkdir(exist_ok=True)
    srv = {'command': [sys.executable, str(FAKE)]}
    if mode:
        srv['env'] = {'FAKE_MCP_MODE': mode}
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID,
                'harness': {'enabled': True, 'api_key': 'k',
                            'model': 'm', 'mcp': {'fake': srv}}}
    p = d_dir / 'cfg.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False),
                 encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI()
    d = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=api),
                           {ALLOW_ID}, 'allow')
    return d, api


def tool_messages(d):
    hist = d._core.harness.sessions.get(CHAT).history
    return [str(m.get('content')) for m in hist if m['role'] == 'tool']


# 4a. Прямые вызовы диспетчера: админ, неизвестное имя, не-админ
d, api = make_daemon()
check('демон: сервер подключён (асинхронный старт)', wait_mcp(d._core._mcp, 3))
d._turn_ctx._harness_chat = CHAT
d._turn_ctx._harness_is_admin = True
check('диспетчер: админ вызывает echo',
      d._harness_tool('mcp__fake__echo', {'text': 'привет'}) == 'привет')
try:
    d._harness_tool('mcp__fake__нет', {})
    check('диспетчер: неизвестное имя — ошибка', False)
except CommandError as e:
    check('диспетчер: неизвестное имя — ошибка', 'неизвестный' in str(e))
d._turn_ctx._harness_is_admin = False
try:
    d._harness_tool('mcp__fake__echo', {'text': 'x'})
    check('диспетчер: не-админу — отказ', False)
except CommandError as e:
    check('диспетчер: не-админу — отказ', 'администратору' in str(e))
d.shutdown()

# 4b. Цикл: админ вызывает mcp-тул, результат до модели
d, api = make_daemon()
llm = FakeLLM([tool('mcp__fake__echo', {'text': 'foo'}), txt('готово')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(1, ADMIN_ID)])
check('цикл: ответ после mcp-тула отправлен',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'готово')
check('цикл: результат тула в истории',
      wait_for(lambda: any('foo' in c for c in tool_messages(d))))
check('цикл: mcp-схемы переданы модели',
      llm.calls and any(
          s['function']['name'] == 'mcp__fake__echo'
          for s in (llm.calls[0]['tools'] or [])))
d.shutdown()

# 4c. isError — строка ошибки модели, цикл жив
d, api = make_daemon()
llm = FakeLLM([tool('mcp__fake__boom', {}), txt('ошибку понял')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(2, ADMIN_ID)])
check('isError: цикл дожил до ответа',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'ошибку понял')
check('isError: строка ошибки у модели',
      wait_for(lambda: any('взорвали' in c and 'Ошибка инструмента' in c
                           for c in tool_messages(d))))
d.shutdown()

# 4d. Смерть сервера посреди вызова — ошибка, цикл жив
d, api = make_daemon()
llm = FakeLLM([tool('mcp__fake__crash', {}), txt('сервер упал')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(3, ADMIN_ID)])
check('crash: цикл дожил до ответа',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'сервер упал')
check('crash: потеря соединения у модели',
      wait_for(lambda: any('потеряно' in c for c in tool_messages(d))))
d.shutdown()

# 4e. Не-админу mcp-схемы не передаются
d, api = make_daemon()
llm = FakeLLM([txt('и тебе')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(4, ALLOW_ID)])
check('не-админ: tools=None (mcp-схемы не переданы)',
      wait_for(lambda: llm.calls) and llm.calls[0]['tools'] is None)
d.shutdown()

# 4f. tools/list_changed — схемы обновлены в копии демона
d, api = make_daemon(mode='listchanged')
check('list_changed: схемы обновлены в копии демона',
      wait_for(lambda: any(
          s['function']['name'] == 'mcp__fake__crash'
          for s in d._core._tool_schemas)))
d.shutdown()

# 4g. Shutdown демона — MCP-дочки остановлены (иначе сироты)
d, api = make_daemon()
ok = wait_mcp(d._core._mcp, 3)
client = d._core._mcp.resolve('mcp__fake__echo')[1]
check('shutdown: сервер жив до остановки',
      ok and client is not None and client.alive)
d.shutdown()
check('shutdown: сервер остановлен', not client.alive)

print()
if failures:
    print(f'ПРОВАЛ: {len(failures)}: {failures}')
    sys.exit(1)
print('ВСЕ ТЕСТЫ МОСТА ПРОШЛИ')

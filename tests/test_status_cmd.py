# -*- coding: utf-8 -*-
"""Юнит-тесты команды /status (п91: статус демона + проба модели).

Проверяет: квитанция админа (поля сводки: версия/pid/аптайм, режим/
inbox, харнес/сессии, токены, контекст, проба модели; квитанция не
насчитывает себя — п100.1); LLM не
вызывается и история не засоряется; гейт admin (не-админу — обычный
текст); строгое совпадение («/status плиз» — текст); метка демона
«[сообщение #N]» срезается, буквальная метка пользователя — текст;
проба — модель не в списке, ошибка endpoint'а,
мёртвый endpoint; хелпер аптайма. Проба модели — фейковый
OpenAI-сервер (GET /v1/models в стиле basalt) на эфемерном порту.

Запуск: python test_status_cmd.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import __version__, agentd
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_status_cmd'
if TMP.exists():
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


class FakeLLM:
    def __init__(self, resp):
        self.resp = resp
        self.calls = 0
        self.last_user = None

    def complete(self, messages, tools=None):
        self.calls += 1
        for m in reversed(messages):
            if m.get('role') == 'user':
                self.last_user = m.get('content')
                break
        return self.resp


def resp_text(text, total):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': total // 2,
                      'completion_tokens': total - total // 2,
                      'total_tokens': total}}


# ---- фейковый OpenAI-сервер: /v1/models в стиле basalt ----------------------

MODEL_INFO = {'object': 'list', 'data': [{
    'id': 'm', 'object': 'model', 'owned_by': 'basalt',
    'status': {'value': 'loaded'}, 'asleep': False,
    'meta': {'n_ctx': 256192},
    'basalt': {'gpus': 1, 'slots': 2},
    'context_length': 256192}]}

MODE = {'body': MODEL_INFO, 'code': 200}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/v1/models':
            body = json.dumps(MODE['body']).encode('utf-8')
            self.send_response(MODE['code'])
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()

    def log_message(self, *args):
        pass


SRV = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
PORT = SRV.server_address[1]
threading.Thread(target=SRV.serve_forever, daemon=True).start()
BASE = f'http://127.0.0.1:{PORT}/v1'


class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


N_CFG = [0]


def make_daemon(base_url=BASE):
    N_CFG[0] += 1
    cfg_data = {'token': 'x', 'admin_user_id': '888',
                'harness': {'enabled': True, 'api_key': 'k',
                            'model': 'm', 'base_url': base_url}}
    p = TMP / f'cfg{N_CFG[0]}.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False),
                 encoding='utf-8')
    api = FakeAPI()
    d = agentd.AgentDaemon(SimpleNamespace(config=Config(p), api=api),
                           None, 'open')
    d.harness.client = FakeLLM(resp_text('ок', 5))
    threading.Thread(target=d._harness_loop, daemon=True).start()
    return d, api


def upd(uid, text, author='888'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Босс'},
        'from': {'id': int(author), 'first_name': 'Босс'},
        'text': text}}


def wait_sent(api, n, timeout=8):
    t0 = time.time()
    while time.time() - t0 < timeout and len(api.sent) < n:
        time.sleep(0.05)
    return len(api.sent) >= n


# 1. Админ: квитанция со всеми полями; LLM не вызывался
d, api = make_daemon()
d._process_updates([upd(1, 'привет')])
assert wait_sent(api, 1), 'первый ответ не доехал'
d._process_updates([upd(2, '/status')])
assert wait_sent(api, 2), 'квитанция /status не доехала'
text = api.sent[1][1]
check('п91: квитанция — версия и pid',
      text.startswith(f'Статус v{__version__}') and 'pid' in text)
check('п91: аптайм', 'аптайм' in text)
check('п91: режим и inbox', 'Режим: open' in text
      and 'inbox: принято' in text)
check('п100.1: /status не насчитывает себя', 'непрочитанных 0' in text)
check('п91: харнес — модель и сессии', 'Харнес: m, сессий: 1' in text)
check('п91: токены сегодня', 'Токены сегодня' in text)
check('п91: контекст — этот чат и максимум',
      'Контекст: этот чат' in text and 'макс' in text)
check('п91: проба модели — loaded/GPU/слоты/ctx',
      'loaded, GPU 1, слоты 2, ctx 256192' in text)
check('п91: LLM не вызывался', d.harness.client.calls == 1)
check('п91: история сессии не засорена',
      len(d.harness.sessions.get('100').history) == 2)

# 2. Не-админ: обычный текст модели (метка демона «[сообщение #3]»
# доезжает до модели как есть — как у обычных сообщений)
d._process_updates([upd(3, '/status', author='777')])
assert wait_sent(api, 3), 'ответ не-админу не доехал'
check('п91: не-админу «/status» — обычный текст модели',
      api.sent[2][1] == 'ок' and d.harness.client.calls == 2
      and d.harness.client.last_user == '[сообщение #3] /status')

# 3. Строгое совпадение: «/status плиз» — текст
d._process_updates([upd(4, '/status плиз')])
assert wait_sent(api, 4), 'ответ не доехал'
check('п91: «/status плиз» — обычный текст',
      api.sent[3][1] == 'ок' and d.harness.client.calls == 3)

# 4. Буквальная метка в тексте пользователя: демон приклеивает свою
# метку («[сообщение #5] [сообщение #42] /status»), срезается одна —
# остаток командой не является (согласованно с командами харнеса:
# метка в тексте — обычный текст)
d._process_updates([upd(5, '[сообщение #42] /status')])
assert wait_sent(api, 5), 'ответ не доехал'
check('п91: буквальная метка в тексте — обычный текст',
      api.sent[4][1] == 'ок' and d.harness.client.calls == 4
      and d.harness.client.last_user
      == '[сообщение #5] [сообщение #42] /status')

# 5. Проба: модели нет в списке
MODE['body'] = {'data': [{'id': 'other'}]}
d._process_updates([upd(6, '/status')])
assert wait_sent(api, 6), 'квитанция не доехала'
check('п91: проба — модели нет в списке',
      'не в списке' in api.sent[5][1])

# 6. Проба: ошибка endpoint'а (500)
MODE['body'] = MODEL_INFO
MODE['code'] = 500
d._process_updates([upd(7, '/status')])
assert wait_sent(api, 7), 'квитанция не доехала'
check('п91: проба — ошибка endpoint\'а честна',
      'недоступна (проба: HTTPError)' in api.sent[6][1])
MODE['code'] = 200

# 7. Проба: мёртвый endpoint (connection refused)
d2, api2 = make_daemon(base_url='http://127.0.0.1:1/v1')
d2._process_updates([upd(8, '/status')])
assert wait_sent(api2, 1), 'квитанция не доехала'
check('п91: проба — мёртвый endpoint «недоступна»',
      api2.sent[0][1].startswith(f'Статус v{__version__}')
      and 'недоступна (проба:' in api2.sent[0][1])

# 8. Хелпер аптайма
check('п91: аптайм — форматы',
      agentd._fmt_uptime(0) == '0м 0с'
      and agentd._fmt_uptime(65) == '1м 5с'
      and agentd._fmt_uptime(3725) == '1ч 2м'
      and agentd._fmt_uptime(90061) == '1д 1ч')

SRV.shutdown()

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

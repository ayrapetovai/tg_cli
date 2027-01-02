# -*- coding: utf-8 -*-
"""Юнит-тесты команды /status (п91: статус демона + проба модели;
п128: команда демона — работает при ЛЮБОМ состоянии харнеса).

Проверяет: квитанция админа (поля сводки: версия/pid/аптайм, режим/
inbox, харнес/сессии, токены, контекст, проба модели; квитанция не
насчитывает себя); LLM не вызывается и история не засоряется; гейт
admin (не-админу — обычный текст); строгое совпадение («/status
плиз» — текст); буквальная метка пользователя — текст; проба —
модель не в списке, ошибка endpoint'а, мёртвый endpoint; хелпер
аптайма. п128 (реестр DAEMON_COMMANDS — демон-level обработка):
харнес выключен — квитанция без пробы модели («Харнес: выключен»);
харнес включён — квитанция одна, LLM не вызывался, в inbox команды
нет; не-админ при выключенном харнесе — запись в inbox без ответа;
расширяемость реестра (admin_only=False — не-админ получает ответ;
неизвестная команда — обычный текст); нажатие кнопки на сообщении
«/status» — не команда (у callback text — текст исходного
сообщения); регистр важен, хвостовые пробелы — strip. п161: строка
«Скорость» сводки — окно питается таймингами ходов (без них —
«нет данных»). п213: номер GPU в пробе модели — из gpu_ids basalt
(gpus — счётчик карт, не номер).

Проба модели — фейковый OpenAI-сервер (GET /v1/models в стиле
basalt) на эфемерном порту.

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
from tg_cli.agentd_util import _fmt_tokens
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
        self.cb_answers = []      # id обработанных callback-запросов

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True

    def answer_callback_query(self, callback_id, text=None):
        self.cb_answers.append(callback_id)

    def edit_message_reply_markup(self, chat, message_id):
        return True


N_CFG = [0]


def make_daemon(enabled=True, base_url=BASE):
    N_CFG[0] += 1
    cfg_data = {'token': 'x', 'owner_id': '888'}
    if enabled:
        cfg_data['harness'] = {'enabled': True, 'api_key': 'k',
                               'model': 'm', 'base_url': base_url}
    else:
        cfg_data['harness'] = {'enabled': False}
    p = TMP / f'cfg{N_CFG[0]}.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False),
                 encoding='utf-8')
    api = FakeAPI()
    d = agentd.AgentDaemon(SimpleNamespace(config=Config(p), api=api),
                           None, 'open')
    if enabled:
        d._core.harness._llm.client = FakeLLM(resp_text('ок', 5))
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


def wait_cursor_caught(d, timeout=5):
    """Курсор «прочитано» догнал inbox (ход завершён с пометкой).
    Нужен перед /status: с п128 квитанция считается демоном
    параллельно с хвостом предыдущего хода (раньше /status шёл в
    той же очереди харнеса — последовательно после хода)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if d._inbox.cursor >= len(d._inbox.inbox):
            return True
        time.sleep(0.02)
    return d._inbox.cursor >= len(d._inbox.inbox)


# 1. Админ: квитанция со всеми полями; LLM не вызывался
d, api = make_daemon()
d._process_updates([upd(1, 'привет')])
assert wait_sent(api, 1), 'первый ответ не доехал'
assert wait_cursor_caught(d), 'курсор не догнал inbox (ход не завершён)'
d._process_updates([upd(2, '/status')])
assert wait_sent(api, 2), 'квитанция /status не доехала'
text = api.sent[1][1]
check('п91: квитанция — версия и pid',
      text.startswith(f'Статус v{__version__}') and 'pid' in text)
check('п91: аптайм', 'аптайм' in text)
check('п91: режим и inbox', 'Режим: open' in text
      and 'inbox: принято' in text)
check('п128: /status не насчитывает себя (в inbox не кладётся)',
      'непрочитанных 0' in text)
check('п91: харнес — модель и сессии', 'Харнес: m, сессий: 1' in text)
check('п91: токены сегодня', 'Токены сегодня' in text)
check('п161: скорость — без таймингов «нет данных»',
      'Скорость: нет данных' in text)
check('п91: контекст — этот чат и максимум',
      'Контекст: этот чат' in text and 'макс' in text)
check('п91: проба модели — loaded/GPU/слоты/ctx (п197: ctx — K; '
      'п213: без gpu_ids — счётчик «GPU×1»)',
      'loaded, GPU×1, слоты 2, ctx 256K' in text)
check('п91: LLM не вызывался', d._core.harness._llm.client.calls == 1)
check('п91: история сессии не засорена',
      len(d._core.harness.sessions.get('100').history) == 2)

# 2. Не-админ: обычный текст модели (метка демона «[сообщение #3]»
# доезжает до модели как есть — как у обычных сообщений)
d._process_updates([upd(3, '/status', author='777')])
assert wait_sent(api, 3), 'ответ не-админу не доехал'
check('п91: не-админу «/status» — обычный текст модели',
      api.sent[2][1] == 'ок' and d._core.harness._llm.client.calls == 2
      and d._core.harness._llm.client.last_user == '[сообщение #3] /status')

# 3. Строгое совпадение: «/status плиз» — текст
d._process_updates([upd(4, '/status плиз')])
assert wait_sent(api, 4), 'ответ не доехал'
check('п91: «/status плиз» — обычный текст',
      api.sent[3][1] == 'ок' and d._core.harness._llm.client.calls == 3)

# 4. Буквальная метка в тексте пользователя: демон приклеивает свою
# метку («[сообщение #5] [сообщение #42] /status») — для харнеса это
# обычный текст (диспетчер демона видит «[сообщение #42] /status» —
# не слэш-команда: метка в тексте — текст, согласованно с командами
# харнеса)
d._process_updates([upd(5, '[сообщение #42] /status')])
assert wait_sent(api, 5), 'ответ не доехал'
check('п91: буквальная метка в тексте — обычный текст',
      api.sent[4][1] == 'ок' and d._core.harness._llm.client.calls == 4
      and d._core.harness._llm.client.last_user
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

# 8b. Хелпер токенов (п197/п198: ярус M, нулевой хвост скрыт)
check('п198: хелпер токенов — форматы K/M',
      _fmt_tokens(0) == '0'
      and _fmt_tokens(200) == '200'
      and _fmt_tokens(999) == '999'
      and _fmt_tokens(1000) == '1K'
      and _fmt_tokens(1400) == '1.4K'
      and _fmt_tokens(10000) == '10K'
      and _fmt_tokens(10001) == '10K'
      and _fmt_tokens(256000) == '256K'
      and _fmt_tokens(999999) == '1000K'
      and _fmt_tokens(1000000) == '1M'
      and _fmt_tokens(1387121) == '1.4M'
      and _fmt_tokens(10000000) == '10M'
      and _fmt_tokens(10000001) == '10M'
      and _fmt_tokens(13500000) == '14M')

# 8c. п213: номер GPU в строке статуса модели — из gpu_ids basalt;
#     gpus — счётчик карт (квитанция печатала счётчик как номер —
#     расхождение с nvidia-smi)
MODE['body'] = {'object': 'list', 'data': [{
    'id': 'm', 'status': {'value': 'loaded'}, 'asleep': False,
    'context_length': 256192,
    'basalt': {'gpus': 2, 'gpu_ids': [0, 1], 'slots': 2}}]}
check('п213: gpu_ids [0, 1] — «GPU 0,1»',
      'GPU 0,1' in d._model_status_line())
MODE['body']['data'][0]['basalt'] = {'gpus': 1, 'gpu_ids': [0], 'slots': 2}
_line = d._model_status_line()
check('п213: gpu_ids [0] — «GPU 0», не счётчик',
      'GPU 0' in _line and 'GPU×' not in _line)
MODE['body']['data'][0]['basalt'] = {'gpus': 1, 'slots': 2}
_line = d._model_status_line()
check('п213: без gpu_ids — счётчик «GPU×1» (не «GPU 1»)',
      'GPU×1' in _line and 'GPU 1' not in _line)
MODE['body'] = MODEL_INFO

# ---- п128: демон-level обработка (реестр DAEMON_COMMANDS) -------------------

# 9. Харнес ВЫКЛЮЧЕН: квитанция приходит (до п128 команда жила в
# харнес-потоке и при enabled=false молчала — живой кейс владельца
# 2026-12-26); проба модели не выполняется (секция харнеса в
# сводке отсутствует)
d9, api9 = make_daemon(enabled=False)
d9._process_updates([upd(101, '/status')])
assert wait_sent(api9, 1), 'квитанция при выключенном харнесе не доехала'
text9 = api9.sent[0][1]
check('п128: харнес выкл — /status отвечает',
      text9.startswith(f'Статус v{__version__}') and 'pid' in text9
      and 'Харнес: выключен' in text9)
check('п128: харнес выкл — проба модели не выполняется',
      'Модель:' not in text9)
check('п128: команда в inbox не кладётся (себя не насчитывает)',
      len(d9._inbox.inbox) == 0 and d9._inbox.received == 0)

# 10. Харнес ВКЛЮЧЁН: команда потребляется демоном ДО очереди
# харнеса — квитанция одна (дубля нет), LLM не вызывался
d10, api10 = make_daemon()
d10._process_updates([upd(201, '/status')])
assert wait_sent(api10, 1), 'квитанция не доехала'
time.sleep(0.3)    # харнес успел бы ответить, если бы команда до него шла
check('п128: харнес вкл — квитанция одна (дубля нет)',
      len(api10.sent) == 1)
check('п128: LLM для /status не вызывался',
      d10._core.harness._llm.client.calls == 0)
check('п128: /status в inbox не кладётся',
      len(d10._inbox.inbox) == 0 and d10._inbox.received == 0)

# 11. Не-админ при выключенном харнесе: команда — обычный текст
# (гейт admin по реестру): запись в inbox (аудит), ответа нет
d11, api11 = make_daemon(enabled=False)
d11._process_updates([upd(301, '/status', author='777')])
time.sleep(0.2)
check('п128: не-админ, харнес выкл — запись в inbox, без ответа',
      len(api11.sent) == 0 and len(d11._inbox.inbox) == 1
      and d11._inbox.received == 1)

# 12. Реестр расширяем: команда с admin_only=False срабатывает у
# не-админа; неизвестная слэш-команда — обычный текст (не
# потребляется)
d12, api12 = make_daemon(enabled=False)
agentd.DAEMON_COMMANDS['/testcmd'] = {'handler': '_daemon_cmd_test',
                                      'admin_only': False}
d12._daemon_cmd_test = lambda cid, dd: 'тест-квитанция'
d12._process_updates([upd(401, '/testcmd', author='777')])
assert wait_sent(api12, 1), 'команда из реестра не доехала'
check('п128: реестр — admin_only=False срабатывает у не-админа',
      api12.sent[0][1] == 'тест-квитанция')
d12._process_updates([upd(402, '/unknown')])
time.sleep(0.2)
check('п128: реестр — неизвестная слэш-команда — обычный текст',
      len(d12._inbox.inbox) == 1 and d12._inbox.inbox[0]['text'] == '/unknown'
      and len(api12.sent) == 1)
del agentd.DAEMON_COMMANDS['/testcmd']

# 13. Нажатие кнопки на сообщении «/status» — НЕ команда: у callback
# text — текст ИСХОДНОГО сообщения (agentd_updates._agent_callback);
# диспетчер гейтит type — нажатие обрабатывается как обычно
d13, api13 = make_daemon(enabled=False)
cb13 = {'update_id': 501, 'callback_query': {
    'id': 'cb501',
    'from': {'id': 888, 'first_name': 'Босс'},
    'message': {'message_id': 42, 'date': 1700000042,
                'chat': {'id': 100, 'type': 'private',
                         'first_name': 'Босс'},
                'text': '/status'},
    'data': 'other_btn'}}
d13._process_updates([cb13])
time.sleep(0.2)
check('п128: нажатие кнопки на сообщении «/status» — не команда',
      len(api13.sent) == 0 and api13.cb_answers == ['cb501']
      and len(d13._inbox.inbox) == 1)

# 14. Строгость: регистр важен («/STATUS» — текст), хвостовые
# пробелы — strip («/status␣» — квитанция)
d14, api14 = make_daemon(enabled=False)
d14._process_updates([upd(601, '/STATUS'), upd(602, '/status ')])
time.sleep(0.3)
check('п128: строгость — «/STATUS» не команда (регистр важен)',
      len(d14._inbox.inbox) == 1 and d14._inbox.inbox[0]['text'] == '/STATUS')
check('п128: хвостовые пробелы — strip — «/status␣» квитанция',
      len(api14.sent) == 1)

# 15. п161: строка «Скорость» — окно питается таймингами ходов
# (40 ток / 800 мс = 50.0 tg; 100 / 200 мс = 500.0 pp)
d15, api15 = make_daemon()
d15._core.harness._llm.client = FakeLLM(
    {'text': 'ок', 'tool_calls': [],
     'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
               'total_tokens': 15},
     'timings': {'prompt_n': 100, 'prompt_ms': 200.0,
                 'predicted_n': 40, 'predicted_ms': 800.0}})
d15._process_updates([upd(701, 'привет')])
assert wait_sent(api15, 1), 'ответ не доехал'
d15._process_updates([upd(702, '/status')])
assert wait_sent(api15, 2), 'квитанция /status не доехала'
check('п161: скорость — tg/pp и счётчик вызовов',
      'Скорость: tg 50.0 т/с, pp 500.0 т/с (вызовов 1)'
      in api15.sent[1][1])

SRV.shutdown()

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

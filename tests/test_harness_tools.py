# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 8 харнеса: инструменты админа.

Проверяет: вызов op из цикла модели (результат доехал до модели);
ошибка op не роняет цикл (строка модели); белый список инструментов
(stop/poll модели недоступны, демон жив); не-админу инструменты не
передаются; сессии и история сессии (список, чтение чужого диалога,
неизвестный чат — ошибка); харнес выключен — честная ошибка;
схемы инструментов доходят до модели; кривые аргументы — строка
ошибки, цикл жив.

Запуск: python test_harness_tools.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_tools_unit'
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


ADMIN_ID = '777'
ALLOW_ID = '888'
CHAT = '100'


class FakeAPI:
    def __init__(self):
        self.sent = []
        self.pins = []            # п70: (chat, mid, silent)
        self.unpins = []          # п70: (chat, mid)
        self.unpin_alls = []      # п70: chat
        self.chat_data = {}       # п70: ответ get_chat

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True

    def pin_chat_message(self, chat, mid, silent=False):   # п70
        self.pins.append((chat, mid, silent))
        return True

    def unpin_chat_message(self, chat, mid):               # п70
        self.unpins.append((chat, mid))
        return True

    def unpin_all_chat_messages(self, chat):               # п70
        self.unpin_alls.append(chat)
        return True

    def get_chat(self, chat):                             # п70
        return self.chat_data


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


# С фазы 14 сессии персистентны: файл harness.session живёт рядом с
# конфигом — каждому демону теста свой каталог, иначе сессии одного
# демона «протекают» в другой (общий файл на все make_daemon)
_n_dirs = [0]


def make_daemon():
    # confirm: False — секции проверяют маршрутизацию/доставку
    # (прежняя семантика send); механизм подтверждения (п95) —
    # test_harness_send_approval.py
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID,
                'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                            'confirm': False}}
    _n_dirs[0] += 1
    d_dir = TMP / f'd{_n_dirs[0]}'
    d_dir.mkdir(exist_ok=True)
    p = d_dir / 'cfg.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI()
    ctx = SimpleNamespace(config=cfg, api=api)
    d = agentd.AgentDaemon(ctx, {ALLOW_ID}, 'allow')
    return d, api


def upd(uid, author_id, text='привет'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': author_id, 'first_name': 'Юзер'}, 'text': text}}


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


# 1. Вызов op из цикла: результат доехал до модели, ответ отправлен
d, api = make_daemon()
llm = FakeLLM([tool('chats', {}), txt('готово')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(1, ADMIN_ID)])
check('цикл: ответ после инструмента отправлен',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'готово')
hist = d._core.harness.sessions.get(CHAT).history
tool_msgs = [m for m in hist if m['role'] == 'tool']
check('цикл: результат op в истории', tool_msgs and
      '"chats"' in tool_msgs[0]['content'])
check('цикл: схема инструментов админа верная', llm.calls[0]['tools']
      == agentd.HARNESS_TOOL_SCHEMAS)

# 2. Ошибка op не роняет цикл
# п68: send без chat больше не ошибка (дефолт — текущий чат хода);
# ошибка — session_history без chat (CommandError)
d, api = make_daemon()
llm = FakeLLM([tool('session_history', {}), txt('понял, ошибки')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(2, ADMIN_ID)])
check('ошибка op: цикл дожил до ответа',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'понял, ошибки')
hist = d._core.harness.sessions.get(CHAT).history
check('ошибка op: строка ошибки у модели',
      any('Ошибка инструмента' in str(m.get('content'))
          for m in hist if m['role'] == 'tool'))

# 3. Белый список: stop/poll модели недоступны, демон жив
d, api = make_daemon()
llm = FakeLLM([tool('stop', {}), txt('мне это недоступно')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(3, ADMIN_ID)])
check('whitelist: ответ дошёл',
      wait_for(lambda: len(api.sent) == 1))
hist = d._core.harness.sessions.get(CHAT).history
check('whitelist: stop заблокирован строкой ошибки',
      any('недоступен' in str(m.get('content'))
          for m in hist if m['role'] == 'tool'))
check('whitelist: демон не остановлен', not d.stop_event.is_set())
check('whitelist: poll вне subset', 'poll' not in agentd.HARNESS_TOOL_NAMES
      and 'wait' not in agentd.HARNESS_TOOL_NAMES)

# 4. Не-админу инструменты не передаются
d, api = make_daemon()
llm = FakeLLM([txt('и тебе')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(4, ALLOW_ID)])
check('не-админ: tools=None', wait_for(lambda: llm.calls) and
      llm.calls[0]['tools'] is None)

# 5. Сессии и история сессии
d, api = make_daemon()
llm = FakeLLM([txt('ок')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(5, ADMIN_ID, 'первое сообщение')])
check('сессии: дождались обработки', wait_for(lambda: len(api.sent) == 1))
snap = d.op_sessions({})
check('sessions: чат в списке',
      snap['sessions'] == [{'chat_id': CHAT, 'messages': 2}])
h = d.op_session_history({'chat': CHAT})
check('session_history: сообщения на месте',
      h['count'] == 2
      and h['messages'][0]['content'] == '[сообщение #5] первое '
                                         'сообщение')
h2 = d.op_session_history({'chat': CHAT, 'limit': 1})
check('session_history: limit — хвост', h2['count'] == 2
      and len(h2['messages']) == 1)
try:
    d.op_session_history({'chat': '999999'})
    check('session_history: чужой чат — ошибка', False)
except CommandError:
    check('session_history: чужой чат — ошибка', True)
try:
    d.op_session_history({})
    check('session_history: без chat — ошибка', False)
except CommandError:
    check('session_history: без chat — ошибка', True)

# 6. Харнес выключен — честная ошибка
cfg_data = {'token': 'x', 'owner_id': ADMIN_ID}
p = TMP / 'cfg_off.json'
p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
d_off = agentd.AgentDaemon(
    SimpleNamespace(config=Config(p), api=FakeAPI()), None, None,
    agentd.StartOpts(offset='open'))
try:
    d_off.op_sessions({})
    check('выключен: sessions — ошибка', False)
except CommandError as e:
    check('выключен: sessions — ошибка', 'харнес не запущен' in str(e))

# 7. Кривые аргументы (строка вместо dict) — ошибка инструмента, цикл жив
d, api = make_daemon()
llm = FakeLLM([tool('send', '{сломанный json'), txt('ладо')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(7, ADMIN_ID)])
check('кривые аргументы: цикл жив, ответ дошёл',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'ладо')

# 8. Белый список совпадает с реализациями: ops (с алиасами),
#    файловые инструменты (фаза 10: read/write/edit — harness_tools),
#    веб-инструменты (п48: webfetch/websearch — harness_tools +
#    веб-ветка диспетчера) или ветки демона (п168: download —
#    метод _harness_<name>, контекст хода и маршрутизация
#    harness_tools недоступны)
from tg_cli import harness_tools  # noqa: E402

missing = []
for name in sorted(agentd.HARNESS_TOOL_NAMES):
    if name in harness_tools.TOOL_NAMES:
        continue
    if name in harness_tools.WEB_TOOL_NAMES:
        continue
    if hasattr(d, '_harness_' + name):   # ветка демона (download)
        continue
    op_name = agentd.HARNESS_TOOL_OP_ALIAS.get(name, name)
    if not hasattr(d, 'op_' + op_name):
        missing.append(name)
check('whitelist: все имена реализованы (ops, файловые, веб, ветки демона)',
      not missing)

# 9. п70: pin/unpin/pinned — инструменты закрепления. Op-коды уже
#    были (CLI); тул добавил схему + дефолт chat на текущий чат хода
d, api = make_daemon()
names = {t['function']['name'] for t in agentd.HARNESS_TOOL_SCHEMAS}
check('п70: pin/unpin/pinned в именах и схемах',
      {'pin', 'unpin', 'pinned'} <= agentd.HARNESS_TOOL_NAMES
      and {'pin', 'unpin', 'pinned'} <= names)
pin_schema = next(t for t in agentd.HARNESS_TOOL_SCHEMAS
                  if t['function']['name'] == 'pin')
check('п70: схема pin — mid обязателен',
      pin_schema['function']['parameters']['required'] == ['mid'])

# pin: явные chat+mid (+silent)
r = d._harness_tool('pin', {'chat': 200, 'mid': 42, 'silent': True})
check('п70: pin — вызов API с параметрами',
      api.pins == [(200, 42, True)]
      and r == {'chat_id': 200, 'message_id': 42, 'account': 'bot'})
# pin: без chat — дефолт текущий чат хода
d._turn_ctx._harness_chat = CHAT
r = d._harness_tool('pin', {'mid': 7})
check('п70: pin без chat — текущий чат хода',
      api.pins[-1] == (CHAT, 7, False))
# unpin: конкретный mid
r = d._harness_tool('unpin', {'chat': 200, 'mid': 42})
check('п70: unpin mid — вызов API',
      api.unpins == [(200, 42)]
      and r == {'chat_id': 200, 'message_id': 42, 'account': 'bot'})
# unpin: все (без chat — дефолт текущего чата)
r = d._harness_tool('unpin', {'all': True})
check('п70: unpin all — unpinAllChatMessages + дефолт chat',
      api.unpin_alls == [CHAT] and r == {'chat_id': CHAT, 'all': True})
# pinned: есть закрепление (формат сообщения Bot API)
api.chat_data = {'pinned_message': {
    'message_id': 42, 'date': 1700000042,
    'chat': {'id': CHAT, 'type': 'private', 'first_name': 'Юзер'},
    'from': {'id': 777, 'first_name': 'Артем', 'last_name': 'Айрапетов'},
    'text': 'закреплённый текст'}}
r = d._harness_tool('pinned', {'chat': CHAT})
check('п70: pinned — самое свежее закреплённое (текст/автор)',
      r['pinned'] and r['pinned']['message_id'] == 42
      and r['pinned']['text'] == 'закреплённый текст'
      and r['pinned']['author'] == 'Артем Айрапетов')
# pinned: ничего не закреплено
api.chat_data = {}
r = d._harness_tool('pinned', {'chat': CHAT})
check('п70: pinned — нет закрепления null',
      r == {'chat_id': CHAT, 'pinned': None})
# pinned: user-режим (нет bot-маркера unpin_all) — честная ошибка
d.api = SimpleNamespace()
try:
    d._harness_tool('pinned', {'chat': CHAT})
    err = False
except CommandError:
    err = True
check('п70: pinned user-режим — честная ошибка', err)
d.api = api

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

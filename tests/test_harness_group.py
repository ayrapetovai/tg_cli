# -*- coding: utf-8 -*-
"""Юнит-тесты п68: адресация в группах + контекст текущего чата.

Секции:
1. chat_type в записи _agent_msg (поле для гейта).
2. Гейт _group_addressed: имя бота в начале текста (с @/без, регистр,
   первый form username/first_name), префикс-коллизии (@bot2 — не
   адресация), личный чат — без гейта (getMe не вызывается).
3. Флаг group_address_only=false и сбой getMe — прежнее поведение;
   кеш имён (getMe один раз).
4. Демон: неадресованное в группу — ход не запускается (очередь
   пуста, inbox-аудит есть); адресованное — ход идёт (end-to-end).
5. Контекст текущего чата (fix получателя): админский промпт
   содержит id/заголовок чата; user-роль — без блока; override не
   затирает контекст.
6. send без chat — доставка в текущий чат хода; явный chat —
   уважается; без контекста — ошибка. Схема: chat необязателен.

Запуск: python test_harness_group.py (cwd не важен).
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
from tg_cli.config import Config
from tg_cli.harness import Harness, SessionStore, HandleOpts, RunOpts
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_group_unit'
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
GROUP = '-100'


def make_daemon(address_only=True, mode='open'):
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID}
    # confirm: False — секция 6 проверяет маршрутизацию send (chat по
    # умолчанию/явный); механизм подтверждения (п95) —
    # test_harness_send_approval.py
    cfg_data['harness'] = {'enabled': True, 'api_key': 'k', 'model': 'm',
                           'merge_window': 0, 'confirm': False,
                           'group_address_only': address_only}
    p = TMP / f'cfg_{address_only}_{mode}.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False),
                 encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI()
    ctx = SimpleNamespace(config=cfg, api=api)
    d = agentd.AgentDaemon(ctx, None if mode == 'open' else {ALLOW_ID},
                           mode)
    return d, api


class FakeAPI:
    def __init__(self):
        self.sent = []
        self.get_me_calls = 0
        self.get_me_fail = False

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True

    def get_me(self):
        self.get_me_calls += 1
        if self.get_me_fail:
            raise agentd.TelegramError('сеть упала')
        return {'id': 900, 'username': 'TestBot', 'first_name': 'Тест'}


class FakeLLM:
    def __init__(self, text='ответ'):
        self.calls = []
        self.text = text

    def complete(self, messages, tools=None):
        self.calls.append([dict(m) for m in messages])
        return {'text': self.text, 'tool_calls': [],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                          'total_tokens': 2}}


def upd(uid, author_id, text, chat_id='100', ctype='private'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': chat_id, 'type': ctype, 'title': 'Группа'},
        'from': {'id': author_id, 'first_name': 'Юзер'}, 'text': text}}


# 1. chat_type в записи _agent_msg
u = agentd._agent_msg({'update_id': 1, 'message': {
    'message_id': 1, 'date': 2,
    'chat': {'id': -100, 'type': 'supergroup', 'title': 'Группа'},
    'from': {'id': 5, 'first_name': 'Я'}, 'text': 'привет'}})
check('chat_type: supergroup записан', u and u.get('chat_type') ==
      'supergroup')
u2 = agentd._agent_msg({'update_id': 2, 'message': {
    'message_id': 2, 'date': 2, 'chat': {'id': 5, 'type': 'private'},
    'from': {'id': 5}, 'text': 'привет'}})
check('chat_type: private записан', u2 and u2.get('chat_type') ==
      'private')

# 2. Гейт: адресация по имени бота
d, api = make_daemon()
check('гейт: личный чат — всегда True',
      d._group_addressed({'chat_type': 'private', 'text': 'привет'}))
check('гейт: личный чат — getMe не вызывался', api.get_me_calls == 0)
check('гейт: @username в начале',
      d._group_addressed({'chat_type': 'supergroup',
                          'text': '@TestBot привет'}))
check('гейт: имя после @ с запятой',
      d._group_addressed({'chat_type': 'supergroup',
                          'text': '@testbot, привет'}))
check('гейт: username без @, другой регистр',
      d._group_addressed({'chat_type': 'group',
                          'text': 'TESTBOT привет'}))
check('гейт: только имя бота в тексте',
      d._group_addressed({'chat_type': 'supergroup', 'text': '@testbot'}))
check('гейт: без имени — не адресовано',
      not d._group_addressed({'chat_type': 'supergroup',
                              'text': 'привет всем'}))
check('гейт: имя в середине — не адресация',
      not d._group_addressed({'chat_type': 'supergroup',
                              'text': 'Лех, обращайся к @testbot'}))
check('гейт: префикс-коллизия (@testbotx) — не адресация',
      not d._group_addressed({'chat_type': 'supergroup',
                              'text': '@testbotx привет'}))
check('гейт: пустой текст в группе — не адресация',
      not d._group_addressed({'chat_type': 'supergroup', 'text': '  '}))
check('гейт: кеш имён — getMe вызван один раз', api.get_me_calls == 1)

# 3. Флаг и сбой getMe
d2, api2 = make_daemon(address_only=False)
check('флаг false: группа без имени — ход разрешён',
      d2._group_addressed({'chat_type': 'supergroup', 'text': 'привет'}))
d3, api3 = make_daemon()
api3.get_me_fail = True
check('сбой getMe: гейт выключен (прежнее поведение)',
      d3._group_addressed({'chat_type': 'supergroup', 'text': 'привет'}))
api3.get_me_fail = False
check('сбой getMe: повторная попытка удалась',
      not d3._group_addressed({'chat_type': 'supergroup',
                               'text': 'привет'}))

# 4. Демон: очередь харнеса
d, api = make_daemon()
d._process_updates([upd(1, ALLOW_ID, 'привет всем', chat_id=GROUP,
                        ctype='supergroup')])
check('демон: неадресованное — очередь пуста', d._turn._harness_q.qsize() == 0)
check('демон: неадресованное — inbox-аудит есть', len(d._inbox.inbox) == 1)
d._process_updates([upd(2, ALLOW_ID, '@TestBot привет', chat_id=GROUP,
                        ctype='supergroup')])
check('демон: адресованное — очередь непуста', d._turn._harness_q.qsize() == 1)
cid, rec = d._turn._harness_q.get()
check('демон: очередь — чат и текст верны',
      cid == GROUP and rec.get('text') == '@TestBot привет')
d._process_updates([upd(3, ALLOW_ID, 'привет')])
check('демон: личный чат — очередь непуста (гейт не мешает)',
      d._turn._harness_q.qsize() == 1)

# 4b. End-to-end: ход только на адресованное
d, api = make_daemon()
llm = FakeLLM()
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(4, ADMIN_ID, 'обычное сообщение', chat_id=GROUP,
                        ctype='supergroup')])
d._process_updates([upd(5, ADMIN_ID, '@TestBot ответь', chat_id=GROUP,
                        ctype='supergroup')])
t0 = time.time()
while time.time() - t0 < 5 and not llm.calls:
    time.sleep(0.05)
time.sleep(0.3)
check('end-to-end: ход только на адресованное (1 вызов LLM)',
      len(llm.calls) == 1)
sys_msg = (llm.calls[0][0] if llm.calls else {}).get('content') or ''
check('end-to-end: в системном промпте контекст чата группы',
      'id -100' in sys_msg)

# 5. Контекст текущего чата (fix получателя)
h = Harness(client=FakeLLM(), sessions=SessionStore())
h.handle(GROUP, 'вопрос', opts=HandleOpts(is_admin=True, chat_title='Пушистые животики'))
sys_c = h._llm.client.calls[-1][0]['content']
check('контекст: админ видит id и заголовок чата',
      'id -100' in sys_c and 'Пушистые животики' in sys_c)
check('контекст: инструкция про send без chat',
      'send' in sys_c and 'optional' in sys_c)
h2 = Harness(client=FakeLLM(), sessions=SessionStore())
h2.handle('100', 'вопрос', opts=HandleOpts(is_admin=False))
sys_u = h2._llm.client.calls[-1][0]['content']
check('контекст: user-роль — без блока чата',
      '# Current chat' not in sys_u)
h3 = Harness(client=FakeLLM(), sessions=SessionStore(), run=RunOpts(prompts={'admin': 'OVERRIDE-ПРОМПТ'}))
h3.handle('100', 'вопрос', opts=HandleOpts(is_admin=True, chat_title='Личка'))
sys_o = h3._llm.client.calls[-1][0]['content']
check('контекст: override не затирает блок чата',
      sys_o.startswith('OVERRIDE-ПРОМПТ') and 'id 100' in sys_o)

# 6. send без chat — текущий чат хода
d, api = make_daemon()
d._turn_ctx._harness_chat = GROUP
r = d._harness_tool('send', {'text': 'привет'})
check('send без chat: доставка в текущий чат',
      api.sent and api.sent[-1][0] == GROUP and r.get('chat_id') == GROUP)
d._harness_tool('send', {'chat': '42', 'text': 'иное'})
check('send с явным chat: уважается', api.sent[-1][0] == '42')
d4, api4 = make_daemon()   # без _harness_chat
try:
    d4._harness_tool('send', {'text': 'без контекста'})
    err = False
except agentd.CommandError:
    err = True
check('send без chat и без контекста: ошибка', err)
check('send без chat и без контекста: ничего не отправлено',
      api4.sent == [])

# 7. Схема send: chat необязателен
schema = next(s for s in agentd.HARNESS_TOOL_SCHEMAS
              if s['function']['name'] == 'send')
check('схема send: required только text',
      schema['function']['parameters']['required'] == ['text'])
check('схема send: chat в properties с пометкой',
      'chat' in schema['function']['parameters']['properties']
      and 'текущий' in schema['function']['parameters']['properties']
      ['chat'].get('description', ''))

print(f'всего проверок: {TOTAL}')
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
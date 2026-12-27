# -*- coding: utf-8 -*-
"""Юнит-тесты команды /wipe (команды чата, решение владельца 2026-12-18).

Проверяет: SessionStore.delete (ОЗУ + файл, не воскресает после
«рестарта», пустая/чужая сессия), перехват в handle (команда /wipe,
строгое совпадение, модель не вызывается, команда не остаётся
в истории; п88: дубль «/стереть» удалён — стал обычным текстом),
работа под исчерпанным потолком пользователя (перехват ДО
бюджет-гейта), доступность админу и пользователю, уровень демона —
квитанция в чат и пустая сессия.

Запуск: python test_harness_wipe.py (cwd не важен).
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
from tg_cli.harness import (BUDGET_TEXT, Harness, SessionStore, TokenBudget, WIPE_TEXT_DONE,
                            WIPE_TEXT_EMPTY, CtxOpts, HandleOpts)
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_wipe_unit'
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

    def complete(self, messages, tools=None):
        self.calls += 1
        return self.resp


def resp_text(text, total):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': total // 2,
                      'completion_tokens': total - total // 2,
                      'total_tokens': total}}


class FakeDay:
    def __init__(self):
        self.day = '2026-12-18'

    def __call__(self):
        return self.day


# 1. SessionStore.delete: ОЗУ + файл
path = TMP / 'sess.db'
store = SessionStore(path=path)
s = store.get(1)
s.history = [{'role': 'user', 'content': 'a'},
             {'role': 'assistant', 'content': 'b'}]
store.persist(1, s)
n = store.delete(1)
check('delete: возврат — число сообщений', n == 2)
check('delete: из ОЗУ убрана', 1 not in store.chats())
store2 = SessionStore(path=path)
check('delete: после «рестарта» не воскресает', 1 not in store2.chats())
check('delete: отсутствующая сессия — ноль', store2.delete(999) == 0)

store3 = SessionStore()
s3 = store3.get(2)
s3.history = [{'role': 'user', 'content': 'x'}]
check('delete: режим ОЗУ (без пути) работает', store3.delete(2) == 1)
check('delete: режим ОЗУ — сессия убрана', 2 not in store3.chats())

# 2. handle: перехват команд (история до команды — 2 сообщения)
llm = FakeLLM(resp_text('ок', 15))
h = Harness(llm, sessions=SessionStore(TMP / 'h.db'))
h.handle(7, 'привет')
r = h.handle(7, '/wipe')
check('/wipe: квитанция с числом', r['text'] == WIPE_TEXT_DONE.format(n=2))
check('/wipe: модель не вызывалась', llm.calls == 1)
check('/wipe: итераций ноль', r['iterations'] == 0)
check('/wipe: история пуста', h.sessions.get(7).history == [])

h.handle(7, 'привет снова')
r = h.handle(7, '  /стереть  ')
check('п88: дубль «/стереть» удалён — обычный текст модели',
      r['text'] == 'ок' and llm.calls == 3)
check('п88: «/стереть» не стёр историю (ход обычный: user+assistant)',
      len(h.sessions.get(7).history) == 4)

# 3. Пустая сессия — честная квитанция
r = h.handle(8, '/wipe')
check('пустая сессия: честная квитанция', r['text'] == WIPE_TEXT_EMPTY)

# 4. Строгое совпадение: варианты — обычный текст модели
llm2 = FakeLLM(resp_text('ок', 5))
h2 = Harness(llm2, sessions=SessionStore())
r = h2.handle(9, '/wipe привет')
check('строгое совпадение: «/wipe привет» — обычный текст',
      r['text'] == 'ок' and llm2.calls == 1)
r = h2.handle(9, '/WIPE')
check('строгое совпадение: регистр важен («/WIPE» — текст)',
      llm2.calls == 2)

# 5. Бюджет-гейт: стирание работает под потолком пользователя
day = FakeDay()
budget = TokenBudget(10, day_fn=day)
llm3 = FakeLLM(resp_text('ок', 15))
h3 = Harness(llm3, sessions=SessionStore(), ctx=CtxOpts(budget=budget))
h3.handle(10, 'первое', opts=HandleOpts(author_id='u1'))          # 15 токенов — потолок
r = h3.handle(10, '/wipe', opts=HandleOpts(author_id='u1'))
check('потолок: стирание работает под потолком',
      r['text'] == WIPE_TEXT_DONE.format(n=2) and not r['limited'])
r = h3.handle(10, 'обычное', opts=HandleOpts(author_id='u1'))
check('потолок: после стирания потолок продолжает действовать',
      r['text'] == BUDGET_TEXT and r['limited'])

# 6. Роли: доступно и админу, и пользователю
llm4 = FakeLLM(resp_text('ок', 5))
h4 = Harness(llm4, sessions=SessionStore())
h4.handle(11, 'сообщение', opts=HandleOpts(is_admin=True))
r = h4.handle(11, '/wipe', opts=HandleOpts(is_admin=True))
check('админ: стирание доступно', r['text'] == WIPE_TEXT_DONE.format(n=2))
r = h4.handle(11, '/wipe')
check('пользователь: стирание доступно', r['text'] == WIPE_TEXT_EMPTY)

# 7. Уровень демона: квитанция доезжает в чат (автор 777 — НЕ админ:
# owner_id='888'; доставка — п84: страховка доставляет user-финал
# всегда)
cfg_data = {'token': 'x', 'owner_id': '888',
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}}
p = TMP / 'cfg.json'
p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
cfg = Config(p)


class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


api = FakeAPI()
ctx = SimpleNamespace(config=cfg, api=api)
d = agentd.AgentDaemon(ctx, None, 'open')
d._core.harness._llm.client = FakeLLM(resp_text('первый ответ', 15))
threading.Thread(target=d._harness_loop, daemon=True).start()


def upd(uid, text, author='777'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': int(author), 'first_name': 'Юзер'}, 'text': text}}


d._process_updates([upd(1, 'привет')])
t0 = time.time()
while time.time() - t0 < 5 and not api.sent:
    time.sleep(0.05)
check('демон: первый ответ отправлен',
      api.sent and api.sent[0][1] == 'первый ответ')
d._process_updates([upd(2, '/wipe')])
t0 = time.time()
while time.time() - t0 < 5 and len(api.sent) < 2:
    time.sleep(0.05)
check('демон: /wipe — квитанция в чат',
      len(api.sent) == 2 and api.sent[1][1] == WIPE_TEXT_DONE.format(n=2))
check('демон: сессия чата пуста после стирания',
      d._core.harness.sessions.get('100').history == [])

# 8. п84 регресс (п69-инцидент 2026-12-19, чат 716828753): ответ
# модели (user-роль) доставляется страховкой — тула send нет, она
# срабатывает всегда; квитанция /wipe — системная (модель не
# вызывалась и не может отправить) — доставляется всегда
cfg_data2 = {'token': 'x', 'owner_id': '888',
             'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}}
p2 = TMP / 'cfg_user_insurance.json'
p2.write_text(json.dumps(cfg_data2, ensure_ascii=False), encoding='utf-8')
api2 = FakeAPI()
d2 = agentd.AgentDaemon(SimpleNamespace(config=Config(p2), api=api2),
                        None, 'open')
llm2 = FakeLLM(resp_text('ответ модели', 15))
d2._core.harness._llm.client = llm2
threading.Thread(target=d2._harness_loop, daemon=True).start()
d2._process_updates([upd(3, 'привет')])
t0 = time.time()
while time.time() - t0 < 5 and not api2.sent:
    time.sleep(0.05)
check('п84 user: ответ модели доставлен страховкой',
      api2.sent and api2.sent[0][1] == 'ответ модели')
d2._process_updates([upd(4, '/wipe')])
t0 = time.time()
while time.time() - t0 < 5 and len(api2.sent) < 2:
    time.sleep(0.05)
check('п84: квитанция /wipe доставлена (системная)',
      len(api2.sent) == 2 and api2.sent[1][1] == WIPE_TEXT_DONE.format(n=2))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
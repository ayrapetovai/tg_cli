# -*- coding: utf-8 -*-
"""Юнит-тесты команды /start (п89: приветствие от модели).

Проверяет: константы (START_COMMANDS/START_PROMPT); перехват в
handle (строгое совпадение после strip, метка «[сообщение #N]»);
ОДИН вызов модели с запросом «Скажи привет.» — без инструментов,
без истории сессии (сессия не создаётся); usage возвращается;
расход идёт в TokenBudget; под потолком у пользователя —
квитанция потолка (гейт ДО перехвата), админу доступно;
«/start привет»/«/START» — обычный текст; LLMError — наружу
(демон превращает в честный ответ); уровень демона — приветствие
доставляется в чат, история не засоряется.

Запуск: python test_harness_start.py (cwd не важен).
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
from tg_cli.harness import (BUDGET_TEXT, Harness, LLMError, SessionStore, START_COMMANDS,
                            START_PROMPT, TokenBudget, CtxOpts, HandleOpts)
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_start_unit'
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
    """Записывает последний вызов (messages/tools) — для проверок
    запроса /start."""

    def __init__(self, resp):
        self.resp = resp
        self.calls = 0
        self.last_msgs = None
        self.last_tools = None

    def complete(self, messages, tools=None):
        self.calls += 1
        self.last_msgs = messages
        self.last_tools = tools
        return self.resp


def resp_text(text, total):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': total // 2,
                      'completion_tokens': total - total // 2,
                      'total_tokens': total}}


# 1. Константы
check('п89: START_COMMANDS — только /start',
      START_COMMANDS == frozenset({'/start'}))
check('п89: START_PROMPT — «Скажи привет.»', START_PROMPT == 'Скажи привет.')

# 2. Перехват: один вызов модели, запрос — START_PROMPT
llm = FakeLLM(resp_text('Привет!', 10))
h = Harness(llm, sessions=SessionStore())
r = h.handle(5, '/start')
check('п89: ответ — текст модели', r['text'] == 'Привет!')
check('п89: итераций ноль', r['iterations'] == 0)
check('п89: один вызов модели', llm.calls == 1)
check('п89: запрос — START_PROMPT, без системного промпта',
      llm.last_msgs == [{'role': 'user', 'content': START_PROMPT}])
check('п89: инструменты не передаются', llm.last_tools is None)
check('п89: сессия не создаётся (истории нет)',
      5 not in h.sessions.chats())
check('п89: usage возвращается', r['usage']['total_tokens'] == 10)
check('п89: sent=False (демон доставляет текст)', r['sent'] is False)
check('п89: не системный и не limited',
      not r.get('system') and not r['limited'])

# 3. Строгое совпадение: варианты — обычный текст
llm2 = FakeLLM(resp_text('ок', 5))
h2 = Harness(llm2, sessions=SessionStore())
r = h2.handle(6, '/start привет')
check('п89: «/start привет» — обычный текст',
      r['text'] == 'ок' and llm2.calls == 1)
check('п89: «/start привет» попал в историю (обычный ход)',
      len(h2.sessions.get(6).history) == 2)
r = h2.handle(6, '/START')
check('п89: регистр важен («/START» — текст)', llm2.calls == 2)

# 4. Метка «[сообщение #N]» срезается — команда ловится
llm3 = FakeLLM(resp_text('Привет!', 7))
h3 = Harness(llm3, sessions=SessionStore())
r = h3.handle(7, '[сообщение #42] /start')
check('п89: метка «[сообщение #42] /start» — перехват',
      r['text'] == 'Привет!' and llm3.calls == 1)

# 5. Бюджет: гейт ДО перехвата (вызов реальный)
budget = TokenBudget(10)
llm4 = FakeLLM(resp_text('ок', 15))
h4 = Harness(llm4, sessions=SessionStore(), ctx=CtxOpts(budget=budget))
h4.handle(8, 'первое', opts=HandleOpts(author_id='u1'))          # 15 токенов — потолок
r = h4.handle(8, '/start', opts=HandleOpts(author_id='u1'))
check('п89: потолок: пользователь — квитанция потолка (гейт раньше)',
      r['text'] == BUDGET_TEXT and r['limited'])
check('п89: потолок: модель не вызывалась', llm4.calls == 1)
r = h4.handle(8, '/start', opts=HandleOpts(is_admin=True))
check('п89: админ: /start работает (потолок не действует)',
      r['text'] == 'ок' and llm4.calls == 2)
check('п89: расход /start админа учтён (наблюдаемость)',
      budget.spent(8) == 15 and budget.spent('u1') == 15)

# 6. LLMError — наружу (демон превращает в честный ответ в чат)


class BoomLLM:
    def complete(self, messages, tools=None):
        raise LLMError('boom')


h5 = Harness(BoomLLM(), sessions=SessionStore())
try:
    h5.handle(9, '/start', opts=HandleOpts(is_admin=True))
    check('п89: LLMError — наружу', False)
except LLMError:
    check('п89: LLMError — наружу', True)

# 7. Уровень демона: приветствие доезжает в чат (автор 888 — админ;
# доставка текста — п85: обычный путь админ-хода)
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
d._core.harness._llm.client = FakeLLM(resp_text('Привет! Рад тебя видеть.', 12))
threading.Thread(target=d._harness_loop, daemon=True).start()


def upd(uid, text, author='888'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Босс'},
        'from': {'id': int(author), 'first_name': 'Босс'}, 'text': text}}


d._process_updates([upd(1, '/start')])
t0 = time.time()
while time.time() - t0 < 5 and not api.sent:
    time.sleep(0.05)
check('демон: /start — приветствие доставлено в чат',
      api.sent and api.sent[0][1] == 'Привет! Рад тебя видеть.')
check('демон: /start — история сессии не засорена',
      d._core.harness.sessions.get('100').history == [])

# 8. harness.workdir (баг-репорт владельца 2026-12-23): каталога нет —
# демон создаёт его на старте; сбой создания старт не блокирует
wd8 = TMP / 'workdir_missing' / 'deep'      # нет ни каталога, ни родителя
check('тест: workdir до старта отсутствует', not wd8.exists())
cfg8 = {'token': 'x', 'owner_id': '888',
        'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                    'workdir': str(wd8)}}
p8 = TMP / 'cfg_wd.json'
p8.write_text(json.dumps(cfg8, ensure_ascii=False), encoding='utf-8')
d8 = agentd.AgentDaemon(SimpleNamespace(config=Config(p8), api=FakeAPI()),
                        None, 'open')
check('демон: harness.workdir отсутствует — создан на старте',
      wd8.is_dir())

# Сбой создания (родитель — файл): демон конструируется, старт не блокируется
f8 = TMP / 'not_a_dir_8'
f8.write_text('файл', encoding='utf-8')
bad8 = f8 / 'sub'
cfg8b = {'token': 'x', 'owner_id': '888',
         'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                     'workdir': str(bad8)}}
p8b = TMP / 'cfg_wd_bad.json'
p8b.write_text(json.dumps(cfg8b, ensure_ascii=False), encoding='utf-8')
try:
    d8b = agentd.AgentDaemon(SimpleNamespace(config=Config(p8b),
                                             api=FakeAPI()), None, 'open')
    check('демон: harness.workdir не создан (родитель — файл) — '
          'старт не блокируется', not bad8.exists() and d8b._core.harness
          and d8b._core.harness._instructions.workdir == str(bad8))
except Exception:
    check('демон: harness.workdir не создан (родитель — файл) — '
          'старт не блокируется', False)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

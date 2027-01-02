# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 6 харнеса: дневной токен-потолок на пользователя.

Проверяет: потолок достигнут — модель не вызывается, честный ответ;
счётчик растёт по расходу; 0 — не ограничен; изоляция пользователей;
админ под потолок не подпадает (решение владельца 2026-12-18) —
вызов есть, расход учитается; сброс при смене даты; мусор/отрицательные
в счётчик; история сессии при лимите не засоряется; на уровне демона —
лимит доезжает ответом в чат, админ — обычный ответ. п71: потолок
считается по нетто (total − кэш-чтения), кэш — отдельный счётчик.
п55.2 (решение владельца 2026-12-23): расход упавшего хода
(LLMError) засчитывается в потолок.

Запуск: python test_harness_limits.py (cwd не важен).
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
from tg_cli.harness import BUDGET_TEXT, Harness, LLMError, TokenBudget, CtxOpts, HandleOpts
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_limits_unit'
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


# 1-3. Потолок: счётчик, отказ, честный ответ
day = FakeDay()
budget = TokenBudget(10, day_fn=day)
llm = FakeLLM(resp_text('ок', 15))
h = Harness(llm, ctx=CtxOpts(budget=budget))
r1 = h.handle(1, 'первое', opts=HandleOpts(author_id='author-1'))
check('до потолка: ответ обычный', r1['text'] == 'ок' and not r1['limited'])
check('счётчик: расход учтён', budget.spent('author-1') == 15)
r2 = h.handle(1, 'второе', opts=HandleOpts(author_id='author-1'))
check('потолок: честный ответ', r2['text'] == BUDGET_TEXT
      and r2['limited'] and r2['iterations'] == 0)
check('потолок: модель второй раз не вызывалась', llm.calls == 1)
check('потолок: история сессии не засорена',
      len(h.sessions.get(1).history) == 2)   # только первая пара

# 4. Потолок 0 — не ограничен
budget0 = TokenBudget(0, day_fn=day)
llm = FakeLLM(resp_text('ок', 10 ** 6))
h = Harness(llm, ctx=CtxOpts(budget=budget0))
r = h.handle(2, 'много', opts=HandleOpts(author_id='x'))
check('потолок 0: не ограничен', r['text'] == 'ок' and not r['limited'])

# 5. Изоляция пользователей
day2 = FakeDay()
budget = TokenBudget(10, day_fn=day2)
llm = FakeLLM(resp_text('ок', 15))
h = Harness(llm, ctx=CtxOpts(budget=budget))
h.handle(3, 'от первого', opts=HandleOpts(author_id='a'))
r = h.handle(3, 'от второго', opts=HandleOpts(author_id='b'))
check('изоляция: второй пользователь не задет',
      r['text'] == 'ок' and not r['limited'])
check('изоляция: счётчики раздельные',
      budget.spent('a') == 15 and budget.spent('b') == 15)

# 5b. Админ под потолок не подпадает (решение владельца 2026-12-18):
# ключ token_cap_per_day только для остальных; расход админа учитается
day3 = FakeDay()
budget = TokenBudget(10, day_fn=day3)
llm_adm = FakeLLM(resp_text('ок', 15))
h = Harness(llm_adm, ctx=CtxOpts(budget=budget))
h.handle(6, 'первое', opts=HandleOpts(is_admin=True, author_id='boss'))
r = h.handle(6, 'второе', opts=HandleOpts(is_admin=True, author_id='boss'))
check('админ: потолок не действует (даже сверх)',
      r['text'] == 'ок' and not r['limited'])
check('админ: модель вызвана дважды', llm_adm.calls == 2)
check('админ: расход всё равно учитается', budget.spent('boss') == 30)
r2 = h.handle(6, 'третье', opts=HandleOpts(author_id='boss'))
check('не-админ: потолок действует', r2['text'] == BUDGET_TEXT
      and r2['limited'])

# 6. Сброс при смене даты
day.day = '2026-12-19'
check('смена даты: счётчик сброшен', budget.spent('author-1') == 0)
llm2 = FakeLLM(resp_text('снова ок', 5))
h2 = Harness(llm2, ctx=CtxOpts(budget=TokenBudget(10, day_fn=day)))
h2._usage.budget.add('author-1', 9)
r = h2.handle(4, 'новый день', opts=HandleOpts(author_id='author-1'))
check('смена даты: вызов снова разрешён', r['text'] == 'снова ок')

# 7. Мусор и отрицательные в счётчик
b = TokenBudget(100, day_fn=FakeDay())
b.add('k', -5)
b.add('k', 'abc')
b.add('k', None)
check('счётчик: мусор и отрицательные — ноль', b.spent('k') == 0)

# 8. Ключ по умолчанию — chat_id (нет author_id)
b = TokenBudget(100, day_fn=FakeDay())
h = Harness(FakeLLM(resp_text('ок', 7)), ctx=CtxOpts(budget=b))
h.handle(55, 'без автора')
check('ключ без author_id — chat_id', b.spent('55') == 7)

# 9. Уровень демона: лимит доезжает ответом в чат (автор 777 —
#    НЕ админ: админы под потолок не подпадают, п. 5b). Доставка —
#    п84 структурна: фейковая модель send не зовёт → страховка
#    доставляет финал (user-ход и админский ход 888 — одинаково)
cfg_data = {'token': 'x', 'owner_id': '888',
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                        'token_cap_per_day': 10}}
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


d._process_updates([upd(1, 'первое')])
t0 = time.time()
while time.time() - t0 < 5 and not api.sent:
    time.sleep(0.05)
check('демон: первый ответ отправлен',
      api.sent and api.sent[0][1] == 'первый ответ')
d._process_updates([upd(2, 'второе')])
t0 = time.time()
while time.time() - t0 < 5 and len(api.sent) < 2:
    time.sleep(0.05)
check('демон: при лимите — честный ответ в чат',
      len(api.sent) == 2 and api.sent[1][1] == BUDGET_TEXT)
check('демон: бюджет демона привязан к конфиг-ключу',
      d._core.harness._usage.budget.cap == 10)
# Админ под потолок не подпадает даже на уровне демона
d._process_updates([upd(3, 'от админа', author='888')])
t0 = time.time()
while time.time() - t0 < 5 and len(api.sent) < 3:
    time.sleep(0.05)
check('демон: админ сверх потолка — обычный ответ',
      len(api.sent) == 3 and api.sent[2][1] == 'первый ответ')

# 9b. п84 регресс (п69-инцидент 2026-12-19, чат 716828753): user-роль
# (автор 777) — тула send нет → страховка доставляет финал всегда
# (ответ не теряется); квитанция потолка — системная, всегда
# Свой файл истории (п214-дедуп): блок 9 выше пишет в дефолтный
# chat_history.db исходящие записи фейкового API (id 1..3) — общая
# БД заставила бы дедуп повторной доставки принять входящие id блока
# 9b за дубли; в бою id Telegram уникальны в чате, коллизия —
# артефакт фейкового API
cfg_data2 = {'token': 'x', 'owner_id': '888',
             'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                         'token_cap_per_day': 10,
                         'chat_history_path':
                             str(TMP / 'chat_history_ins.db')}}
p2 = TMP / 'cfg_user_insurance.json'
p2.write_text(json.dumps(cfg_data2, ensure_ascii=False), encoding='utf-8')
api2 = FakeAPI()
d2 = agentd.AgentDaemon(SimpleNamespace(config=Config(p2), api=api2),
                        None, 'open')
llm2 = FakeLLM(resp_text('ответ модели', 15))
d2._core.harness._llm.client = llm2
threading.Thread(target=d2._harness_loop, daemon=True).start()
d2._process_updates([upd(1, 'первое')])
t0 = time.time()
while time.time() - t0 < 5 and not api2.sent:
    time.sleep(0.05)
check('п84 user: ответ модели доставлен страховкой',
      api2.sent and api2.sent[0][1] == 'ответ модели')
d2._process_updates([upd(2, 'второе')])
t0 = time.time()
while time.time() - t0 < 5 and len(api2.sent) < 2:
    time.sleep(0.05)
check('п84: квитанция потолка доставлена (системная)',
      len(api2.sent) == 2 and api2.sent[1][1] == BUDGET_TEXT)

# 10. п71: потолок считается по нетто — кэш-чтения в расход не входят
day4 = FakeDay()
budget = TokenBudget(10, day_fn=day4)
llm4 = FakeLLM({'text': 'ок', 'tool_calls': [],
                'usage': {'prompt_tokens': 13, 'completion_tokens': 2,
                          'total_tokens': 15, 'cached_tokens': 10}})
h4 = Harness(llm4, ctx=CtxOpts(budget=budget))
r = h4.handle(70, 'кэш', opts=HandleOpts(author_id='c1'))
check('нетто-потолок: кэш в расход не входит (15−10=5)',
      budget.spent('c1') == 5)
check('нетто-потолок: кэш учтён отдельно', budget.cached_today() == 10)
check('нетто-потолок: total_today — нетто', budget.total_today() == 5)
r = h4.handle(70, 'второе', opts=HandleOpts(author_id='c1'))
check('нетто-потолок: второй вызов — место под потолком ещё есть',
      not r['limited'])
check('нетто-потолок: ровно 10 — потолок достигнут',
      budget.spent('c1') == 10)
r = h4.handle(70, 'третье', opts=HandleOpts(author_id='c1'))
check('нетто-потолок: третий вызов — потолок',
      r['limited'] and r['text'] == BUDGET_TEXT)

# 10b. Мусор в кэше и зажим
b = TokenBudget(100, day_fn=FakeDay())
b.add('k', 20, 15)
check('нетто: add — нетто 5, кэш 15',
      b.spent('k') == 5 and b.cached_today() == 15)
b.add('k', 5, 8)
check('нетто: кэш больше расхода — зажат расходом',
      b.spent('k') == 5 and b.cached_today() == 20)
b.add('k', 10, 'abc')
check('нетто: кэш-мусор — ноль',
      b.spent('k') == 15 and b.cached_today() == 20)

# 10c. Смена даты сбрасывает и кэш-счётчик
day5 = FakeDay()
b = TokenBudget(100, day_fn=day5)
b.add('k', 20, 15)
day5.day = '2026-12-20'
check('нетто: смена даты сбросила счётчик и кэш',
      b.spent('k') == 0 and b.cached_today() == 0)

# 10d. п55.2 (решение владельца 2026-12-23): расход упавшего хода
# (LLMError) засчитывается в потолок — токены успешных итераций
# до сбоя не теряются из дневного счётчика (как у TurnInterrupted)
class FailingLLM:
    """Первый вызов — расход 15 с тул-вызовом, второй — сбой модели."""

    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools=None):
        self.calls += 1
        if self.calls == 1:
            return {'text': 'думаю',
                    'tool_calls': [{'id': 'c1', 'name': 't',
                                    'arguments': {}}],
                    'usage': {'prompt_tokens': 10,
                              'completion_tokens': 5,
                              'total_tokens': 15,
                              'cached_tokens': 0}}
        raise LLMError('сбой модели (тест п55.2)')


day6 = FakeDay()
budget = TokenBudget(100, day_fn=day6)
llm6 = FailingLLM()
h6 = Harness(llm6, ctx=CtxOpts(budget=budget))
try:
    h6.handle(80, 'упавший ход', opts=HandleOpts(author_id='fail1'))
    check('п55.2: LLMError проброшен наверх', False)
except LLMError:
    check('п55.2: LLMError проброшен наверх', True)
check('п55.2: модель вызвана дважды (итерация + сбой)', llm6.calls == 2)
check('п55.2: расход упавшего хода засчитан в потолок (15)',
      budget.spent('fail1') == 15)
check('п55.2: история хода откачена (учёт не мешает откату)',
      len(h6.sessions.get(80).history) == 0)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

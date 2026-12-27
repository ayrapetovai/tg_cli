# -*- coding: utf-8 -*-
"""Юнит-тесты персистентности счётчиков токенов (п92: счётчики
выживают рестарт демона).

Решение владельца 2026-12-22: дата не хранится, история не ведётся;
запись — при выключении демона + каждые
harness.counter_update_interval минут (дефолт 30; 0 — выключено).
Решение владельца 2026-12-25: счётчики живут в реестре runtime.db
(meta harness_usage; файл harness.usage.json упразднён).
Проверяет: TokenBudget snapshot/restore (round-trip, мусор, зажим
кэша); Harness запись/чтение реестра (битый/отсутствующий снимок,
usage_store None); свойство Config; уровень демона (восстановление
на старте, запись при shutdown, тик интервала).

Запуск: python test_usage_persist.py (cwd не важен).
"""
import json
import shutil
import sqlite3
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
from tg_cli.harness import Harness, TokenBudget, CtxOpts, HandleOpts
from tg_cli.runtime_store import RuntimeErrorStore
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_usage_persist'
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
        self.day = '2026-12-22'

    def __call__(self):
        return self.day


day = FakeDay()

# 1. TokenBudget: snapshot/restore
b1 = TokenBudget(100, day_fn=day)
b1.add('a', 20, 15)          # нетто 5 + кэш 15
b1.add('b', 7)
snap = b1.snapshot()
check('п92: snapshot — нетто и кэш по пользователям',
      snap == {'a': {'used': 5, 'cached': 15},
               'b': {'used': 7, 'cached': 0}})
b2 = TokenBudget(100, day_fn=day)
b2.restore(snap)
check('п92: restore — round-trip',
      b2.spent('a') == 5 and b2.spent('b') == 7 and b2.cached_today() == 15)
b3 = TokenBudget(100, day_fn=day)
b3.add('old', 50)
b3.restore({'x': {'used': 'abc'}, 'y': 5, 'z': {'used': 10, 'cached': 3},
            'w': {'used': -7, 'cached': -3}})
check('п92: restore — мусор пропущен, отрицательные зажаты в ноль, '
      'старые счётчики очищены',
      b3.spent('old') == 0
      and b3.snapshot() == {'z': {'used': 10, 'cached': 3},
                            'w': {'used': 0, 'cached': 0}})

# 2. Harness: запись и чтение реестра (meta harness_usage)
dir1 = TMP / 'h1'
dir1.mkdir()
st1 = RuntimeErrorStore(dir1 / 'runtime.db')
h = Harness(FakeLLM(resp_text('ок', 15)), ctx=CtxOpts(budget=TokenBudget(100, day_fn=day), usage_store=st1))
h.handle(1, 'первое', opts=HandleOpts(author_id='u1'))
check('п92: до сохранения — реестр пуст', st1.get_usage() == {})
h.persist_usage()
data = st1.get_usage()
check('п92: сохранение — пользователь записан',
      data['users']['u1'] == {'used': 15, 'cached': 0})
h2 = Harness(FakeLLM(resp_text('ок', 15)), ctx=CtxOpts(budget=TokenBudget(100, day_fn=day), usage_store=st1))
check('п92: рестарт — расход восстановлен', h2._usage.budget.spent('u1') == 15)
h2.handle(1, 'второе', opts=HandleOpts(author_id='u1'))
check('п92: рестарт — новый расход прибавлен к восстановленному',
      h2._usage.budget.spent('u1') == 30)

# 3. Служебный расход (суммаризация)
for k, v in (('prompt_tokens', 100), ('completion_tokens', 23),
             ('total_tokens', 123), ('cached_tokens', 50)):
    h2._usage.service_usage[k] = v
h2.persist_usage()
data = st1.get_usage()
check('п92: служебные — записаны в реестр',
      data['service'] == {'prompt_tokens': 100, 'completion_tokens': 23,
                          'total_tokens': 123, 'cached_tokens': 50})
h3 = Harness(FakeLLM(resp_text('ок', 0)), ctx=CtxOpts(budget=TokenBudget(100, day_fn=day), usage_store=st1))
check('п92: рестарт — служебный расход восстановлен',
      h3._usage.service_usage['total_tokens'] == 123
      and h3._usage.service_usage['cached_tokens'] == 50)

# 4. Битый/отсутствующий снимок — чистый старт
dir2 = TMP / 'h2'
dir2.mkdir()
st2 = RuntimeErrorStore(dir2 / 'runtime.db')
conn = sqlite3.connect(str(dir2 / 'runtime.db'))
try:
    conn.execute(
        'CREATE TABLE IF NOT EXISTS meta ('
        "key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')")
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('harness_usage', '{битый')")
    conn.commit()
finally:
    conn.close()
h4 = Harness(FakeLLM(resp_text('ок', 0)), ctx=CtxOpts(budget=TokenBudget(100, day_fn=day), usage_store=st2))
check('п92: битый снимок — чистый старт без падения',
      h4._usage.budget.spent('u1') == 0 and h4._usage.service_usage['total_tokens'] == 0)
h4.persist_usage()
check('п92: битый снимок — перезаписан валидным',
      st2.get_usage() == {
          'users': {},
          'service': {'prompt_tokens': 0, 'completion_tokens': 0,
                      'total_tokens': 0, 'cached_tokens': 0}})
st3 = RuntimeErrorStore(dir2 / 'absent.db')
h5 = Harness(FakeLLM(resp_text('ок', 0)), ctx=CtxOpts(budget=TokenBudget(100, day_fn=day), usage_store=st3))
check('п92: отсутствующий снимок — чистый старт',
      h5._usage.budget.spent('u1') == 0
      and not (dir2 / 'absent.db').exists())

# 5. usage_store None — чистая память (прежние тесты не задеты)
h6 = Harness(FakeLLM(resp_text('ок', 9)), ctx=CtxOpts(budget=TokenBudget(100, day_fn=day)))
h6.handle(9, 'без хранилища', opts=HandleOpts(author_id='u9'))
h6.persist_usage()
check('п92: usage_store None — persist no-op', h6._usage.budget.spent('u9') == 9)

# 6. Свойство Config: counter_update_interval
def cfg_with(harness_section, name):
    p = TMP / f'{name}.json'
    p.write_text(json.dumps({'token': 'x', 'owner_id': '888',
                             'harness': harness_section},
                            ensure_ascii=False), encoding='utf-8')
    return Config(p)


check('п92: конфиг — дефолт 30',
      cfg_with({'enabled': False}, 'cfg_def').
      harness_counter_update_interval == 30.0)
check('п92: конфиг — мусор/отрицательное/bool → дефолт',
      all(cfg_with({'counter_update_interval': v}, f'cfg_bad{i}').
          harness_counter_update_interval == 30.0
          for i, v in enumerate(['abc', -5, True, None])))
check('п92: конфиг — дробные минуты допустимы',
      cfg_with({'counter_update_interval': 0.5}, 'cfg_float').
      harness_counter_update_interval == 0.5)

# 7. Уровень демона
class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


def upd(uid, text, author='777'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': int(author), 'first_name': 'Юзер'}, 'text': text}}


def make_daemon(name, harness_section=None, usage_data=None):
    """Демон в своём каталоге: реестр runtime.db — рядом с конфигом
    (демон передаёт Harness cfg.runtime)."""
    d_dir = TMP / name
    d_dir.mkdir()
    section = {'enabled': True, 'api_key': 'k', 'model': 'm'}
    section.update(harness_section or {})
    p = d_dir / 'config.json'
    p.write_text(json.dumps({'token': 'x', 'owner_id': '888',
                             'harness': section}, ensure_ascii=False),
                 encoding='utf-8')
    if usage_data is not None:
        RuntimeErrorStore(d_dir / 'runtime.db').set_usage(usage_data)
    api = FakeAPI()
    d = agentd.AgentDaemon(SimpleNamespace(config=Config(p), api=api),
                           None, 'open')
    d._core.harness._llm.client = FakeLLM(resp_text('ок', 15))
    return d, api


# 7a. Старт — счётчики восстановлены из реестра
usage_pre = {'users': {'777': {'used': 42, 'cached': 7}},
             'service': {'prompt_tokens': 10, 'completion_tokens': 5,
                         'total_tokens': 15, 'cached_tokens': 0}}
d, api = make_daemon('d_restore', usage_data=usage_pre)
check('п92: демон — на старте восстановлены',
      d._core.harness._usage.budget.spent('777') == 42
      and d._core.harness._usage.budget.cached_today() == 7
      and d._core.harness._usage.service_usage['total_tokens'] == 15)

# 7b. Выключение — счётчики записаны
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(1, 'первое')])
t0 = time.time()
while time.time() - t0 < 5 and not api.sent:
    time.sleep(0.05)
d.shutdown()
data = RuntimeErrorStore(TMP / 'd_restore' / 'runtime.db').get_usage()
check('п92: демон — shutdown записал счётчики',
      data['users']['777']['used'] == 57)   # 42 восстановленных + 15

# 7c. _counter_tick: интервалы
d2, _ = make_daemon('d_tick0',
                    harness_section={'counter_update_interval': 0})
d2._store._last_counter_save = time.time() - 10000
d2._counter_tick()
check('п92: тик — интервал 0: записи нет',
      RuntimeErrorStore(TMP / 'd_tick0' / 'runtime.db').get_usage() == {})

d3, _ = make_daemon('d_tick30')
d3._store._last_counter_save = time.time() - 10000
d3._counter_tick()
data = RuntimeErrorStore(TMP / 'd_tick30' / 'runtime.db').get_usage()
check('п92: тик — интервал прошёл: счётчики записаны, момент обновлён',
      'users' in data and 'service' in data
      and d3._store._last_counter_save > time.time() - 60)

d4, _ = make_daemon('d_tick_fresh')
d4._counter_tick()   # момент инициализации — интервал не прошёл
check('п92: тик — интервал не прошёл: записи нет',
      RuntimeErrorStore(TMP / 'd_tick_fresh' / 'runtime.db').get_usage() == {})

d5 = agentd.AgentDaemon(
    SimpleNamespace(config=cfg_with({'enabled': False}, 'cfg_noh'),
                    api=FakeAPI()), None, 'open')
d5._counter_tick()   # харнес выключен — тик без падений
check('п92: тик — харнес выключен: без падений', d5._core.harness is None)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

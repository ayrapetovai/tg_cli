# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 9 харнеса: состояние в agent status.

Проверяет: op_status при включённом харнесе несёт поле harness
(модель, сессии, токены за день, служебные токены); счётчики растут
по мере обработки; total_today суммирует пользователей; при
выключенном харнесе поля нет.

Запуск: python test_harness_status.py (cwd не важен).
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

from tg_cli import agentd
from tg_cli.config import Config
from tg_cli.harness import Harness, TokenBudget

TMP = Path(tempfile.gettempdir()) / 'tgcli_status_unit'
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


class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


class FakeLLM:
    def __init__(self, resp):
        self.resp = resp
        self.calls = 0

    def complete(self, messages, tools=None):
        self.calls += 1
        return self.resp


_sessions_n = [0]


def make(harness_on=True):
    # каждому демону свой файл сессий: дефолт лежит рядом с конфигом,
    # при одном TMP секции делили бы общую историю
    _sessions_n[0] += 1
    # merge_window 0: склейка п64 выключена — счётчики статуса
    # проверяются по отдельным ходам (склейка — test_harness_merge.py)
    cfg_data = {'token': 'x', 'admins': ['777'],
                'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                            'merge_window': 0, 'auto_report_admin': True,
                            'session_path': str(
                                TMP / f'harness.{_sessions_n[0]}.session')}}
    if not harness_on:
        cfg_data.pop('harness')
    p = TMP / f'cfg_{harness_on}.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI()
    return agentd.AgentDaemon(SimpleNamespace(config=cfg, api=api),
                              None, 'open'), api


def upd(uid, text='привет', author='777'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': author, 'first_name': 'Юзер'}, 'text': text}}


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


# 1. Статус при включённом харнесе: нули до обработки
d, api = make()
st = d.op_status({})
check('статус: поле harness есть', 'harness' in st)
h = st.get('harness') or {}
check('статус: модель из конфига', h.get('model') == 'm')
check('статус: до обработки — нули',
      h.get('sessions') == 0 and h.get('tokens_today') == 0
      and h.get('service_tokens') == 0
      and h.get('cached_today') == 0 and h.get('service_cached') == 0)

# 2. После сообщения: сессия и токены растут
resp = {'text': 'ок', 'tool_calls': [],
        'usage': {'prompt_tokens': 30, 'completion_tokens': 12,
                  'total_tokens': 42}}
d.harness.client = FakeLLM(resp)
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(1)])
check('статус: обработка дошла', wait_for(lambda: api.sent))
h = d.op_status({})['harness']
check('статус: сессия появилась', h['sessions'] == 1)
check('статус: токены за день учтены', h['tokens_today'] == 42)

# 3. total_today суммирует пользователей
b = TokenBudget(0)
b.add('a', 10)
b.add('b', 5)
b.add('a', 3)
check('total_today: сумма по пользователям', b.total_today() == 18)

# 3b. п71: статус — нетто и кэш-чтения раздельно
b = TokenBudget(0)
b.add('a', 40, 30)          # нетто 10, кэш 30
b.add('b', 5)               # нетто 5, кэша нет
d2, _ = make()
d2.harness.budget = b
h = d2.op_status({})['harness']
check('п71: tokens_today — нетто', h['tokens_today'] == 15)
check('п71: cached_today — кэш-чтения', h['cached_today'] == 30)

# 4. Выключен — поля нет
d_off, _ = make(harness_on=False)
check('статус: харнес выключен — поля нет',
      'harness' not in d_off.op_status({}))

# 5. Служебные токены видны отдельно (компактификация)
d, api = make()
good = '## Objective\n- цель\n\n## Next Move\n1. (none)'
big_resp = {'text': good, 'tool_calls': [],
            'usage': {'prompt_tokens': 500, 'completion_tokens': 0,
                      'total_tokens': 500}}
main_resp = {'text': 'ок', 'tool_calls': [],
             'usage': {'prompt_tokens': 5, 'completion_tokens': 5,
                       'total_tokens': 10}}


class ScriptLLM:
    def __init__(self):
        self.n = 0

    def complete(self, messages, tools=None):
        self.n += 1
        return big_resp if self.n >= 3 else main_resp


d.harness.client = ScriptLLM()
# Оценка запроса ЦЕЛИКОМ (sys + схемы + история): маленький override
# промпта и пустые схемы — арифметика предсказуема. Потолок 23 при
# окне 26: оценка 23 после 2-го хода — компактификация суммаризацией.
# Ходы — не-админа (888): п68-блок контекста чата добавляется только
# админскому промпту — арифметика оценок прежняя
d.harness.prompts = {'admin': 'S', 'user': 'S'}
d.harness.tool_schemas = []
d.harness.context_tokens = 26
d.harness.compact_keep = 10
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(2, 'у' * 30, author='888')])
d._process_updates([upd(3, 'а' * 30, author='888')])
check('служебные: обработка дошла', wait_for(lambda: len(api.sent) >= 2))
h = d.op_status({})['harness']
check('служебные: суммаризация учтена отдельно',
      h['service_tokens'] == 500 and h['tokens_today'] == 20
      and h.get('service_cached') == 0)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

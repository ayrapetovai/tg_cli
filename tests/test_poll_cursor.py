# -*- coding: utf-8 -*-
"""Юнит-тест п191: унификация конвенции курсора потребителей REPL.

Корень (живой тест владельца 2026-12-30 — два ответа бота, в ленту
попал один): фильтр кольца строгий (> after — документирован в
п185.2/п185.5), а курсор потребителя шёл по конвенции Bot API
(update_id + 1): после seq=1 курсор становился 2 — соседнее seq=2
попадаало под фильтр «2 > 2» — ложь и отсеивалось навсегда.
Вариант A (решение владельца 2026-12-30): единая конвенция
«последний обработанный id» (без +1); адаптеры прямого пути Bot API
(_direct при мёртвом демоне и фолбэк SessionNotRunning) конвертируют
в конвенцию Bot API («следующий»: offset=X отдаёт апдейты >= X).
Проверяет: приёмник — два подряд события в РАЗНЫХ опросах напечатаны
оба, курсор без +1; watch — то же + сохранение offset; _direct —
конвертация в bot-режиме без демона, как есть в user/demo;
SessionNotRunning-фолбэк — конвертация."""
import os
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_agentd
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.agentd_proto import SessionNotRunning
from tg_cli.commands_chatting import _ChattingFlow, _ChattingOut, \
    _chatting_receiver
from tg_cli.commands_common import _bot_events_get
from tg_cli.commands_send import cmd_watch

_orig_client_call = agentd.client_call


class _Cfg:
    """Конфиг-стаб клиента (порт/auth)."""
    agent_port = 12345
    agent_auth = 'x'


class _ApiRec:
    """Журнал вызовов get_updates (offset — как передан)."""

    def __init__(self):
        self.calls = []

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, **kwargs):
        self.calls.append(offset)
        return []


class _Ui:
    """UI-стаб: журнал строк + рендеры (watch/receiver)."""

    def __init__(self):
        self.lines = []

    def _add(self, tag, text):
        self.lines.append((tag, str(text)))

    def error(self, t):
        self._add('error', t)

    def warn(self, t):
        self._add('warn', t)

    def dim(self, t):
        self._add('dim', t)

    def print(self, t):
        self._add('print', t)

    def info(self, t):
        self._add('info', t)

    def success(self, t):
        self._add('success', t)

    def render_update(self, u):
        return f'upd {u.get("update_id")}'

    def render_chat_message(self, u):
        m = u.get('message') or {}
        return f'[{u.get("update_id")}] {m.get("text", "")}'

    def has(self, tag, frag):
        return any(t == tag and frag in s for t, s in self.lines)


# 1. Приёмник: два ПОСЛЕДОВАТЕЛЬНЫХ события в разных опросах —
#    напечатаны оба (сценарий владельца: seq=1, затем seq=2; старый
#    курсор +1 отсеивал второе фильтром «2 > 2»)
state1 = {'n': 0}
params1 = []
flow1 = _ChattingFlow(100, 1)


def _cc1(config, op, params=None, timeout=15.0):
    if op == 'status':
        return {'pid': 1}
    state1['n'] += 1
    params1.append(params)
    if state1['n'] == 1:
        return {'events': [{'update_id': 1, 'date': 1,
                            'message': {'chat': {'id': 42},
                                        'text': 'первое'}}],
                'count': 1, 'discrepancy': False}
    if state1['n'] == 2:
        return {'events': [{'update_id': 2, 'date': 2,
                            'message': {'chat': {'id': 42},
                                        'text': 'второе'}}],
                'count': 1, 'discrepancy': False}
    flow1.stop.set()
    return {'events': [], 'count': 0, 'discrepancy': False}


ctx1 = SimpleNamespace(demo=False, backend='bot', api=_ApiRec(),
                       config=SimpleNamespace(runtime=SimpleNamespace()))
ses1 = SimpleNamespace(api=ctx1.api, ui=_Ui(), chat=42, my_id=99,
                       ctx=ctx1)
out1 = _ChattingOut()
try:
    agentd.client_call = _cc1
    _chatting_receiver(ses1, flow1, out1)
finally:
    agentd.client_call = _orig_client_call
assert params1[1]['after'] == 1, params1    # курсор — последний обработанный id
lines1 = []
while True:
    try:
        lines1.append(flow1.pending.get_nowait())
    except queue.Empty:
        break
assert any('первое' in ln for ln in lines1), lines1
assert any('второе' in ln for ln in lines1), lines1   # второе НЕ отсеято
assert len(flow1.buf) == 2
print('1. п191 OK: приёмник — два подряд события в разных опросах '
      'напечатаны оба; курсор — «последний обработанный id» (без +1)')

# 2. watch: два последовательных update_id — напечатаны оба;
#    сохранённый offset = последний обработанный id
state2 = {'n': 0}
params2 = []
last_off2 = []


def _cc2(config, op, params=None, timeout=15.0):
    if op == 'status':
        return {'pid': 1}
    state2['n'] += 1
    params2.append(params)
    if state2['n'] == 1:
        return {'events': [{'update_id': 10, 'date': 1}],
                'count': 1, 'discrepancy': False}
    if state2['n'] == 2:
        return {'events': [{'update_id': 11, 'date': 2}],
                'count': 1, 'discrepancy': False}
    raise KeyboardInterrupt


ctx2 = SimpleNamespace(demo=False, backend='bot', api=_ApiRec(),
                       config=SimpleNamespace(last_offset=None,
                                              runtime=SimpleNamespace(),
                                              set_last_offset=last_off2.append))
ui2 = _Ui()
try:
    agentd.client_call = _cc2
    cmd_watch(ctx2, [], ui2)
finally:
    agentd.client_call = _orig_client_call
assert params2[1]['after'] == 10, params2   # курсор без +1
assert ui2.has('print', 'upd 10') and ui2.has('print', 'upd 11')
assert last_off2 and last_off2[-1] == 11    # сохранён — последний обработанный
print('2. п191 OK: watch — два последовательных update_id напечатаны; '
      'сохранённый offset = последний обработанный id')

# 3. Адаптер прямого пути: bot-режим без демона — конвертация
#    «последний» → «следующий»; user/demo — как есть
api3 = _ApiRec()
ctx3 = SimpleNamespace(demo=False, backend='bot', api=api3, config=_Cfg())
try:
    def _cc3(config, op, params=None, timeout=15.0):
        raise SessionNotRunning('демона нет')   # зонд — мёртв
    agentd.client_call = _cc3
    get3 = _bot_events_get(ctx3)
finally:
    agentd.client_call = _orig_client_call
get3(offset=5)
assert api3.calls == [6], api3               # «последний» → «следующий»
get3(offset=None)
assert api3.calls == [6, None], api3
# user-режим — как есть (DaemonUserApi: кольцо, строгий > after)
api3b = _ApiRec()
ctx3b = SimpleNamespace(demo=False, backend='user', api=api3b,
                        config=_Cfg())
get3b = _bot_events_get(ctx3b)
get3b(offset=5)
assert api3b.calls == [5], api3b
# demo — как есть (мок offset игнорирует)
api3c = _ApiRec()
ctx3c = SimpleNamespace(demo=True, backend='bot', api=api3c, config=_Cfg())
get3c = _bot_events_get(ctx3c)
get3c(offset=5)
assert api3c.calls == [5], api3c
print('3. п191 OK: _direct — bot без демона: конвертация +1; '
      'user/demo — как есть')

# 4. SessionNotRunning внутри _via_daemon (демон умер между зондом
#    и вызовом) — прямой фолбэк с конверсией
api4 = _ApiRec()
ctx4 = SimpleNamespace(demo=False, backend='bot', api=api4, config=_Cfg())
try:
    def _cc4(config, op, params=None, timeout=15.0):
        if op == 'status':
            return {'pid': 1}                # зонд — жив
        raise SessionNotRunning('демон умер')  # bot_events — мёртв
    agentd.client_call = _cc4
    get4 = _bot_events_get(ctx4)
finally:
    agentd.client_call = _orig_client_call
get4(offset=5)
assert api4.calls == [6], api4               # конвертация и в фолбэке
print('4. п191 OK: SessionNotRunning-фолбэк — прямой getUpdates '
      'с конверсией курсора')

print('п191 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

# -*- coding: utf-8 -*-
"""Юнит-тест п185.5: bot-опрос через кольцо демона.

Проверяет: op bot_events (after/limit/timeout; мусор — дефолты;
хвостовой срез limit; расхождение — after старше самого старого в
полном кольце; курсор впереди — без расхождения; пустое кольцо),
long-pull (_bot_events_wait: poller-паттерн «append под lock +
notify_all» будит ждущего немедленно; timeout без событий — возврат
пустого списка после ожидания), клиентскую маршрутизацию
_bot_events_get (bot-режим + демон доступен → кольцо; демон
недоступен/user/demo → прямой api.get_updates; socket_timeout →
клиентский таймаут, иначе ожидание + запас / поллинг-дефолт;
смерть демона между зондом и вызовом → прямой вызов внутри fn;
ошибка демона → TelegramError), watch и receiver через кольцо
(бот-режим + демон: апдейты из кольца, offset/приём — как прежде).
"""
import logging
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_agentd
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.agentd_proto import SessionNotRunning
from tg_cli.agentd_util import RAW_RING
from tg_cli.api import TelegramError
from tg_cli.commands_chatting import _ChattingFlow, _ChattingOut, \
    _chatting_receiver
from tg_cli.commands_common import (CommandError, _BOT_EVENTS_MARGIN,
                                    _BOT_EVENTS_POLL_TIMEOUT,
                                    _bot_events_get)
from tg_cli.commands_send import cmd_watch

_orig_client_call = agentd.client_call
_tmp = Path(tempfile.mkdtemp(prefix='tgcli_p1855_'))


def _mk():
    """Стаб демона (паттерн _mk2 test_user_events): __new__ +
    _init_state + lock/cond (п185.5: общий буфер self.cond =
    Condition(self.lock))."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.log = logging.getLogger('tg_cli.test_p1855')
    d.log.addHandler(logging.NullHandler())
    d.log.propagate = False
    d.lock = threading.RLock()
    d.cond = threading.Condition(d.lock)
    return d


def _fill(d, ids):
    """Заполнить кольцо сырыми апдейтами (poller-паттерн: append под
    lock + notify_all — п185.5)."""
    with d.lock:
        for uid in ids:
            d._counters.raw_ring.append({'update_id': uid,
                                         'message': {'text': f'м{uid}'}})
        d.cond.notify_all()


class _Cfg:
    """Конфиг-стаб клиента (порт/auth)."""
    agent_port = 12345
    agent_auth = 'x'


class _ApiBot:
    """Фейковый прямой API: журнал вызовов + правдоподобный ответ."""

    def __init__(self):
        self.calls = []

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, **kwargs):
        self.calls.append((offset, timeout, limit, socket_timeout))
        return [{'update_id': 1, 'message': {'text': 'прямой'}}]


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


# 1. op bot_events: after/limit/timeout; мусор — дефолты; хвостовой
#    срез; расхождение (after старше самого старого в полном кольце);
#    курсор впереди — без расхождения; пустое кольцо; op виден
#    диспетчеру
d1 = _mk()
_fill(d1, range(1, 6))
r = d1.op_bot_events({'after': 2, 'timeout': 0})
assert [e['update_id'] for e in r['events']] == [3, 4, 5]
assert r['count'] == 3 and r['discrepancy'] is False
# limit — срез ХВОСТА (свежие; прецедент op_tail/op_user_events)
r = d1.op_bot_events({'limit': 2, 'timeout': 0})
assert [e['update_id'] for e in r['events']] == [4, 5]
# after=0 — все; курсор впереди кольца — пусто, без расхождения
r = d1.op_bot_events({'after': 0, 'timeout': 0})
assert r['count'] == 5
r = d1.op_bot_events({'after': 100, 'timeout': 0})
assert r['events'] == [] and r['count'] == 0 and r['discrepancy'] is False
# мусор в параметрах — дефолты (after=0 → все, limit — потолок)
r = d1.op_bot_events({'after': 'x', 'limit': None, 'timeout': 'z'})
assert r['count'] == 5
# расхождение: кольцо полное (100), after=5 старше oldest=11
d1b = _mk()
_fill(d1b, range(1, RAW_RING + 11))          # в кольце 11..110
r = d1b.op_bot_events({'after': 5, 'timeout': 0})
assert r['discrepancy'] is True and r['count'] == RAW_RING
# пустое кольцо — пусто, без расхождения
d1c = _mk()
r = d1c.op_bot_events({'timeout': 0})
assert r['events'] == [] and r['count'] == 0 and r['discrepancy'] is False
assert callable(getattr(agentd.AgentDaemon, 'op_bot_events', None))
print('1. п185.5 OK: op bot_events — after/limit/timeout, мусор — '
      'дефолты, хвостовой срез, расхождение (полное кольцо + after '
      'старше oldest), пустое кольцо; op виден диспетчеру')

# 2. long-pull: poller-паттерн (append под lock + notify_all) будит
#    ждущего немедленно (латентность мс); timeout без событий —
#    возврат пустого списка после ожидания
d2 = _mk()
res2 = {}


def _waiter():
    res2['r'] = d2.op_bot_events({'after': 0, 'timeout': 5})


t2 = threading.Thread(target=_waiter, daemon=True)
t2.start()
time.sleep(0.2)                    # ждущий уснул на Condition.wait
_fill(d2, [1])                     # poller: append + notify_all
t0 = time.monotonic()
t2.join(timeout=3)
assert not t2.is_alive(), 'ожидание не проснулось'
assert time.monotonic() - t0 < 1.0          # латентность — мс
assert [e['update_id'] for e in res2['r']['events']] == [1]
# timeout без событий — пустой список после ожидания
d2b = _mk()
t0 = time.monotonic()
r2 = d2b.op_bot_events({'after': 0, 'timeout': 0.3})
elapsed = time.monotonic() - t0
assert r2['events'] == [] and r2['count'] == 0
assert 0.2 < elapsed < 2.0, elapsed
print('2. п185.5 OK: long-pull — notify будит ждущего немедленно '
      '(латентность мс); timeout без событий — пусто после ожидания')

# 3. Клиентская маршрутизация _bot_events_get: bot + демон доступен →
#    кольцо; params/таймауты; демон недоступен/user/demo → прямой;
#    смерть демона между зондом и вызовом → прямой внутри fn;
#    ошибка демона → TelegramError
api3 = _ApiBot()
ctx3 = SimpleNamespace(demo=False, backend='bot', api=api3, config=_Cfg())
calls3 = []


def _cc_ring(config, op, params=None, timeout=15.0):
    calls3.append((op, params, timeout))
    if op == 'status':
        return {'pid': 1}
    if op == 'bot_events':
        return {'events': [{'update_id': 7, 'message': {'text': 'кольцо'}}],
                'count': 1, 'discrepancy': False}
    raise AssertionError(f'неожиданный op: {op}')


try:
    agentd.client_call = _cc_ring
    get3 = _bot_events_get(ctx3)
    ups, epoch3 = get3(offset=None, timeout=0, limit=20)
    assert ups == [{'update_id': 7, 'message': {'text': 'кольцо'}}]
    assert epoch3 is None                    # в ответе мока эпохи нет (п210)
    assert api3.calls == []                       # прямой не вызывался
    assert calls3[0] == ('status', None, 2.0)     # зонд доступности
    assert calls3[1] == ('bot_events',
                         {'after': 0, 'limit': 20, 'timeout': 0.0},
                         _BOT_EVENTS_POLL_TIMEOUT)   # быстрый вызов
    # offset → after; socket_timeout → клиентский таймаут (приоритет)
    get3(offset=3, timeout=2, limit=100, socket_timeout=5)
    assert calls3[-1] == ('bot_events',
                          {'after': 3, 'limit': 100, 'timeout': 2.0}, 5.0)
    # без socket_timeout: ожидание + запас
    get3(offset=None, timeout=2, limit=100)
    assert calls3[-1][2] == 2.0 + _BOT_EVENTS_MARGIN
finally:
    agentd.client_call = _orig_client_call
# демон недоступен (зонд отказал) — прямой вызов, без bot_events
api3b = _ApiBot()
ctx3b = SimpleNamespace(demo=False, backend='bot', api=api3b, config=_Cfg())
try:
    def _cc_dead(config, op, params=None, timeout=15.0):
        raise SessionNotRunning('нет демона')
    agentd.client_call = _cc_dead
    get3b = _bot_events_get(ctx3b)
    ups, _epoch3b = get3b(offset=None, timeout=0, limit=20)
finally:
    agentd.client_call = _orig_client_call
assert ups[0]['message']['text'] == 'прямой'
assert api3b.calls == [(None, 0, 20, None)]
# user-режим — прямой ctx.api.get_updates (без зонда; user-путь — п185.1-4)
api3c = _ApiBot()
ctx3c = SimpleNamespace(demo=False, backend='user', api=api3c, config=_Cfg())
calls3c = []
try:
    def _cc_count(config, op, params=None, timeout=15.0):
        calls3c.append(op)
        return {'pid': 1}
    agentd.client_call = _cc_count
    get3c = _bot_events_get(ctx3c)
    get3c(offset=None, timeout=0, limit=20)
finally:
    agentd.client_call = _orig_client_call
assert calls3c == []                              # зонда нет — user-режим
assert api3c.calls == [(None, 0, 20, None)]
# demo — прямой (мок)
api3d = _ApiBot()
ctx3d = SimpleNamespace(demo=True, backend='bot', api=api3d, config=_Cfg())
get3d = _bot_events_get(ctx3d)
get3d(offset=None, timeout=0, limit=20)
assert api3d.calls == [(None, 0, 20, None)]
# смерть демона между зондом и вызовом — прямой внутри fn
api3e = _ApiBot()
ctx3e = SimpleNamespace(demo=False, backend='bot', api=api3e, config=_Cfg())
try:
    def _cc_dies(config, op, params=None, timeout=15.0):
        if op == 'status':
            return {'pid': 1}                     # зонд — жив
        raise SessionNotRunning('демон умер')     # bot_events — мёртв
    agentd.client_call = _cc_dies
    get3e = _bot_events_get(ctx3e)                # маршрутизация — кольцо
    ups, _epoch3e = get3e(offset=None, timeout=0, limit=20)
finally:
    agentd.client_call = _orig_client_call
assert ups[0]['message']['text'] == 'прямой'      # фолбэк внутри fn
assert api3e.calls == [(None, 0, 20, None)]
# ошибка демона (ok:false) — TelegramError (семантика watch/receiver)
try:
    def _cc_ce(config, op, params=None, timeout=15.0):
        if op == 'status':
            return {'pid': 1}
        raise CommandError('неизвестный op: bot_events')
    agentd.client_call = _cc_ce
    get3f = _bot_events_get(ctx3e)
    try:
        get3f(offset=None, timeout=0, limit=20)
        raise AssertionError('ожидался TelegramError')
    except TelegramError as e:
        assert 'bot_events' in str(e), str(e)
finally:
    agentd.client_call = _orig_client_call
print('3. п185.5 OK: маршрутизация — bot+демон → кольцо (params/'
      'таймауты: socket_timeout приоритет, иначе ожидание+запас, '
      'быстрый вызов — поллинг-дефолт); демон недоступен/user/demo → '
      'прямой; смерть между зондом и вызовом → фолбэк внутри fn; '
      'ошибка демона → TelegramError')

# 4. watch через кольцо (bot + демон): апдейты из кольца печатаются,
#    offset сохраняется; KeyboardInterrupt — остановка
state4 = {'n': 0}
last_off4 = []


def _cc_watch(config, op, params=None, timeout=15.0):
    if op == 'status':
        return {'pid': 1}
    state4['n'] += 1
    if state4['n'] == 1:
        return {'events': [{'update_id': 10, 'date': 1}],
                'count': 1, 'discrepancy': False}
    raise KeyboardInterrupt


ctx4 = SimpleNamespace(demo=False, backend='bot', api=_ApiBot(),
                       config=SimpleNamespace(last_offset=None,
                                              runtime=SimpleNamespace(),
                                              set_last_offset=last_off4.append))
ui4 = _Ui()
try:
    agentd.client_call = _cc_watch
    cmd_watch(ctx4, [], ui4)
finally:
    agentd.client_call = _orig_client_call
assert state4['n'] == 2                          # пачка + вызов-стоп
assert ui4.has('print', 'upd 10')                 # апдейт из кольца
assert last_off4 and last_off4[-1] == 10          # п191: offset = последний обработанный id
print('4. п185.5 OK: watch через кольцо — апдейты печатаются, offset '
      'сохраняется; KeyboardInterrupt — остановка')

# 5. receiver через кольцо (bot + демон): входящее сообщение целевого
#    чата — в ленту/буфер/счётчик (маршрутизация — _bot_events_get)
state5 = {'n': 0}
flow5 = _ChattingFlow(100, 1)


def _cc_recv(config, op, params=None, timeout=15.0):
    if op == 'status':
        return {'pid': 1}
    state5['n'] += 1
    if state5['n'] == 1:
        return {'events': [{'update_id': 20, 'date': 1,
                            'message': {'chat': {'id': 42},
                                        'text': 'из кольца'}}],
                'count': 1, 'discrepancy': False}
    flow5.stop.set()
    return {'events': [], 'count': 0, 'discrepancy': False}


ctx5 = SimpleNamespace(demo=False, backend='bot', api=_ApiBot(),
                       config=SimpleNamespace(runtime=SimpleNamespace()))
ses5 = SimpleNamespace(api=ctx5.api, ui=_Ui(), chat=42, my_id=99, ctx=ctx5)
out5 = _ChattingOut()
try:
    agentd.client_call = _cc_recv
    _chatting_receiver(ses5, flow5, out5)
finally:
    agentd.client_call = _orig_client_call
assert flow5.received[0] == 1
assert flow5.stop.is_set()
lines5 = []
while True:
    try:
        lines5.append(flow5.pending.get_nowait())
    except queue.Empty:
        break
assert any('из кольца' in ln for ln in lines5), lines5
assert len(flow5.buf) == 1                        # буфер сессии
print('5. п185.5 OK: receiver через кольцо — входящее целевого чата '
      'в ленте/буфере/счётчике (маршрутизация — _bot_events_get)')

print('п185.5 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

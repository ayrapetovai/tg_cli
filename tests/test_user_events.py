# -*- coding: utf-8 -*-
"""Юнит-тест п185.2: поток user-событий — кольцо демона + long-pull.

Проверяет: контракт events_tap UserApi (_push — очередь + tap;
_push_ring — только tap; _on_read — два канала: read_notify-колбэк
и ring-only пуш message_read; tap None — поведение как до п185),
кольцо демона (seq монотонен через «переподключения» — копия и
счётчик на стороне демона; maxlen — вытеснение старых), op
user_events (отказ без клиента; after/limit/timeout; мусор в
параметрах; пробуждение notify — латентность мс; метка расхождения
— конвенция tail), прокси get_updates DaemonUserApi (маппинг
offset→after, timeout/socket_timeout→клиентский таймаут, ошибки →
UserApiError), ветка message_read в receiver chatting (отметки
«прочитано» + дедуп read_shown) и резолв op диспетчером.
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
from tg_cli.agentd_util import USER_EVENT_RING
from tg_cli.commands_chatting import (_ChattingFlow, _ChattingOut,
                                      _chatting_receiver)
from tg_cli.commands_common import CommandError
from tg_cli.user_api import UserApi, UserApiError
from tg_cli.user_api_daemon import (DaemonUserApi, _EVENTS_MARGIN,
                                    _EVENTS_POLL_TIMEOUT)

_tmp = Path(tempfile.mkdtemp(prefix='tgcli_p1852_'))


def _mk_api():
    """UserApi без подключения (файла сессии нет — кэш имён пуст)."""
    return UserApi(str(_tmp / f's{_mk_api.n}'), 1, 'h')


_mk_api.n = 0


# 1. Контракт events_tap (UserApi): _push — очередь + tap; _push_ring —
#    только tap (кольцо); tap None — поведение как до п185
api1 = _mk_api()
assert api1.events_tap is None          # дефолт — кольца нет
got1 = []
api1.events_tap = got1.append
api1._push('message', {'text': 'м1'})
assert api1._rt.queue.qsize() == 1 and len(got1) == 1
assert got1[0]['update_id'] == 1 and 'message' in got1[0]
api1._push_ring('message_read', {'chat_id': 5, 'max_id': 2})
assert len(got1) == 2                   # кольцо получил
assert api1._rt.queue.qsize() == 1      # очередь НЕ тронута
assert 'message_read' in got1[1] and 'update_id' not in got1[1]
# tap None: _push_ring — no-op, _push — только очередь
api1.events_tap = None
api1._push_ring('message_read', {'chat_id': 5, 'max_id': 2})
api1._push('message', {'text': 'м2'})
assert api1._rt.queue.qsize() == 2
print('1a. п185.2 OK: events_tap — _push (очередь+tap), _push_ring '
      '(только tap), tap None — как до п185')

# 1b. _on_read — два канала: read_notify (локальный путь REPL) и
#     ring-only пуш (демон); каналы независимы
api1b = _mk_api()
reads = []
tapped = []
api1b.read_notify = lambda cid, mid: reads.append((cid, mid))
api1b.events_tap = tapped.append
_ev = SimpleNamespace(peer=SimpleNamespace(user_id=42, channel_id=None,
                                           chat_id=None),
                      max_id=7)
api1b._on_read(_ev)
assert reads == [(42, 7)]
assert tapped[0]['message_read'] == {'chat_id': 42, 'max_id': 7}
assert api1b._rt.queue.qsize() == 0     # ring-only: очередь цела
# голые/пустые события — оба канала молчат
n_r, n_t = len(reads), len(tapped)
api1b._on_read(SimpleNamespace(peer=None, max_id=7))
api1b._on_read(SimpleNamespace(peer=SimpleNamespace(user_id=42), max_id=0))
assert (len(reads), len(tapped)) == (n_r, n_t)
# фолбэк-путь: только read_notify (tap None) — поведение как до п185
api1c = _mk_api()
reads2 = []
api1c.read_notify = lambda cid, mid: reads2.append((cid, mid))
api1c._on_read(_ev)
assert reads2 == [(42, 7)]
# демон-путь: только tap (read_notify None) — ring-only пуш
api1d = _mk_api()
tapped2 = []
api1d.events_tap = tapped2.append
api1d._on_read(_ev)
assert tapped2[0]['message_read'] == {'chat_id': 42, 'max_id': 7}
assert 'update_id' not in tapped2[0]    # seq проставит демон (tap)
print('1b. п185.2 OK: _on_read — два независимых канала '
      '(read_notify / ring-only message_read), голые события — пропуск')

# 2. Кольцо демона: seq монотонен (копия + счётчик на стороне демона —
#    «переподключение» UserApi не сбрасывает курсор), maxlen — вытеснение


def _mk2():
    """Стаб демона (паттерн _mk38 test_agentd): __new__ + _init_state."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.log = logging.getLogger('tg_cli.test_p1852')
    d.log.addHandler(logging.NullHandler())
    d.log.propagate = False
    d.lock = threading.RLock()
    d._user._user_state = 'connected'
    d._user.user_api = object()
    return d


d2 = _mk2()
orig = {'date': 1, 'message': {'text': 'м'}}
d2._user_event_tap(orig)
assert orig == {'date': 1, 'message': {'text': 'м'}}   # копия — оригинал цел
ev = d2._user_events.user_ring[0]
assert ev['update_id'] == 1 and ev['date'] == 1
for i in range(4):
    d2._user_event_tap({'date': 2, 'message': {'text': f'м{i}'}})
assert [e['update_id'] for e in d2._user_events.user_ring] == [1, 2, 3, 4, 5]
assert d2._user_events.user_seq == 5
# «переподключение»: новый UserApi (счётчик с 1) — seq демона продолжает
d2._user_event_tap({'date': 3, 'message': {'text': 'после реконнекта'}})
assert d2._user_events.user_ring[-1]['update_id'] == 6
# maxlen: вытеснение старых (всего 111 событий; кольцо держит 12..111)
for i in range(USER_EVENT_RING + 5):
    d2._user_event_tap({'date': 4, 'message': {'text': 'x'}})
assert d2._user_events.user_seq == 111
assert len(d2._user_events.user_ring) == USER_EVENT_RING
assert d2._user_events.user_ring[0]['update_id'] == 12
assert d2._user_events.user_ring[-1]['update_id'] == 111
print('2. п185.2 OK: кольцо — seq демона монотонен (копия, оригинал цел), '
      'reconnect не сбрасывает курсор, maxlen вытесняет старые')

# 3. op_user_events: отказ без клиента; after/limit/timeout; мусор;
#    пробуждение notify; метка расхождения (конвенция tail)
d3 = _mk2()
d3._user._user_state = 'error'
try:
    d3.op_user_events({'after': 0})
    raise AssertionError('ожидался CommandError')
except CommandError as e:
    assert 'не подключён' in str(e), str(e)
d3._user._user_state = 'connected'
for i in range(5):
    d3._user_event_tap({'date': 1, 'message': {'text': f'm{i}'}})
r = d3.op_user_events({'after': 2, 'timeout': 0})
assert [e['update_id'] for e in r['events']] == [3, 4, 5]
assert r['count'] == 3 and r['discrepancy'] is False
# limit — срез ХВОСТА (свежие; прецедент op_tail)
r = d3.op_user_events({'limit': 2, 'timeout': 0})
assert [e['update_id'] for e in r['events']] == [4, 5]
# курсор впереди кольца — пусто, без расхождения (timeout=0 — мгновенно)
r = d3.op_user_events({'after': 100, 'timeout': 0})
assert r['events'] == [] and r['count'] == 0
assert r['discrepancy'] is False
# мусор в параметрах — дефолты (after=0 → все, limit — потолок)
r = d3.op_user_events({'after': 'x', 'limit': None, 'timeout': 'z'})
assert r['count'] == 5 and r['discrepancy'] is False
# long-pull: notify хендлера будит ожидание немедленно (латентность мс)
t0 = time.monotonic()
res = {}


def _waiter():
    res['r'] = d3.op_user_events({'after': 5, 'timeout': 5})


th = threading.Thread(target=_waiter, daemon=True)
th.start()
time.sleep(0.3)
d3._user_event_tap({'date': 2, 'message': {'text': 'свежее'}})
th.join(timeout=3)
assert not th.is_alive(), 'ожидание не проснулось от notify'
assert res['r']['events'][0]['update_id'] == 6
assert time.monotonic() - t0 < 3.0      # проснулся от notify, не от таймаута
# расхождение: полное кольцо + after старше самого старого → что есть + метка
d4 = _mk2()
for i in range(USER_EVENT_RING + 5):
    d4._user_event_tap({'date': 1, 'message': {'text': 'x'}})
# seq 1..105; кольцо держит 6..105 (maxlen)
oldest = d4._user_events.user_ring[0]['update_id']
assert oldest == 6
r = d4.op_user_events({'after': 1, 'timeout': 0})
assert r['discrepancy'] is True and r['count'] == USER_EVENT_RING
r = d4.op_user_events({'after': 50, 'timeout': 0})
assert r['discrepancy'] is False        # after не старше oldest
r = d4.op_user_events({'after': 0, 'timeout': 0})
assert r['discrepancy'] is False        # новый потребитель
print('3. п185.2 OK: op_user_events — отказ без клиента; after/limit/'
      'timeout; мусор → дефолты; notify будит ожидание (мс); '
      'расхождение — конвенция tail')

# 4. Прокси get_updates DaemonUserApi: маппинг в user_events
#    (offset→after; timeout — серверное ожидание; socket_timeout →
#    клиентский таймаут = ожидание+запас), ошибки → UserApiError
_orig_cc = agentd.client_call
_calls4 = []


def _fake_cc(config, op, params=None, timeout=15.0):
    _calls4.append((op, params, timeout))
    return {'events': [{'update_id': 1, 'date': 1, 'message': {}}],
            'count': 1, 'discrepancy': False}


class _Cfg4:
    agent_port = 12345
    agent_auth = 'x'
    throttle = (0.0, 0.0)


api4 = DaemonUserApi(_Cfg4())
agentd.client_call = _fake_cc
try:
    # форма команды updates: offset=None, timeout=0, limit по умолчанию
    ev4 = api4.get_updates()
    op, params, timeout = _calls4[-1]
    assert op == 'user_events'
    assert params == {'after': 0, 'limit': 100, 'timeout': 0.0}
    assert timeout == _EVENTS_POLL_TIMEOUT
    assert ev4 == [{'update_id': 1, 'date': 1, 'message': {}}]
    # форма receiver chatting: offset=seq, timeout=2, socket_timeout=5
    api4.get_updates(offset=123, timeout=2, limit=100, socket_timeout=5)
    op, params, timeout = _calls4[-1]
    assert params == {'after': 123, 'limit': 100, 'timeout': 2.0}
    assert timeout == 5.0
    # без socket_timeout: клиентский = ожидание + запас
    api4.get_updates(offset=5, timeout=2)
    assert _calls4[-1][2] == 2.0 + _EVENTS_MARGIN
    # limit прокидывается
    api4.get_updates(limit=20)
    assert _calls4[-1][1]['limit'] == 20

    def _raise_snr(config, op, params=None, timeout=15.0):
        raise agentd.SessionNotRunning('агент-сессия не запущена')

    def _raise_ce(config, op, params=None, timeout=15.0):
        raise CommandError('демон отказал: тест')

    for _raise, _frag in ((_raise_snr, 'демон не запущен'),
                          (_raise_ce, 'демон отказал: тест')):
        agentd.client_call = _raise
        try:
            api4.get_updates()
            raise AssertionError('ожидался UserApiError')
        except UserApiError as e:
            assert _frag in str(e), str(e)
finally:
    agentd.client_call = _orig_cc
print('4. п185.2 OK: прокси get_updates — offset→after, лимиты/таймауты '
      '(socket_timeout приоритет, иначе ожидание+запас), ошибки → '
      'UserApiError')

# 5. Receiver chatting: ветка message_read — отметки «прочитано» +
#    дедуп read_shown; чужие сообщения — пропуск (как прежде)


class _Api5:
    """Фейковый api приёма: первая пачка — read+чужое сообщение,
    вторая — дубль read (дедуп), третья — стоп."""

    def __init__(self, flow):
        self.flow = flow
        self.calls = 0

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None):
        self.calls += 1
        if self.calls == 1:
            return [{'update_id': 1, 'date': 1,
                     'message_read': {'chat_id': 42, 'max_id': 3}},
                    {'update_id': 2, 'date': 1,
                     'message': {'chat': {'id': 99}, 'text': 'чужой'}}]
        if self.calls == 2:
            return [{'update_id': 3, 'date': 1,
                     'message_read': {'chat_id': 42, 'max_id': 3}}]
        self.flow.stop.set()
        return []


flow5 = _ChattingFlow(100, 1)
# п185.5: receiver маршрутизирует поллинг через _bot_events_get(ses.ctx)
# — ctx-стаб (user-режим: прямой api.get_updates без демона)
_api5 = _Api5(flow5)
ses5 = SimpleNamespace(api=_api5, ui=None, chat=42, my_id=99,
                       ctx=SimpleNamespace(demo=False, backend='user',
                                           api=_api5))
out5 = _ChattingOut()
out5.sent_msgs = {2: 100.0, 3: 100.0, 7: 100.0}
_chatting_receiver(ses5, flow5, out5)
assert out5.read_shown == {2, 3}        # ≤max_id=3; #7 — позже
lines = []
while True:
    try:
        lines.append(flow5.pending.get_nowait())
    except queue.Empty:
        break
assert len(lines) == 2                  # дубль read (вызов 2) — без новых строк
assert all('прочитано' in ln for ln in lines)
assert any('#2' in ln for ln in lines) and any('#3' in ln for ln in lines)
assert flow5.received[0] == 0           # read-события — не принятые сообщения
print('5. п185.2 OK: receiver — ветка message_read (отметки «прочитано», '
      'дедуп read_shown); чужие сообщения — пропуск')

# 6. Резолв диспетчером + контракт маршрутизации потока
assert callable(getattr(agentd.AgentDaemon, 'op_user_events', None))
assert callable(getattr(agentd.AgentDaemon, 'op_user_call', None))
assert callable(getattr(DaemonUserApi, 'get_updates', None))
print('6. п185.2 OK: op_user_events/op_user_call видны диспетчеру; '
      'DaemonUserApi.get_updates — прокси-метод')

print('п185.2 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

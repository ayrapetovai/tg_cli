# -*- coding: utf-8 -*-
"""Юнит-тест п190: зеркало исходящих бота демона в raw_ring.

Bot API не возвращает боту его собственные сообщения (в getUpdates
их нет) — демон дописывает свои отправки в кольцо синтетическими
апдейтами (out: True + bot_send — метка «Бот:» в ленте REPL).
Проверяет: генерация зеркала из _log_sent (форма: текст/правка/
медиа/ответ, полный текст без усечения, account='user' — пропуск,
голый демон — не падает, from из _bot_me, update_id монотонны в
синтетической области); op bot_events mirror_after (opt-in: без
параметра синтетика исключена, 0 — вся, курсор — только старше,
мусор — как без параметра; входящий after — как прежде; notify
будит ждущего; discrepancy — только входящие); клиентская
маршрутизация _bot_events_get (mirror_offset → mirror_after в
params; прямой путь игнорирует); приёмник (зеркало в ленте/буфере,
входящий курсор синтетикой НЕ двигается, курсор зеркала — двигается);
render_chat_message — метка «Бот:» для bot_send, «Вы:» для out."""
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_agentd
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli import ui as ui_mod
from tg_cli.agentd_interaction import SentExtra
from tg_cli.agentd_mirror import mirror_bot_out
from tg_cli.agentd_util import BOT_MIRROR_ID_BASE, RAW_RING
from tg_cli.commands_chatting import _ChattingFlow, _ChattingOut, \
    _chatting_receiver
from tg_cli.commands_common import _bot_events_get

_orig_client_call = agentd.client_call


def _mk():
    """Стаб демона (паттерн test_bot_events): __new__ + _init_state +
    lock/cond (общий буфер self.cond = Condition(self.lock))."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.log = logging.getLogger('tg_cli.test_p190')
    d.log.addHandler(logging.NullHandler())
    d.log.propagate = False
    d.lock = threading.RLock()
    d.cond = threading.Condition(d.lock)
    return d


class _Cfg:
    """Конфиг-стаб клиента (порт/auth)."""
    agent_port = 12345
    agent_auth = 'x'


class _ApiBot:
    """Фейковый прямой API: журнал вызовов get_updates."""

    def __init__(self):
        self.calls = []

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, **kwargs):
        self.calls.append((offset, timeout, limit, socket_timeout))
        return [{'update_id': 1, 'message': {'text': 'прямой'}}]


class _Ui:
    """UI-стаб приёмника: журнал строк + рендеры."""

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


# 1. Генерация зеркала: _log_sent → синтетика в raw_ring
d1 = _mk()
d1._core._bot_me = {'id': 42, 'first_name': 'ТестБот'}
d1._log_sent(100, {'message_id': 5, 'date': 1700000500},
             'ответ бота', 'answer')
ring1 = list(d1._counters.raw_ring)
assert len(ring1) == 1, ring1
u1 = ring1[0]
assert u1['update_id'] >= BOT_MIRROR_ID_BASE
m1 = u1['message']
assert m1['out'] is True and m1['bot_send'] is True
assert m1['text'] == 'ответ бота'
assert m1['chat'] == {'id': 100}
assert m1['message_id'] == 5 and u1['date'] == 1700000500
assert m1['from'] == {'id': 42, 'is_bot': True,
                      'first_name': 'ТестБот'}
# монотонность синтетики + полный текст (rec усечён — зеркало нет)
long_text = 'о' * 500
d1._log_sent(100, {'message_id': 6, 'date': 1700000501},
             long_text, 'send')
ring1 = list(d1._counters.raw_ring)
assert ring1[1]['update_id'] > ring1[0]['update_id']
assert ring1[1]['message']['text'] == long_text
assert len(d1._store.sent_log[-1]['text']) < len(long_text)
# правка — edited_message (не message)
d1._log_sent(100, {'message_id': 5, 'date': 1700000502},
             'правка', 'edit')
u_edit = list(d1._counters.raw_ring)[-1]
assert 'edited_message' in u_edit and 'message' not in u_edit
# медиа: фото — маркер + подпись; reply_to — reply_to_message
d1._log_sent(100, {'message_id': 7, 'date': 1700000503}, 'подпись',
             'media', extra=SentExtra(media='photo', reply_to=7))
u_photo = list(d1._counters.raw_ring)[-1]['message']
assert u_photo['photo'] == [{'file_id': None}]
assert u_photo['caption'] == 'подпись' and 'text' not in u_photo
assert u_photo['reply_to_message'] == {'message_id': 7}
# account='user' — НЕ зеркалируется (user-зона — своё зеркало, п186)
n_before = len(d1._counters.raw_ring)
d1._log_sent(100, {'message_id': 8, 'date': 1700000504}, 'user-текст',
             'send', extra=SentExtra(account='user'))
assert len(d1._counters.raw_ring) == n_before
# нет _bot_me (сбой getMe) — без from, запись есть
d1b = _mk()
d1b._log_sent(100, {'message_id': 1, 'date': 1}, 'текст', 'send')
assert 'from' not in list(d1b._counters.raw_ring)[0]['message']
# голый демон тестов (без кольца/cond) — пропуск, не падает
mirror_bot_out(SimpleNamespace(),
               {'chat_id': 1, 'message_id': 2, 'date': 3,
                'origin': 'send'}, 'текст')
print('1. п190 OK: зеркало из _log_sent — форма апдейта (out/'
      'bot_send/chat/text/from), монотонная синтетика, полный текст, '
      'правка — edited_message, медиа/ответ, user — пропуск, '
      'голый демон — не падает')

# 2. op bot_events: mirror_after — opt-in курсор синтетики
d2 = _mk()
with d2.lock:
    for uid in (1, 2, 3):
        d2._counters.raw_ring.append({'update_id': uid,
                                      'message': {'text': f'м{uid}'}})
    for i in (1, 2):
        d2._counters.raw_ring.append(
            {'update_id': BOT_MIRROR_ID_BASE + i, 'date': 1,
             'message': {'out': True, 'bot_send': True,
                         'text': f'б{i}'}})
# без параметра — синтетика ИСКЛЮЧЕНА (это не апдейты)
r = d2.op_bot_events({'after': 0, 'timeout': 0})
assert [e['update_id'] for e in r['events']] == [1, 2, 3]
# mirror_after=0 — вся синтетика из кольца
r = d2.op_bot_events({'after': 0, 'timeout': 0, 'mirror_after': 0})
assert [e['update_id'] for e in r['events']] == \
    [1, 2, 3, BOT_MIRROR_ID_BASE + 1, BOT_MIRROR_ID_BASE + 2]
# курсор — только старше него
r = d2.op_bot_events({'after': 0, 'timeout': 0,
                      'mirror_after': BOT_MIRROR_ID_BASE + 1})
assert [e['update_id'] for e in r['events']] == \
    [1, 2, 3, BOT_MIRROR_ID_BASE + 2]
# входящий after — как прежде (территории независимы)
r = d2.op_bot_events({'after': 2, 'timeout': 0, 'mirror_after': 0})
assert [e['update_id'] for e in r['events']] == \
    [3, BOT_MIRROR_ID_BASE + 1, BOT_MIRROR_ID_BASE + 2]
# мусор mirror_after — как без параметра (синтетика исключена)
r = d2.op_bot_events({'after': 0, 'timeout': 0, 'mirror_after': 'x'})
assert [e['update_id'] for e in r['events']] == [1, 2, 3]
# discrepancy: полное кольцо, oldest — только входящие
d2c = _mk()
with d2c.lock:
    for uid in range(11, 101):                    # 90 входящих
        d2c._counters.raw_ring.append({'update_id': uid,
                                       'message': {}})
    for i in range(10):                           # 10 синтетик
        d2c._counters.raw_ring.append(
            {'update_id': BOT_MIRROR_ID_BASE + i, 'message': {}})
r = d2c.op_bot_events({'after': 5, 'timeout': 0})
assert r['discrepancy'] is True                   # oldest=11 > after=5
# кольцо из одной синтетики — расхождения нет (входящих не отстало)
d2d = _mk()
with d2d.lock:
    for i in range(RAW_RING):
        d2d._counters.raw_ring.append(
            {'update_id': BOT_MIRROR_ID_BASE + i, 'message': {}})
r = d2d.op_bot_events({'after': 5, 'timeout': 0})
assert r['discrepancy'] is False
print('2. п190 OK: op bot_events mirror_after — opt-in (без параметра '
      'синтетика исключена, 0 — вся, курсор — старше, мусор — дефолт); '
      'входящий after независим; discrepancy — только по входящим')

# 3. long-pull: запись зеркала (notify_all из _log_sent) будит ждущего
d3 = _mk()
res3 = {}


def _waiter3():
    res3['r'] = d3.op_bot_events({'after': 0, 'timeout': 5,
                                  'mirror_after': 0})


t3 = threading.Thread(target=_waiter3, daemon=True)
t3.start()
time.sleep(0.2)                    # ждущий уснул на Condition.wait
d3._log_sent(42, {'message_id': 9, 'date': 2}, 'ответ зеркала',
             'answer')
t0 = time.monotonic()
t3.join(timeout=3)
assert not t3.is_alive(), 'ожидание не проснулось'
assert time.monotonic() - t0 < 1.0
assert res3['r']['events'][0]['message']['text'] == 'ответ зеркала'
print('3. п190 OK: long-pull — запись зеркала будит ждущего '
      'немедленно (латентность мс)')

# 4. Клиентская маршрутизация: mirror_offset → mirror_after в params;
#    без него параметра нет; прямой путь mirror_offset игнорирует
ctx4 = SimpleNamespace(demo=False, backend='bot', api=_ApiBot(),
                       config=_Cfg())
calls4 = []


def _cc4(config, op, params=None, timeout=15.0):
    calls4.append((op, params, timeout))
    if op == 'status':
        return {'pid': 1}
    return {'events': [], 'count': 0, 'discrepancy': False}


try:
    agentd.client_call = _cc4
    get4 = _bot_events_get(ctx4)
    get4(offset=3, timeout=2, limit=100, socket_timeout=5,
         mirror_offset=BOT_MIRROR_ID_BASE + 5)
    assert calls4[-1][1]['mirror_after'] == BOT_MIRROR_ID_BASE + 5
    get4(offset=3, timeout=2, limit=100, socket_timeout=5)
    assert 'mirror_after' not in calls4[-1][1]
finally:
    agentd.client_call = _orig_client_call
# user-режим: прямой путь принимает mirror_offset и игнорирует его
api4b = _ApiBot()
ctx4b = SimpleNamespace(demo=False, backend='user', api=api4b,
                        config=_Cfg())
get4b = _bot_events_get(ctx4b)
get4b(offset=None, timeout=0, limit=20, mirror_offset=7)
assert api4b.calls == [(None, 0, 20, None)]
print('4. п190 OK: клиент — mirror_offset → mirror_after в params; '
      'None — параметра нет; прямой путь игнорирует')

# 5. Приёмник: зеркало в ленте/буфере; входящий курсор синтетикой НЕ
#    двигается; курсор зеркала — двигается
state5 = {'n': 0}
params5 = []
flow5 = _ChattingFlow(100, 1)


def _cc5(config, op, params=None, timeout=15.0):
    if op == 'status':
        return {'pid': 1}
    state5['n'] += 1
    params5.append(params)
    if state5['n'] == 1:
        return {'events': [
            {'update_id': 20, 'date': 1,
             'message': {'chat': {'id': 42}, 'text': 'входящее'}},
            {'update_id': BOT_MIRROR_ID_BASE + 1, 'date': 2,
             'message': {'chat': {'id': 42}, 'message_id': 55,
                         'out': True, 'bot_send': True,
                         'text': 'ответ бота'}}],
            'count': 2, 'discrepancy': False}
    flow5.stop.set()
    return {'events': [], 'count': 0, 'discrepancy': False}


ctx5 = SimpleNamespace(demo=False, backend='bot', api=_ApiBot(),
                       config=SimpleNamespace(runtime=SimpleNamespace()))
ses5 = SimpleNamespace(api=ctx5.api, ui=_Ui(), chat=42, my_id=99,
                       ctx=ctx5)
out5 = _ChattingOut()
try:
    agentd.client_call = _cc5
    _chatting_receiver(ses5, flow5, out5)
finally:
    agentd.client_call = _orig_client_call
assert params5[0].get('mirror_after') == 0          # opt-in с нуля
assert params5[1]['after'] == 20                    # п191: курсор — последний обработанный id
assert params5[1]['mirror_after'] == BOT_MIRROR_ID_BASE + 1
lines5 = []
while True:
    try:
        lines5.append(flow5.pending.get_nowait())
    except queue.Empty:
        break
assert any('входящее' in ln for ln in lines5), lines5
assert any('ответ бота' in ln for ln in lines5), lines5
assert len(flow5.buf) == 2                          # буфер сессии
assert flow5.received[0] == 1                        # зеркало — своё, не входящее
print('5. п190 OK: приёмник — зеркало в ленте/буфере; входящий '
      'курсор синтетикой не двигается, курсор зеркала — двигается; '
      'счётчик входящих не растёт')

# 6. Метка в ленте: bot_send — «Бот:», out без него — «Вы:»
ui6 = ui_mod.UI(force_color=False)
upd6 = {'update_id': 1, 'date': 1700000500, 'message': {
    'chat': {'id': 42}, 'message_id': 55, 'out': True,
    'bot_send': True, 'text': 'ответ бота'}}
line6 = ui6.render_chat_message(upd6)
assert 'Бот:' in line6, line6
upd6b = {'update_id': 2, 'date': 1700000501, 'message': {
    'chat': {'id': 42}, 'message_id': 56, 'out': True,
    'text': 'своё'}}
line6b = ui6.render_chat_message(upd6b)
assert 'Вы:' in line6b and 'Бот:' not in line6b, line6b
print('6. п190 OK: render_chat_message — «Бот:» для синтетики '
      'зеркала, «Вы:» для обычного out')

print('п190 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

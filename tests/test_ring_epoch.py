# -*- coding: utf-8 -*-
"""Юнит-тест п210: эпоха кольца демона — валидность курсоров потребителя.

Проблема (инцидент владельца 2027-01-01): seq user-кольца демона и
синтетические id зеркала исходящих бота считаются от начала ПРОЦЕССА —
после перезапуска демона нумерация начинается заново, а курсор
потребителя REPL (chatting/watch) живёт в потоке клиента и перезапуск
переживает (DaemonUserApi — сокет на вызов, порт тот же: сессия
прозрачно продолжается на новом демоне). Старый курсор молча
отфильтровывает свежие события строгим фильтром `>` (метка
расхождения — только для полного кольца). Решение (вариант Б
владельца): ops bot_events/user_events включают в ответы эпоху —
время старта процесса демона; потребитель по её смене сбрасывает
курсоры в ноль и переспрашивает кольцо (кольцо новое — дублей нет).

Проверяет: _boot_epoch демона (атрибут класса None — стабы без
_init_state; эпоху ставит _init_state; ответ ops содержит эпоху);
DaemonUserApi пишет last_events_epoch из ответа op
user_events (форма возврата — список, контракт UserApi цел); fn
_bot_events_get возвращает (updates, epoch): кольцо — эпоха из
ответа, user-атрибут api, прямой/demo — None; предикат
_ring_epoch_changed и хелпер учёта эпохи _ring_epoch_update;
приёмник chatting — смена эпохи: сброс курсоров (offset/mirror_seen)
в ноль и переспрос; watch — старт с offset=None (п211: конфигный
last_offset не читается) и сброс при смене эпохи (п210)."""
import logging
import os
import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_agentd
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tg_cli.commands_send as commands_send_mod
from tg_cli import agentd
from tg_cli.agentd_util import BOT_MIRROR_ID_BASE
from tg_cli.commands_chatting import (_ChattingFlow, _ChattingOut,
                                      _chatting_receiver)
from tg_cli.commands_common import (_bot_events_get, _ring_epoch_changed,
                                    _ring_epoch_update)
from tg_cli.commands_send import cmd_watch
from tg_cli.user_api_daemon import DaemonUserApi

_orig_client_call = agentd.client_call


def _mk():
    """Стаб демона (паттерн test_bot_mirror + user-клиент test_user_events):
    __new__ + _init_state + lock/cond + подключённый user-клиент."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.log = logging.getLogger('tg_cli.test_p210')
    d.log.addHandler(logging.NullHandler())
    d.log.propagate = False
    d.lock = threading.RLock()
    d.cond = threading.Condition(d.lock)
    d._user._user_state = 'connected'
    d._user.user_api = object()
    return d


# 1. Демон: _boot_epoch — атрибут класса None (стабы без _init_state);
# _init_state ставит эпоху (время старта процесса); ответ ops
# bot_events/user_events содержит эпоху
assert agentd.AgentDaemon._boot_epoch is None      # атрибут класса — стабы
daemon1 = _mk()
assert isinstance(daemon1._boot_epoch, float)      # эпоху ставит _init_state
daemon1._boot_epoch = 12345.5                      # детерминированная эпоха
daemon1._user_event_tap({'date': 1, 'message': {'text': 'м'}})
resp1 = daemon1.op_user_events({'after': 0, 'timeout': 0})
assert resp1['epoch'] == 12345.5, resp1
assert resp1['count'] == 1
daemon1._counters.raw_ring.append(
    {'update_id': 7, 'message': {'text': 'кольцо'}})
resp2 = daemon1.op_bot_events({'after': 0, 'timeout': 0})
assert resp2['epoch'] == 12345.5, resp2
daemon1._boot_epoch = None                         # стаб без эпохи
resp3 = daemon1.op_user_events({'after': 0, 'timeout': 0})
assert resp3['epoch'] is None, resp3
print('1. п210 OK: _boot_epoch — атрибут класса None (стабы без '
      '_init_state); _init_state ставит эпоху; ops user_events/'
      'bot_events включают эпоху в ответ')

# 2. DaemonUserApi: last_events_epoch — пишется из ответа op
# user_events (инициализация — None; нет эпохи в ответе — None);
# форма возврата — список (контракт UserApi цел)
class _Cfg:
    """Конфиг-стаб клиента (порт/auth)."""
    agent_port = 12345
    agent_auth = 'x'


api2 = DaemonUserApi(_Cfg())
assert api2.last_events_epoch is None              # до первого опроса


def _cc2(config, op, params=None, timeout=15.0):
    return {'events': [{'update_id': 3, 'message': {'text': 'u'}}],
            'count': 1, 'discrepancy': False, 'epoch': 999.0}


try:
    agentd.client_call = _cc2
    events2 = api2.get_updates(offset=None, timeout=0, limit=10)
finally:
    agentd.client_call = _orig_client_call
assert events2 == [{'update_id': 3, 'message': {'text': 'u'}}], events2
assert api2.last_events_epoch == 999.0, api2.last_events_epoch


def _cc2b(config, op, params=None, timeout=15.0):
    return {'events': [], 'count': 0, 'discrepancy': False}


try:
    agentd.client_call = _cc2b
    api2.get_updates(offset=None, timeout=0, limit=10)
finally:
    agentd.client_call = _orig_client_call
assert api2.last_events_epoch is None              # нет эпохи в ответе — None
print('2. п210 OK: DaemonUserApi — last_events_epoch из ответа op '
      'user_events; возврат — список (контракт UserApi цел)')


# 3. fn _bot_events_get: возврат (updates, epoch) — кольцо: эпоха из
# ответа; user-режим: атрибут api; api без атрибута (локальный
# UserApi/demo) и демо — None
class _ApiRec:
    """Фейковый прямой API: журнал вызовов get_updates."""

    def __init__(self):
        self.calls = []

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, **kwargs):
        self.calls.append(offset)
        return [{'update_id': 1, 'message': {'text': 'прямой'}}]


class _ApiEpoch:
    """Прямой api с эпохой кольца (как DaemonUserApi после опроса)."""
    last_events_epoch = 777.0

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, **kwargs):
        return [{'update_id': 2, 'message': {'text': 'u'}}]


ctx3 = SimpleNamespace(demo=False, backend='bot', api=_ApiRec(),
                       config=SimpleNamespace())


def _cc3(config, op, params=None, timeout=15.0):
    if op == 'status':
        return {'pid': 1}
    return {'events': [{'update_id': 5, 'message': {'text': 'кольцо'}}],
            'count': 1, 'discrepancy': False, 'epoch': 555.0}


try:
    agentd.client_call = _cc3
    get3 = _bot_events_get(ctx3)
    updates3, epoch3 = get3(offset=None, timeout=0, limit=20)
finally:
    agentd.client_call = _orig_client_call
assert updates3 == [{'update_id': 5, 'message': {'text': 'кольцо'}}]
assert epoch3 == 555.0, epoch3
# user-режим — эпоха из атрибута api
ctx3b = SimpleNamespace(demo=False, backend='user', api=_ApiEpoch(),
                        config=SimpleNamespace())
get3b = _bot_events_get(ctx3b)
updates3b, epoch3b = get3b(offset=None, timeout=0, limit=20)
assert epoch3b == 777.0, epoch3b
# api без атрибута (локальный UserApi) — None
ctx3c = SimpleNamespace(demo=False, backend='user', api=_ApiRec(),
                        config=SimpleNamespace())
get3c = _bot_events_get(ctx3c)
updates3c, epoch3c = get3c(offset=None, timeout=0, limit=20)
assert epoch3c is None
# демо — прямой путь, None
ctx3d = SimpleNamespace(demo=True, backend='bot', api=_ApiRec(),
                        config=SimpleNamespace())
get3d = _bot_events_get(ctx3d)
updates3d, epoch3d = get3d(offset=None, timeout=0, limit=20)
assert epoch3d is None
print('3. п210 OK: fn возвращает (updates, epoch) — кольцо: эпоха из '
      'ответа; user: атрибут api; api без атрибута/демо — None')

# 4. Предикат _ring_epoch_changed: перезапуск — только когда обе
# эпохи известны и различаются (первый опрос/прямой путь — не
# перезапуск)
assert not _ring_epoch_changed(None, 1.0)          # первый опрос — запись
assert not _ring_epoch_changed(1.0, None)          # прямой путь — эпохи нет
assert not _ring_epoch_changed(None, None)
assert not _ring_epoch_changed(1.0, 1.0)           # тот же демон
assert _ring_epoch_changed(1.0, 2.0)               # перезапуск
assert _ring_epoch_changed(2.0, 1.0)               # сравнение — по неравенству
# хелпер учёта эпохи в лупе поллинга: (перезапуск?, новая эпоха) —
# прямой путь (None) сохраняет последнюю известную эпоху
assert _ring_epoch_update(None, 1.0) == (False, 1.0)
assert _ring_epoch_update(1.0, None) == (False, 1.0)
assert _ring_epoch_update(1.0, 1.0) == (False, 1.0)
assert _ring_epoch_update(1.0, 2.0) == (True, 2.0)
print('4. п210 OK: _ring_epoch_changed — перезапуск только когда обе '
      'эпохи известны и различаются; _ring_epoch_update — учёт эпохи '
      'в лупе (прямой путь сохраняет известную эпоху)')

# 5. Приёмник chatting: перезапуск демона (смена эпохи) — курсоры
# сбрасываются в ноль и переспрос (инцидент владельца: ответ бота
# после перезапуска не дошёл до сессии — старый mirror_seen
# отфильтровал свежую синтетику счётчика заново начавшегося процесса)
class _Ui:
    """UI-стаб приёмника: журнал строк + рендеры."""

    def __init__(self):
        self.lines = []

    def _add(self, tag, text):
        self.lines.append((tag, str(text)))

    def error(self, text):
        self._add('error', text)

    def warn(self, text):
        self._add('warn', text)

    def dim(self, text):
        self._add('dim', text)

    def print(self, text):
        self._add('print', text)

    def info(self, text):
        self._add('info', text)

    def success(self, text):
        self._add('success', text)

    def render_update(self, update):
        return f'upd {update.get("update_id")}'

    def render_chat_message(self, update):
        message = update.get('message') or {}
        return f'[{update.get("update_id")}] {message.get("text", "")}'


poll_state5 = {'n': 0}
poll_params5 = []
flow5 = _ChattingFlow(100, 1)


def _cc5(config, op, params=None, timeout=15.0):
    if op == 'status':
        return {'pid': 1}
    poll_state5['n'] += 1
    poll_params5.append(params)
    if poll_state5['n'] == 1:
        # старый демон (эпоха 1.0): ответ бота — зеркало (синтетика)
        return {'events': [
            {'update_id': BOT_MIRROR_ID_BASE + 1, 'date': 1,
             'message': {'chat': {'id': 42}, 'message_id': 55,
                         'out': True, 'bot_send': True,
                         'text': 'ответ-1'}}],
            'count': 1, 'discrepancy': False, 'epoch': 1.0}
    if poll_state5['n'] == 2:
        # новый демон (эпоха 2.0): кольцо пусто — свежая синтетика
        # (счётчик процесса заново) старым курсором отфильтрована
        return {'events': [], 'count': 0, 'discrepancy': False,
                'epoch': 2.0}
    # переспрос после сброса — курсоры в нуле
    if poll_state5['n'] == 3:
        return {'events': [
            {'update_id': BOT_MIRROR_ID_BASE + 1, 'date': 2,
             'message': {'chat': {'id': 42}, 'message_id': 56,
                         'out': True, 'bot_send': True,
                         'text': 'ответ-после-перезапуска'}}],
            'count': 1, 'discrepancy': False, 'epoch': 2.0}
    # 4-й опрос — выход из лупа приёмника
    flow5.stop.set()
    return {'events': [], 'count': 0, 'discrepancy': False,
            'epoch': 2.0}


ctx5 = SimpleNamespace(demo=False, backend='bot', api=_ApiRec(),
                       config=SimpleNamespace(runtime=SimpleNamespace()))
ses5 = SimpleNamespace(api=ctx5.api, ui=_Ui(), chat=42, my_id=99, ctx=ctx5)
out5 = _ChattingOut()
try:
    agentd.client_call = _cc5
    _chatting_receiver(ses5, flow5, out5)
finally:
    agentd.client_call = _orig_client_call
# переспрос после сброса — курсоры в нуле (after и mirror_after)
assert poll_params5[2].get('after') == 0, poll_params5[2]
assert poll_params5[2].get('mirror_after') == 0, poll_params5[2]
feed_lines5 = []
while True:
    try:
        feed_lines5.append(flow5.pending.get_nowait())
    except queue.Empty:
        break
assert any('ответ-1' in line for line in feed_lines5), feed_lines5
assert any('ответ-после-перезапуска' in line
           for line in feed_lines5), feed_lines5
print('5. п210 OK: приёмник — смена эпохи: сброс курсоров в ноль и '
      'переспрос; оба ответа в ленте')

# 6. watch (п210+п211): старт с offset=None (конфигный last_offset=99 —
# принадлежит мёртвому кольцу, на старт не влияет); первый опрос
# двигает курсор (событие update_id 7); смена эпохи (перезапуск) —
# offset сбрасывается в ноль; 3-й опрос — KeyboardInterrupt
# (остановка), сохранённый offset — None
class _UiWatch:
    """UI-стаб watch: журнал строк."""

    def __init__(self):
        self.lines = []

    def _add(self, tag, text):
        self.lines.append((tag, str(text)))

    def error(self, text):
        self._add('error', text)

    def warn(self, text):
        self._add('warn', text)

    def dim(self, text):
        self._add('dim', text)

    def print(self, text):
        self._add('print', text)

    def info(self, text):
        self._add('info', text)

    def success(self, text):
        self._add('success', text)

    def render_update(self, update):
        return f'upd {update.get("update_id")}'


poll_state6 = {'n': 0}
poll_offsets6 = []          # offset каждого опроса (аргумент fn)
saved_offsets6 = []         # вызовы set_last_offset


def _mk_get6(ctx_unused):
    """Фейковая замена _bot_events_get в commands_send: 1-й опрос —
    событие (курсор становится ненулевым), 2-й — смена эпохи
    (перезапуск демона), 3-й — выход из лупа."""

    def _fn(offset=None, timeout=0, limit=100, socket_timeout=None,
            mirror_offset=None):
        poll_offsets6.append(offset)
        poll_state6['n'] += 1
        if poll_state6['n'] == 1:
            # эпоха старая: событие двигает курсор (update_id 7)
            return [{'update_id': 7, 'message': {'text': 'm'}}], 1.0
        if poll_state6['n'] == 2:
            return [], 2.0                          # смена — перезапуск
        raise KeyboardInterrupt                     # offset должен быть None

    return _fn


# п211: runtime — заглушка для _remember_files (в событии нет медиа)
ctx6 = SimpleNamespace(demo=False, backend='bot',
                       config=SimpleNamespace(
                           last_offset=99, runtime=SimpleNamespace(),
                           set_last_offset=saved_offsets6.append))
ui6 = _UiWatch()
_orig_get6 = commands_send_mod._bot_events_get
commands_send_mod._bot_events_get = _mk_get6
try:
    cmd_watch(ctx6, [], ui6)
finally:
    commands_send_mod._bot_events_get = _orig_get6
# старт — None (не 99 из конфига); 2-й опрос — с двигавшимся
# курсором (7); 3-й после смены эпохи — None (сброс). Сохранения:
# после 1-го опроса — 7 (п191), при остановке — None (сброс)
assert poll_offsets6 == [None, 7, None], poll_offsets6
assert saved_offsets6 == [7, None], saved_offsets6
print('6. п210+п211 OK: watch — старт с offset=None (конфиг не читает); '
      'смена эпохи: offset сброшен в ноль, сохранённый offset — None')

print('п210 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
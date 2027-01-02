# -*- coding: utf-8 -*-
"""Юнит-тесты квитанций демона о нераспознанном голосовом (п129).

Голосовое не распознано — демон сам сообщает в чат (без LLM, при
ЛЮБОМ состоянии харнеса — прецедент п128): ошибка распознавания
(любая, включая «модель не установлена») или тишина вместо речи
(«речь не услышана»). Хвост (история → inbox → очередь харнеса)
не меняется: аудит цел. Групповой чат не адресован боту — тишина.
Дедупликации нет — по одной квитанции на сообщение.

Запуск: python test_voice_receipt.py (cwd не важен).
"""
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path

# Герметичность секретов (п103 уровень 1): MemoryStore вместо keyring
# ОС (run_all.py ставит то же значение)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd


class _Hist:
    """Фейковая история чата: записи собираются для проверок."""

    def __init__(self):
        self.records = []

    def record(self, d):
        self.records.append(d)


class _Daemon(agentd.AgentDaemon):
    """Минимальный демон для voice-воркера: атрибуты хвоста +
    перехват квитанций (_send_answer) и гейта адресации.
    Наследование от AgentDaemon — паттерн «голого демона»
    (кастомный __init__ без super-вызова, как AgentDaemon.__new__):
    хелперы воркера (_voice_apply_result/_record_inbox/
    _voice_harness_offer/_voice_receipt/_voice_drain_lost —
    вынесены из _voice_transcript_loop) резолвятся по
    наследованию; переопределения стаба приоритетны."""

    def __init__(self, harness=True, addressed=True):
        agentd._init_state(self)
        self.log = logging.getLogger('test_voice_receipt')
        self.stop_event = threading.Event()
        self._core._voice_q = queue.Queue()
        # п214: состояние voice-конвейера — как у демона
        # (_init_harness_fields): pending/in-flight
        self._core._voice_pending = []
        self._core._voice_inflight = None
        self.lock = threading.Lock()
        # Condition НА self.lock — как у демона (notify_all внутри
        # with self.lock требует общий lock)
        self.cond = threading.Condition(self.lock)
        self._inbox.inbox = []
        self._inbox.inbox_bytes = 0
        self._inbox.received = 0
        self._inbox.dropped = 0
        self._store._chathistory = _Hist()
        self.ctx = None            # патч транскрипции ctx игнорирует
        self._core.harness = object() if harness else None
        self.enqueued = []
        self.sent = []              # квитанции: (cid, текст)
        self._addressed = addressed

    def _room(self, line_b):
        return True

    def _group_addressed(self, d):
        return self._addressed

    def _harness_enqueue(self, cid_s, d):
        self.enqueued.append((cid_s, d))

    def _send_answer(self, cid, text):
        self.sent.append((cid, text))
        return True


def _voice_update(mid):
    return {'chat_id': '111', 'message_id': mid, 'media': 'voice',
            'file_id': 'fid1', 'text': None}


def _case(res, harness=True, addressed=True):
    """Одно голосовое через воркер: (демон, поток). Фейк-распознавание
    res подменяет _agent_voice_transcript на время прогона; хвост
    воркера — настоящий (история → inbox → очередь харнеса)."""
    d = _Daemon(harness=harness, addressed=addressed)
    orig = agentd._agent_voice_transcript
    agentd._agent_voice_transcript = lambda ctx, dd: res
    try:
        # п214: update_id (707) в pending — как при постановке через
        # _process_updates; воркер обязан освободить его в finally
        d._core._voice_pending.append(707)
        d._core._voice_q.put(('111', _voice_update(7), 50, True, 707))
        t = threading.Thread(
            target=agentd.AgentDaemon._voice_transcript_loop,
            args=(d,), daemon=True)
        t.start()
        # Ждём хвост (inbox); квитанция досылается тем же потоком
        # воркера до проверки остановки — после join состояние
        # финальное
        deadline = time.time() + 5.0
        while time.time() < deadline and not d._inbox.inbox:
            time.sleep(0.02)
        assert d._inbox.inbox, 'воркер не выполнил хвост'
        d.stop_event.set()
        t.join(timeout=5)
        assert not t.is_alive()
        # п214: после разбора pending/in-flight очищены (иначе
        # offset залип бы на этом голосовом)
        assert d._core._voice_pending == [], d._core._voice_pending
        assert d._core._voice_inflight is None, d._core._voice_inflight
    finally:
        agentd._agent_voice_transcript = orig
    return d


# 1. Модель не установлена (живой кейс владельца): ошибка в запись +
# квитанция в чат; хвост цел (аудит + очередь харнеса)
d = _case({'error': 'модель распознавания не установлена — '
                    'voice setup [модель]'})
assert len(d.sent) == 1, d.sent
cid, text = d.sent[0]
assert cid == '111', d.sent
assert 'не распознано' in text and '#7' in text, text
assert 'voice setup' in text, text
rec = d._inbox.inbox[0]
assert rec.get('transcript_error'), rec
assert 'transcript' not in rec, rec
assert d._store._chathistory.records[0].get('transcript_error'), 'аудит цел'
assert d.enqueued and d.enqueued[0][0] == '111', d.enqueued

# 2. Речь не услышана (транскрипт пуст) — тоже квитанция
d = _case({'text': None})
assert len(d.sent) == 1, d.sent
assert 'речь не услышана' in d.sent[0][1], d.sent
rec = d._inbox.inbox[0]
assert 'transcript' not in rec and 'transcript_error' not in rec, rec
assert d.enqueued, 'хвост цел'

# 3. Успешное распознавание — тихо
d = _case({'text': 'привет мир'})
assert d.sent == [], d.sent
assert d._inbox.inbox[0].get('transcript') == 'привет мир'

# 4. Любая ошибка распознавания — квитанция (решение 1а)
d = _case({'error': 'RuntimeError: обрыв сети'})
assert len(d.sent) == 1 and 'обрыв сети' in d.sent[0][1], d.sent

# 5. Харнес выключен — квитанция всё равно доезжает (сценарий
# владельца: модель не установлена, LLM ни при чём)
d = _case({'error': 'модель распознавания не установлена — '
                    'voice setup [модель]'}, harness=False)
assert len(d.sent) == 1, d.sent
assert d.enqueued == [] and d._inbox.inbox, 'хвост: inbox цел, очереди нет'

# 6. Групповой чат не адресован боту — тишина (этикет групп),
# аудит цел
d = _case({'error': 'сбой движка'}, addressed=False)
assert d.sent == [], d.sent
assert d._inbox.inbox[0].get('transcript_error'), 'аудит цел'

# 7. Не голосовое (воркер получил None) — без квитанции и полей
d = _case(None)
assert d.sent == [], d.sent
rec = d._inbox.inbox[0]
assert 'transcript' not in rec and 'transcript_error' not in rec, rec

# 8. п214 (решение владельца 2027-01-02): сбой обработки предмета не
# убивает воркер — warning в журнал, следующий предмет обрабатывается
# (иначе один сбой молча убивал бы всю очередь — живой кейс:
# перезапуск убивал воркер посреди предмета)
d = _Daemon()
_recs8 = []


class _Cap8(logging.Handler):
    def emit(self, record):
        _recs8.append(record.getMessage())


_cap8 = _Cap8()
d.log.addHandler(_cap8)
orig = agentd._agent_voice_transcript


def _flaky8(ctx, dd):
    if dd.get('message_id') == 7:
        raise RuntimeError('сбой движка')
    return {'text': 'второе'}


agentd._agent_voice_transcript = _flaky8
try:
    d._core._voice_pending.extend([707, 708])
    d._core._voice_q.put(('111', _voice_update(7), 50, True, 707))
    d._core._voice_q.put(('111', _voice_update(8), 50, True, 708))
    t = threading.Thread(
        target=agentd.AgentDaemon._voice_transcript_loop,
        args=(d,), daemon=True)
    t.start()
    deadline = time.time() + 5.0
    while time.time() < deadline and not d._inbox.inbox:
        time.sleep(0.02)
    assert d._inbox.inbox, 'воркер не обработал второй предмет'
    rec = d._inbox.inbox[0]
    assert rec.get('message_id') == 8 and rec.get('transcript') == 'второе', rec
    d.stop_event.set()
    t.join(timeout=5)
    assert not t.is_alive()
    assert any('сбой обработки' in m and 'сообщение=7' in m
               for m in _recs8), _recs8
    assert d._core._voice_pending == [] and d._core._voice_inflight is None
finally:
    d.log.removeHandler(_cap8)
    agentd._agent_voice_transcript = orig

print('п129 OK: нераспознанное голосовое — квитанция демона в чат '
      '(любая ошибка или «речь не услышана»), без LLM, при любом '
      'состоянии харнеса; хвост (история/inbox/очередь) не тронут; '
      'группа не адресована боту — тишина; дедупликации нет')
print('п214 OK: воркер жив после сбоя предмета (warning в журнал, '
      'следующий обрабатывается); pending/in-flight очищаются после '
      'разбора')
print('ВСЕ ПРОВЕРКИ ПРОШЛИ')

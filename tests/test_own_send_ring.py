# -*- coding: utf-8 -*-
"""Юнит-тест п192: своя отправка через user-клиент демона попадает в
кольцо (ring-only пуш в send_message).

Живой тест владельца 2026-12-30: после перезапуска REPL лента (реплей
user-кольца) показывала только сообщения бота — свои, отправленные из
REPL, в ленте не появлялись. Корень: Telethon/сервер не эхоит свои
отправки той же сессии как NewMessage, а send_message (user_api)
результат никуда не пушил → своё не попадало в кольцо → после
перезапуска терялось (живое эхо «Вы:» печатал _chatting_send_text, но
в кольцо не писало). П188 покрыл «своё с другого устройства/тулзы»
(сервер их пушит), но не своё из этой же сессии.

Починка: send_message после успешной отправки — _push_ring('message',
d) (ring-only; events_tap ставит демон, локальный UserApi — tap None,
пуша нет). Реплей своих — «Вы:» (render_chat_message по out-флагу);
гонка эха в отправляющей сессии закрыта п188 (sent_msgs / маркер
летящей отправки) — дублей нет.

Проверяет: send_message пушит событие в кольцо (tap стоит) и молчит
(tap None — локальный фолбэк); приёмник — своё в кольце при ПУСТОМ
sent_msgs (новый сеанс/реплей) показывается как «Вы:», а при
зарегистрированном mid / летящем маркере (отправка этой сессии)
подавляется (эхо)."""
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1)
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tg_cli.user_api_messages as user_api_messages_mod
from tg_cli.commands_chatting import _ChattingFlow, _ChattingOut, \
    _chatting_handle_update
from tg_cli.user_api import UserApi

# 1. send_message — пуш в кольцо, когда events_tap стоит (контекст
#    демона): событие ring-only, формат {'date', 'message': d}
_SENTINEL = {'message_id': 100, 'out': True, 'date': 1234,
             'chat': {'id': 42}, 'text': 'привет'}
_orig_m2d = user_api_messages_mod.message_to_dict
user_api_messages_mod.message_to_dict = lambda msg, entity: dict(_SENTINEL)


class _SendStub:
    """Стаб self для Unbound-вызова UserApi.send_message; _push_ring —
    настоящий (UserApi._push_ring), чтобы проверить формат события."""

    def __init__(self, tap):
        self.events_tap = tap
        self._rt = SimpleNamespace(
            client=SimpleNamespace(send_message=lambda *a, **k: 'FAKE'))

    def _entity(self, chat_id):
        return ('entity', chat_id)

    def _throttle(self):
        pass

    def _tl_call(self, fn, retry_on_flood=False):
        return fn()

    def _push_ring(self, kind, payload):
        return UserApi._push_ring(self, kind, payload)


try:
    tapped = []
    res = UserApi.send_message(_SendStub(tap=tapped.append), 42, 'привет')
    assert res == _SENTINEL, res                       # результат отправки
    assert len(tapped) == 1, tapped                    # ровно один пуш
    assert tapped[0]['message'] == _SENTINEL, tapped   # событие — сообщение
    assert isinstance(tapped[0]['date'], int), tapped  # + date (ring-only)
    assert 'message_read' not in tapped[0], tapped

    # 2. Без events_tap (локальный UserApi — фолбэк без демона) — пуша
    #    нет, отправка работает (тихий пропуск в _push_ring)
    res2 = UserApi.send_message(_SendStub(tap=None), 42, 'привет')
    assert res2 == _SENTINEL, res2
finally:
    user_api_messages_mod.message_to_dict = _orig_m2d
print('1-2. п192 OK: send_message — пуш в кольцо при events_tap '
      '(формат {date, message}), тихий пропуск при tap None')


# 3-5. Приёмник: своё в кольце — реплей показывается, эхо
#      отправляющей сессии подавляется (гонка п188)
class _UiR:
    """UI-стаб: рендер с меткой «Вы:» по out-флагу (как ui)."""

    def render_chat_message(self, u):
        m = u.get('message') or {}
        label = 'Вы: ' if m.get('out') else 'Собес: '
        return f'{label}{m.get("text", "")}'


def _drain(flow):
    out = []
    while True:
        try:
            out.append(flow.pending.get_nowait())
        except Exception:    # queue.Empty
            return out


def _own_event(text='моё сообщение', mid=100):
    return {'update_id': 7, 'date': 0,
            'message': {'message_id': mid, 'out': True, 'date': 0,
                        'chat': {'id': 42}, 'text': text}}


# 3. РЕПЛЕЙ (сценарий владельца): новый сеанс — sent_msgs пуст, своё в
#    кольце → показано как «Вы:»
ses3 = SimpleNamespace(chat=42, my_id=99, ui=_UiR())
flow3 = _ChattingFlow(100, 1)
out3 = _ChattingOut()
_chatting_handle_update(ses3, flow3, out3, _own_event(), [])
lines3 = _drain(flow3)
assert any('Вы: моё сообщение' in ln for ln in lines3), lines3
assert len(flow3.buf) == 1, flow3.buf
assert flow3.buf[0]['out'] is True, flow3.buf
print('3. п192 OK: реплей — своё в кольце (sent_msgs пуст) показано '
      'как «Вы:»')

# 4. ЭХО отправляющей сессии: mid уже в sent_msgs → подавлено (не
#    показано повторно — живое эхо напечатал send-путь)
ses4 = SimpleNamespace(chat=42, my_id=99, ui=_UiR())
flow4 = _ChattingFlow(100, 1)
out4 = _ChattingOut()
with out4.sent_lock:
    out4.sent_msgs[100] = time.time()
_chatting_handle_update(ses4, flow4, out4, _own_event(), [])
assert not _drain(flow4), 'эхо по sent_msgs должно подавляться'
assert len(flow4.buf) == 0, flow4.buf
print('4. п192 OK: эхо — mid в sent_msgs → подавлено (дублей нет)')

# 5. ГОНКА: отправка этой сессии в полёте (маркер летящей отправки,
#    mid ещё не зарегистрирован) → кольцо-событие подавлено маркером
ses5 = SimpleNamespace(chat=42, my_id=99, ui=_UiR())
flow5 = _ChattingFlow(100, 1)
out5 = _ChattingOut()
with out5.sent_lock:
    out5.sending.append(('42', 'моё сообщение', time.monotonic()))
_chatting_handle_update(ses5, flow5, out5, _own_event(), [])
assert not _drain(flow5), 'эхо по маркеру летящей отправки — подавлено'
assert len(flow5.buf) == 0, flow5.buf
print('5. п192 OK: гонка — маркер летящей отправки подавляет эхо '
      '(mid ещё не в sent_msgs)')

print('п192 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
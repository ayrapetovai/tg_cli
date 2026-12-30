# -*- coding: utf-8 -*-
"""Юнит-тест п188: своё сообщение в ленте chatting.

Баг владельца 2026-12-30: при входе в chatting печатались только
сообщения собеседника — свои (в т.ч. с телефона) приёмник
отбрасывал безусловно (out-флаг / my_id). Решение: единый вариант —
своё сообщение с другого устройства/тулзы — в ленту и буфер; эхо
отправки этой сессии по-прежнему скрывается, гонка (эхо раньше
ответа send_message) закрыта маркером летящей отправки."""

import os
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_chatting_args
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.commands_chatting import (_ChattingFlow, _ChattingOut,
                                      _chatting_own_echo,
                                      _chatting_receiver,
                                      _chatting_send_text)

_printed = []


class _Ui:
    """Стаб ui: render_chat_message — строка с mid (как в ленте),
    print/paint — сбор строк."""

    def render_chat_message(self, update):
        m = update.get('message') or {}
        who = 'Вы' if m.get('out') else 'Соб'
        return f"[т] {who} #{m.get('message_id')}: {m.get('text') or ''}"

    def print(self, s):
        _printed.append(s)

    def paint(self, s, color=None, msg_color=False):
        return s


def _msg(mid, text, out, chat=42, frm_id=7):
    return {'update_id': mid, 'date': 1,
            'message': {'message_id': mid, 'date': 1,
                        'chat': {'id': chat}, 'text': text, 'out': out,
                        'from': {'id': frm_id, 'first_name': 'С'}}}


def _drain(flow):
    lines = []
    while True:
        try:
            lines.append(flow.pending.get_nowait())
        except queue.Empty:
            return lines


# 1. Receiver: своё с телефона (out=True) — в ленту и буфер (out
#    помечено), входящее — как прежде, эхо этой сессии (mid в
#    sent_msgs) — пропуск; счётчик «получено» — только входящие
flow1 = _ChattingFlow(100, 1)
api1 = SimpleNamespace()
calls1 = {'n': 0}


def _get1(offset=None, timeout=0, limit=100, socket_timeout=None):
    calls1['n'] += 1
    if calls1['n'] == 1:
        return [_msg(50, 'с телефона', True),
                _msg(51, 'входящее', False),
                _msg(52, 'моё эхо', True)]
    flow1.stop.set()
    return []


api1.get_updates = _get1
ctx1 = SimpleNamespace(demo=False, backend='user', api=api1,
                       config=SimpleNamespace(runtime=SimpleNamespace()))
ses1 = SimpleNamespace(api=api1, ui=_Ui(), chat=42, my_id=99, ctx=ctx1)
out1 = _ChattingOut()
out1.sent_msgs = {52: time.time()}   # mid отправки этой сессии
_chatting_receiver(ses1, flow1, out1)
assert flow1.stop.is_set()
assert flow1.received[0] == 1        # только входящее (#51)
buf1 = list(flow1.buf)
mids1 = [e['mid'] for e in buf1]
assert mids1 == [50, 51], mids1      # эхо #52 — пропуск
assert buf1[0]['out'] is True        # своё с телефона — помечено
assert buf1[1]['out'] is False
lines1 = _drain(flow1)
assert any('#50' in ln for ln in lines1) and any('#51' in ln for ln in lines1)
assert not any('#52' in ln for ln in lines1)
print('1. п188 OK: своё с телефона — в ленту и буфер (out=True); '
      'эхо sent_msgs — пропуск; received — только входящие')

# 2. Гонка закрыта: летящая отправка (маркер chat+text) — эхо
#    пропускается; другой чат / другой текст — не эхо
out2 = _ChattingOut()
out2.sending = [('42', 'летит', time.monotonic())]
ses2 = SimpleNamespace(chat=42)
assert _chatting_own_echo(out2, ses2, _msg(60, 'летит', True)['message'])
assert not _chatting_own_echo(out2, ses2,
                              _msg(61, 'другой текст', True)['message'])
assert not _chatting_own_echo(out2, SimpleNamespace(chat=43),
                              _msg(62, 'летит', True)['message'])
# mid уже зарегистрирован — эхо после возврата send_message
out2.sent_msgs = {63: 100.0}
assert _chatting_own_echo(out2, ses2, _msg(63, 'вернулось', True)['message'])
assert not _chatting_own_echo(out2, ses2, _msg(64, 'чужое', False)['message'])
print('2. п188 OK: гонка — летящая отправка (чат+текст) скрывает эхо; '
      'sent_msgs закрывает эхо после возврата send_message')

# 3. Единый вариант (решение 1): своё по my_id без out-флага (bot-режим,
#    сообщения тулз) — в ленту и буфер, received не растёт
flow3 = _ChattingFlow(100, 1)
api3 = SimpleNamespace()
calls3 = {'n': 0}


def _get3(offset=None, timeout=0, limit=100, socket_timeout=None):
    calls3['n'] += 1
    if calls3['n'] == 1:
        return [_msg(70, 'ответ бота', False, frm_id=99)]
    flow3.stop.set()
    return []


api3.get_updates = _get3
ctx3 = SimpleNamespace(demo=False, backend='user', api=api3,
                       config=SimpleNamespace(runtime=SimpleNamespace()))
ses3 = SimpleNamespace(api=api3, ui=_Ui(), chat=42, my_id=99, ctx=ctx3)
out3 = _ChattingOut()
_chatting_receiver(ses3, flow3, out3)
assert flow3.received[0] == 0
assert [e['mid'] for e in flow3.buf] == [70]
assert list(flow3.buf)[0]['out'] is True
print('3. п188 OK: своё по my_id без out-флага (единый вариант) — '
      'в ленту и буфер с out=True; received не растёт')

# 4. Send-путь: маркер летит до ответа send_message (внутри вызова
#    эхо распознаётся), после — маркер снят, mid в sent_msgs
flow4 = _ChattingFlow(100, 1)
flow4.editor = object()   # без редактора: не стирать строку, не дренажить
seen4 = {}


class _Api4:
    def send_message(self, chat, text):
        # гонка: эхо прилетело ДО возврата send_message
        seen4['echo'] = _chatting_own_echo(
            out4, ses4, _msg(80, text, True)['message'])
        return {'message_id': 80, 'date': 1000}


ses4 = SimpleNamespace(api=_Api4(), ui=_Ui(), chat=42, my_id=99,
                       ctx=ctx1)
out4 = _ChattingOut()
_chatting_send_text(ses4, flow4, out4, ' набранная', 'текст')
assert seen4['echo'] is True          # маркер активен во время отправки
assert out4.sending == []             # маркер снят
assert 80 in out4.sent_msgs           # mid зарегистрирован
assert out4.sent == 1
assert [e['mid'] for e in flow4.buf] == [80]
assert list(flow4.buf)[0]['out'] is True
print('4. п188 OK: send-путь — маркер летящей отправки активен во время '
      'send_message, снят под той же блокировкой, что и запись mid')

# 5. Ошибка отправки: маркер снят, исключение всплывает
out5 = _ChattingOut()


class _Api5:
    def send_message(self, chat, text):
        raise RuntimeError('дедлайн')


ses5 = SimpleNamespace(api=_Api5(), ui=_Ui(), chat=42, my_id=99,
                       ctx=ctx1)
flow5 = _ChattingFlow(100, 1)
flow5.editor = object()
try:
    _chatting_send_text(ses5, flow5, out5, 'строка', 'текст')
    raise AssertionError('ожидался RuntimeError')
except RuntimeError:
    pass
assert out5.sending == []
assert out5.sent == 0
print('5. п188 OK: ошибка отправки — маркер снят, исключение всплывает')

print('п188 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

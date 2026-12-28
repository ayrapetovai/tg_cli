# -*- coding: utf-8 -*-
"""Юнит-тесты тула postponed_send (п167; решение владельца
2026-12-28): штатная отложенная отправка Telegram — ТОЛЬКО аккаунт
(UserApi.schedule_message — messages.sendMessage schedule_date);
Bot API метода планирования не имеет. Покрытие: успешный вызов
(in/at + квитанция + журнал sent origin 'postponed'), время (ровно
одно из in/at, мусор, прошлое, слишком близко/далеко — guards),
кнопки — ошибка, без chat/text — CommandError, аккаунт не
подключён — понятная ошибка, ошибка аккаунта наверх, подтверждение
(превью + строка аккаунта; битое время — ошибка до карточки),
_default_chat, белый список и схема, UserApi.schedule_message со
стабами Telethon, демо-режим (MockUserApi).

Запуск: python test_postponed_send.py (cwd не важен).
"""
import datetime
import logging
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli import user_api_schedule
from tg_cli.agentd_util import POSTPONED_MIN_LEAD_SEC, SENT_ORIGINS
from tg_cli.user_api import MockUserApi, UserApi, UserApiError

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# ---- фейки --------------------------------------------------------------------

_CHAT_ID = -1001234567890


class FakeBot:
    """Bot API с записью вызовов: postponed_send его трогать не должен."""

    def __init__(self):
        self.calls = []

    def get_chat(self, chat):
        self.calls.append(('get_chat', chat))
        return {'id': chat, 'type': 'supergroup', 'title': 'Тест'}


class FakeUser:
    """UserApi.schedule_message с записью вызовов."""

    def __init__(self):
        self.calls = []
        self.exc = None

    def schedule_message(self, chat, text, send_at, reply_to=None,
                         parse_mode=None):
        self.calls.append({'chat': chat, 'text': text,
                           'send_at': send_at, 'reply_to': reply_to,
                           'parse_mode': parse_mode})
        if self.exc:
            raise self.exc
        return {'message_id': 777, 'date': int(send_at),
                'chat': {'id': chat}, 'text': text}


def make_daemon(bot=None, user=None, user_state='connected'):
    """Минимальный демон для op_postponed_send (паттерн
    test_chat_info: AgentDaemon.__new__ + _init_state)."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.api = bot if bot is not None else FakeBot()
    d._user.user_api = user
    d._user._user_state = user_state
    d.lock = threading.RLock()
    d.log = logging.getLogger('test_postponed_send')
    d.cfg = SimpleNamespace(send_md=True)   # _md_kwargs (markdown → HTML)
    d._log_calls = []
    d._log_sent = lambda chat, msg, text, origin, extra=None: \
        d._log_calls.append((chat, msg, text, origin, extra))
    return d


def _at_one_hour_ahead():
    """HH:MM через час от текущего часа — всегда в будущем
    (parse_at: HH:MM сегодня, если не прошло, иначе завтра)."""
    h = time.localtime().tm_hour
    return f'{(h + 1) % 24:02d}:30'


# 1. Успешный вызов: in — квитанция, обёртка, журнал sent -----------------------

d = make_daemon(user=FakeUser())
now = time.time()
r = d.op_postponed_send({'chat': _CHAT_ID, 'text': 'привет',
                         'in': '10m'})
check('postponed_send: квитанция — chat_id/message_id/text/account',
      r['chat_id'] == _CHAT_ID and r['message_id'] == 777
      and r['text'] == 'привет' and r['account'] == 'user')
check('postponed_send: send_at ≈ now + 600 (in=10m)',
      now + 595 <= r['send_at'] <= now + 605)
check('postponed_send: when_str — человекочитаемое время',
      isinstance(r['when_str'], str) and r['when_str'])
call = d._user.user_api.calls[0]
check('postponed_send: обёртка — чат/текст/reply_to/parse_mode=HTML',
      call['chat'] == _CHAT_ID and call['text'] == 'привет'
      and call['reply_to'] is None and call['parse_mode'] == 'HTML')
check('postponed_send: Bot API не дёргался (аккаунт-only)',
      d.api.calls == [])
check('postponed_send: журнал sent — origin postponed, account user',
      len(d._log_calls) == 1
      and d._log_calls[0][3] == 'postponed'
      and d._log_calls[0][4].account == 'user')
check('postponed_send: origin postponed в SENT_ORIGINS',
      'postponed' in SENT_ORIGINS)

# 2. Успешный вызов: at — конкретное время --------------------------------------

d = make_daemon(user=FakeUser())
r = d.op_postponed_send({'chat': _CHAT_ID, 'text': 'к завтра',
                         'at': _at_one_hour_ahead()})
check('postponed_send: at — send_at в будущем, when_str есть',
      r['send_at'] > time.time() and r['when_str'])

# 3. reply_to — сквозьем ----------------------------------------------------------

d = make_daemon(user=FakeUser())
d.op_postponed_send({'chat': _CHAT_ID, 'text': 'цитата', 'in': '5m',
                     'reply_to': 42})
check('postponed_send: reply_to — в обёртке и в журнале sent',
      d._user.user_api.calls[0]['reply_to'] == 42
      and d._log_calls[0][4].reply_to == 42)

# 4. Время: ровно одно из in/at ---------------------------------------------------

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x',
                         'in': '5m', 'at': '10:00'})
    check('postponed_send: in+at вместе — CommandError', False)
except agentd.CommandError as e:
    check('postponed_send: in+at вместе — CommandError',
          'ровно одно из in/at' in str(e))

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x'})
    check('postponed_send: ни in ни at — CommandError', False)
except agentd.CommandError as e:
    check('postponed_send: ни in ни at — CommandError',
          'ровно одно из in/at' in str(e))

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x', 'in': 'xx'})
    check('postponed_send: мусор в in — CommandError (формат)', False)
except agentd.CommandError as e:
    check('postponed_send: мусор в in — CommandError (формат)',
          'формат времени' in str(e))

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x',
                         'at': '01.01.2020 10:00'})
    check('postponed_send: прошедшая дата — CommandError', False)
except agentd.CommandError as e:
    check('postponed_send: прошедшая дата — CommandError',
          'в прошлом' in str(e))

# 5. Guards: слишком близко / слишком далеко ---------------------------------------

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x', 'in': '10s'})
    check('postponed_send: слишком близко — CommandError (минимум)',
          False)
except agentd.CommandError as e:
    check('postponed_send: слишком близко — CommandError (минимум)',
          'слишком близко' in str(e)
          and str(POSTPONED_MIN_LEAD_SEC) in str(e))

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x', 'in': '400d'})
    check('postponed_send: слишком далеко — CommandError (потолок)',
          False)
except agentd.CommandError as e:
    check('postponed_send: слишком далеко — CommandError (потолок)',
          'далеко' in str(e))

# 6. Кнопки — не поддерживаются; без chat/text — CommandError ----------------------

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x', 'in': '5m',
                         'buttons': ['1']})
    check('postponed_send: кнопки — CommandError (аккаунт не получает '
          'нажатия)', False)
except agentd.CommandError as e:
    check('postponed_send: кнопки — CommandError (аккаунт не получает '
          'нажатия)',
          'кнопки не поддерживаются' in str(e))

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'text': 'x', 'in': '5m'})
    check('postponed_send: без chat — CommandError', False)
except agentd.CommandError as e:
    check('postponed_send: без chat — CommandError',
          'нужен chat' in str(e))

d = make_daemon(user=FakeUser())
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': '  ', 'in': '5m'})
    check('postponed_send: пустой text — CommandError', False)
except agentd.CommandError as e:
    check('postponed_send: пустой text — CommandError',
          'нужен text' in str(e))

# 7. Аккаунт не подключён — честная ошибка; ошибка аккаунта — наверх ---------------

d = make_daemon(user=None)
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x', 'in': '5m'})
    check('postponed_send: аккаунт не подключён — CommandError', False)
except agentd.CommandError as e:
    msg = str(e)
    check('postponed_send: аккаунт не подключён — понятная ошибка '
          '(тул, Bot API без планирования, user-клиент)',
          'postponed_send' in msg and 'Bot API' in msg
          and 'user-клиент не подключён' in msg)

d = make_daemon(user=FakeUser())
d._user.user_api.exc = UserApiError('Чат не найден или недоступен')
try:
    d.op_postponed_send({'chat': _CHAT_ID, 'text': 'x', 'in': '5m'})
    check('postponed_send: чат не найден — ошибка аккаунта наверх',
          False)
except UserApiError:
    check('postponed_send: чат не найден — ошибка аккаунта наверх',
          True)

# 8. Подтверждение: превью + строка аккаунта; битое время — ошибка до карточки ------

d = make_daemon(user=FakeUser())
chat, section, preview = d._confirm_preview(
    'postponed_send', {'chat': _CHAT_ID, 'text': 'к завтра',
                       'at': _at_one_hour_ahead()})
check('postponed_send: превью — чат, раздел, текст + «Когда:»',
      chat == _CHAT_ID and section == 'Отложенная отправка'
      and 'к завтра' in preview and 'Когда:' in preview)
acct = d._confirm_account_line('postponed_send', {})
check('postponed_send: строка аккаунта — «от аккаунта (штатная '
      'отложенная отправка Telegram...)»',
      acct and 'от аккаунта' in acct
      and 'штатная отложенная отправка' in acct)
check('postponed_send: превью содержит строку аккаунта',
      'Отправка: от аккаунта' in preview)

d = make_daemon(user=FakeUser())
try:
    d._confirm_preview('postponed_send',
                       {'chat': _CHAT_ID, 'text': 'x',
                        'at': '01.01.2020 10:00'})
    check('postponed_send: битое время в превью — ошибка ДО карточки',
          False)
except agentd.CommandError:
    check('postponed_send: битое время в превью — ошибка ДО карточки',
          True)

# 9. _default_chat: chat по умолчанию — текущий чат хода ----------------------------

d = make_daemon(user=FakeUser())
d._turn_ctx._harness_chat = 555
req = d._default_chat('postponed_send', {'text': 'x', 'in': '5m'})
check('postponed_send: _default_chat — chat подставлен из контекста',
      req.get('chat') == 555)
d._turn_ctx._harness_chat = None
try:
    d._default_chat('postponed_send', {'text': 'x', 'in': '5m'})
    check('postponed_send: _default_chat — нет чата и контекста — '
          'CommandError', False)
except agentd.CommandError:
    check('postponed_send: _default_chat — нет чата и контекста — '
          'CommandError', True)

# 10. Тул в белом списке и схема ------------------------------------------------------

check('postponed_send: в HARNESS_TOOL_NAMES',
      'postponed_send' in agentd.HARNESS_TOOL_NAMES)
_schema = next((t for t in agentd.HARNESS_TOOL_SCHEMAS
                if t['function']['name'] == 'postponed_send'), None)
check('postponed_send: схема — параметры chat/text/reply_to/in/at, '
      'required text',
      _schema is not None
      and {'chat', 'text', 'reply_to', 'in', 'at'} == set(
          _schema['function']['parameters']['properties'])
      and _schema['function']['parameters']['required'] == ['text'])

# 11. UserApi.schedule_message: стабы Telethon (паттерн test_chat_info) --------------

rec = {}


class _FakeClient:
    def send_message(self, entity, text, **kw):
        rec['entity'] = entity
        rec['text'] = text
        rec.update(kw)
        return SimpleNamespace(id=42)


obj = object.__new__(UserApi)
obj._throttle = lambda: None
obj._tl_call = lambda fn, **kw: fn()
obj._rt = SimpleNamespace(client=_FakeClient())
obj._entity = lambda cid: ('entity', cid)
_orig_m2d = user_api_schedule.message_to_dict
user_api_schedule.message_to_dict = lambda m, e: {'message_id': m.id}
try:
    out = obj.schedule_message(7, 'текст', 1234567890.0, reply_to=5,
                               parse_mode='HTML')
    check('UserApi.schedule_message: entity/text/reply_to/schedule '
          '(tz-aware UTC — п167 live-фикс)/parse_mode HTML→html',
          rec['entity'] == ('entity', 7) and rec['text'] == 'текст'
          and rec['reply_to'] == 5
          and isinstance(rec['schedule'], datetime.datetime)
          and rec['schedule'].tzinfo is not None
          and rec['schedule'] == datetime.datetime.fromtimestamp(
              1234567890.0, tz=datetime.timezone.utc)
          and rec['parse_mode'] == 'html'
          and out == {'message_id': 42})
    obj.schedule_message(7, 't', 1234567890.0)
    check('UserApi.schedule_message: reply_to=None, parse_mode=None — '
          'проходят как есть',
          rec['reply_to'] is None and rec['parse_mode'] is None)
finally:
    user_api_schedule.message_to_dict = _orig_m2d

# 12. Демо-режим: MockUserApi.schedule_message ----------------------------------------

d = make_daemon(user=MockUserApi())
r = d.op_postponed_send({'chat': 1, 'text': 'демо', 'in': '5m'})
check('postponed_send: демо-режим — квитанция с message_id',
      isinstance(r['message_id'], int) and r['account'] == 'user')

print()
if FAILED:
    print(f'FAILED: {len(FAILED)}/{TOTAL}')
    for name in FAILED:
        print('  -', name)
    sys.exit(1)
print(f'OK: {TOTAL} проверок пройдено')
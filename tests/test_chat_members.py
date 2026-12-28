# -*- coding: utf-8 -*-
"""Юнит-тесты тула chat_members (п166, вариант C; решение владельца
2026-12-28): список участников чата — ТОЛЬКО аккаунт владельца
(UserApi.list_chat_members — MTProto get_participants); Bot API
участников не перечисляет, бот-фолбэка нет. Покрытие: успешный
вызов (выдача + limit по умолчанию), limit (потолок/нижняя граница/
нецелое), без chat — CommandError, аккаунт не подключён — понятная
ошибка, ошибка аккаунта наверх, белый список и схема тула,
демо-режим (MockUserApi).

Запуск: python test_chat_members.py (cwd не важен).
"""
import logging
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.user_api import MockUserApi, UserApiError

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
_MEMBERS = [
    {'id': 1, 'first_name': 'Иван', 'last_name': 'Иванов',
     'username': 'ivan', 'is_bot': False},
    {'id': 2, 'first_name': 'Пётр', 'last_name': '',
     'username': '', 'is_bot': False},
    {'id': 555000222, 'first_name': 'Демо', 'last_name': 'Бот',
     'username': 'demo_bot', 'is_bot': True},
]


class FakeBot:
    """Bot API с записью вызовов: chat_members его трогать не должен."""

    def __init__(self):
        self.calls = []

    def get_chat(self, chat):
        self.calls.append(('get_chat', chat))
        return {'id': chat, 'type': 'supergroup', 'title': 'Тест'}


class FakeUser:
    """UserApi.list_chat_members с записью вызовов."""

    def __init__(self):
        self.calls = []
        self.members = [dict(m) for m in _MEMBERS]
        self.exc = None

    def list_chat_members(self, chat, limit=20):
        self.calls.append((chat, limit))
        if self.exc:
            raise self.exc
        return self.members[:limit]


def make_daemon(bot=None, user=None, user_state='connected'):
    """Минимальный демон для op_chat_members (паттерн
    test_chat_info: AgentDaemon.__new__ + _init_state)."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.api = bot if bot is not None else FakeBot()
    d._user.user_api = user
    d._user._user_state = user_state
    d.lock = threading.RLock()
    d.log = logging.getLogger('test_chat_members')
    return d


# 1. Успешный вызов: аккаунт, limit по умолчанию, бот не тронут ----------

d = make_daemon(user=FakeUser())
r = d.op_chat_members({'chat': _CHAT_ID})
check('chat_members: успешный вызов — chat_id/count/limit/members',
      r['chat_id'] == _CHAT_ID and r['count'] == 3
      and r['limit'] == 20 and r['members'] == _MEMBERS)
check('chat_members: обёртка вызвана с limit по умолчанию (20)',
      d._user.user_api.calls == [(_CHAT_ID, 20)])
check('chat_members: Bot API не дёргался (аккаунт-only)',
      d.api.calls == [])

# 2. limit: потолок, нижняя граница, нецелое -------------------------------

d = make_daemon(user=FakeUser())
r = d.op_chat_members({'chat': _CHAT_ID, 'limit': 2})
check('chat_members: limit=2 — усёк до 2',
      r['limit'] == 2 and r['count'] == 2
      and d._user.user_api.calls == [(_CHAT_ID, 2)])

d = make_daemon(user=FakeUser())
r = d.op_chat_members({'chat': _CHAT_ID, 'limit': 500})
check('chat_members: limit=500 — потолок 200',
      r['limit'] == 200
      and d._user.user_api.calls == [(_CHAT_ID, 200)])

d = make_daemon(user=FakeUser())
r = d.op_chat_members({'chat': _CHAT_ID, 'limit': 0})
check('chat_members: limit=0 — нижняя граница 1',
      r['limit'] == 1 and d._user.user_api.calls == [(_CHAT_ID, 1)])

d = make_daemon(user=FakeUser())
try:
    d.op_chat_members({'chat': _CHAT_ID, 'limit': 'abc'})
    check('chat_members: limit нецелое — CommandError', False)
except agentd.CommandError as e:
    check('chat_members: limit нецелое — CommandError',
          'limit должен быть целым числом' in str(e))

# 3. Без chat — CommandError ------------------------------------------------

d = make_daemon(user=FakeUser())
try:
    d.op_chat_members({})
    check('chat_members: без chat — CommandError', False)
except agentd.CommandError as e:
    check('chat_members: без chat — CommandError',
          'chat_members: нужен chat' in str(e))

# 4. Аккаунт не подключён — понятная ошибка (bot-фолбэка нет) --------------

d = make_daemon(user=None)
try:
    d.op_chat_members({'chat': _CHAT_ID})
    check('chat_members: аккаунт не подключён — CommandError', False)
except agentd.CommandError as e:
    msg = str(e)
    check('chat_members: аккаунт не подключён — понятная ошибка '
          '(тул, Bot API не перечисляет, user-клиент)',
          'chat_members' in msg and 'Bot API' in msg
          and 'user-клиент не подключён' in msg)

d = make_daemon(user=FakeUser(), user_state='error')
try:
    d.op_chat_members({'chat': _CHAT_ID})
    check('chat_members: клиент в error — та же CommandError', False)
except agentd.CommandError:
    check('chat_members: клиент в error — та же CommandError', True)

# 5. Ошибка аккаунта (чат не найден) — наверх -------------------------------

d = make_daemon(user=FakeUser())
d._user.user_api.exc = UserApiError('Чат не найден или недоступен')
try:
    d.op_chat_members({'chat': _CHAT_ID})
    check('chat_members: чат не найден — ошибка аккаунта наверх', False)
except UserApiError:
    check('chat_members: чат не найден — ошибка аккаунта наверх', True)

# 6. Тул в белом списке и схема ------------------------------------------------

check('chat_members: в HARNESS_TOOL_NAMES',
      'chat_members' in agentd.HARNESS_TOOL_NAMES)
_schema = next((t for t in agentd.HARNESS_TOOL_SCHEMAS
                if t['function']['name'] == 'chat_members'), None)
check('chat_members: схема есть, параметры chat/limit',
      _schema is not None
      and {'chat', 'limit'} == set(
          _schema['function']['parameters']['properties']))

# 7. Демо-режим: MockUserApi.list_chat_members -------------------------------

d = make_daemon(user=MockUserApi())
r = d.op_chat_members({'chat': '-1009876543210'})
check('chat_members: демо-режим — 3 участника из демо-данных',
      r['count'] == 3 and len(r['members']) == 3
      and r['members'][0]['username'] == 'demo_friend')

print()
if FAILED:
    print(f'FAILED: {len(FAILED)}/{TOTAL}')
    for name in FAILED:
        print('  -', name)
    sys.exit(1)
print(f'OK: {TOTAL} проверок пройдено')
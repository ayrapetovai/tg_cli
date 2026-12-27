# -*- coding: utf-8 -*-
"""Юнит-тесты тулзы contacts — адресная книга аккаунта владельца
(срез «контакты», одобрение владельца 2026-12-20): UserApi.get_contacts
(MTProto contacts.GetContacts), гибрид в демоне (кеш TTL + fresh) и
поиск по релевантности (_rank_contacts).

Покрытие: схема тула; скоринг _rank_contacts (точное совпадение,
префикс, подстрока, телефон, id, бонусы, limit, нулевая релевантность);
op_contacts (админ-гейт, честная ошибка без аккаунта, кеш/fresh/TTL,
query/limit); UserApi.get_contacts на фейк-клиенте Telethon;
MockUserApi.get_contacts.

Запуск: python test_contacts.py (cwd не важен).
"""
import asyncio
import logging
import sys
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.user_api import MockUserApi, UserApi

# telethon (п77): get_contacts (секция 6) требует Telethon — без него
# файл пропускается, регрессия не краснеет целиком (полный прогон:
# pip install -r requirements-dev.txt)
try:
    import telethon  # noqa: F401
except ImportError:
    print('SKIP: telethon не установлен — тесты пропущены '
          '(pip install -r requirements-dev.txt)')
    sys.exit(0)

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

CONTACTS = [
    {'id': 101, 'first_name': 'Олег', 'last_name': 'Горностаев',
     'username': 'oleg_g', 'phone': '+79001234567'},
    {'id': 202, 'first_name': 'Олег', 'last_name': 'Иванов',
     'username': '', 'phone': '+79007654321'},
    {'id': 303, 'first_name': 'Мария', 'last_name': '',
     'username': 'masha', 'phone': ''},
]


class FakeUser:
    """UserApi-фейк: считает вызовы get_contacts; exc_queue — ошибки
    по очереди (пусто — успех)."""

    def __init__(self):
        self.calls = []
        self.exc_queue = []

    def get_contacts(self, limit=0):
        self.calls.append(('get_contacts', limit))
        if self.exc_queue:
            raise self.exc_queue.pop(0)
        return [dict(c) for c in CONTACTS]


_LOG = logging.getLogger('tgcli.test_contacts')
_LOG.setLevel(logging.INFO)
_LOG.propagate = False          # не шуметь в вывод тестов


def make_daemon(user=None, user_state='disabled', admin=True):
    """Голый демон (AgentDaemon.__new__ — паттерн test_dual_routing):
    только атрибуты, которые трогает op_contacts."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.api = None
    d._user.user_api = user
    d._user._user_state = user_state
    d._user._user_me = None
    d.lock = threading.RLock()
    d._inbox.inbox = []
    d._inbox.cursor = 0
    d._store.sent_log = deque(maxlen=agentd.SENT_LOG_CAP)
    d._store._chathistory = None
    d.cfg = SimpleNamespace(send_md=True)
    d._core._bot_me = {'id': 555000, 'first_name': 'ТестБот'}
    d.log = _LOG
    d._turn_ctx._harness_is_admin = admin
    return d


# 1. Схема тула -------------------------------------------------------------------

check('схема: contacts в HARNESS_TOOL_NAMES',
      'contacts' in agentd.HARNESS_TOOL_NAMES)
_schemas = {t['function']['name']: t['function']['parameters']['properties']
            for t in agentd.HARNESS_TOOL_SCHEMAS}
check('схема: contacts — query/fresh/limit',
      set(_schemas.get('contacts', {})) == {'query', 'fresh', 'limit'}
      and _schemas['contacts']['fresh']['type'] == 'boolean'
      and _schemas['contacts']['query']['type'] == 'string')


# 2. _rank_contacts: скоринг по релевантности ---------------------------------------

check('rank: пустой запрос — пусто',
      agentd._rank_contacts(CONTACTS, '', 10) == []
      and agentd._rank_contacts(CONTACTS, '   ', 10) == [])
r = agentd._rank_contacts(CONTACTS, 'олег горностаев', 10)
check('rank: точное полное имя — первое, с бонусом',
      len(r) == 2 and r[0]['id'] == 101 and r[0]['score'] > 200)
check('rank: точное полное имя — один имя ниже',
      r[1]['id'] == 202 and r[1]['score'] < r[0]['score'])
r = agentd._rank_contacts(CONTACTS, 'олег', 10)
check('rank: одно имя — оба Олега', {x['id'] for x in r} == {101, 202})
r = agentd._rank_contacts(CONTACTS, 'mash', 10)
check('rank: префикс username — Мария (masha)',
      len(r) == 1 and r[0]['id'] == 303)
r = agentd._rank_contacts(CONTACTS, '7900123', 10)
check('rank: телефон — подстрока цифр находит',
      len(r) == 1 and r[0]['id'] == 101)
r = agentd._rank_contacts(CONTACTS, '+79001234567', 10)
check('rank: точный телефон — бонус 120',
      len(r) == 1 and r[0]['id'] == 101 and r[0]['score'] == 120)
r = agentd._rank_contacts(CONTACTS, '101', 10)
check('rank: id — совпадение', len(r) == 1 and r[0]['id'] == 101)
r = agentd._rank_contacts(CONTACTS, 'олег', 1)
check('rank: limit — потолок выдачи', len(r) == 1)
check('rank: нулевая релевантность — пусто',
      agentd._rank_contacts(CONTACTS, 'такого-никто', 10) == [])
check('rank: исходный список не мутируется',
      all('score' not in c for c in CONTACTS))


# 3. op_contacts: админ-гейт и честная ошибка ---------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected', admin=False)
try:
    d.op_contacts({})
    check('contacts: неадмин — CommandError', False)
except agentd.CommandError as e:
    check('contacts: неадмин — CommandError', 'администратору' in str(e))

d = make_daemon(user=None, user_state='disabled')
try:
    d.op_contacts({})
    check('contacts: аккаунт не подключён — честная ошибка', False)
except agentd.CommandError as e:
    check('contacts: аккаунт не подключён — честная ошибка',
          'не подключён' in str(e))


# 4. op_contacts: кеш TTL + fresh ----------------------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected')
r = d.op_contacts({})
check('contacts: первый вызов — живой, cached=False',
      r['cached'] is False and r['total'] == 3
      and len(d._user.user_api.calls) == 1)
r = d.op_contacts({})
check('contacts: повтор — из кеша, вызова в сеть нет',
      r['cached'] is True and len(d._user.user_api.calls) == 1)
r = d.op_contacts({'fresh': True})
check('contacts: fresh=True — живой вызов, кеш обновлён',
      r['cached'] is False and len(d._user.user_api.calls) == 2)
d._contacts_cache['at'] -= agentd.CONTACTS_CACHE_TTL + 1
r = d.op_contacts({})
check('contacts: TTL истёк — живой вызов',
      r['cached'] is False and len(d._user.user_api.calls) == 3)
d._user.user_api.exc_queue = [agentd.UserApiError('нет сети')]
try:
    d.op_contacts({'fresh': True})
    check('contacts: сбой живого вызова — ошибка наверх (без кеша)',
          False)
except agentd.UserApiError:
    check('contacts: сбой живого вызова — ошибка наверх (без кеша)',
          True)


# 5. op_contacts: query/limit ----------------------------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected')
r = d.op_contacts({'query': 'олег горностаев'})
check('contacts: query — релевантный топ со score',
      r['matched'] == 2 and r['items'][0]['id'] == 101
      and r['items'][0]['score'] > 0 and r.get('query')
      and len(d._user.user_api.calls) == 1)
r = d.op_contacts({'limit': 1})
check('contacts: limit — потолок выдачи', len(r['items']) == 1
      and r['limit'] == 1)
r = d.op_contacts({'limit': 100000})
check('contacts: limit > CAP — срезан до CONTACTS_LIMIT_CAP',
      r['limit'] == agentd.CONTACTS_LIMIT_CAP)
try:
    d.op_contacts({'limit': 'много'})
    check('contacts: limit не число — CommandError', False)
except agentd.CommandError as e:
    check('contacts: limit не число — CommandError', 'limit' in str(e))
r = d.op_contacts({'query': 'такого-никто'})
check('contacts: query без совпадений — matched=0',
      r['matched'] == 0 and r['items'] == [])


# 6. UserApi.get_contacts на фейк-клиенте Telethon --------------------------------------

class FakeTLClient:
    """Telethon-клиент-фейк: вызов клиента — корутина, возвращает
    объект с .users; запросы копятся."""

    def __init__(self, users):
        self.users = users
        self.calls = []

    async def __call__(self, request):
        self.calls.append(request)
        return SimpleNamespace(users=self.users)


class FakeRunner:
    """_LoopThread-фейк: корутина исполняется в текущем потоке."""

    def submit(self, coro, timeout=None):
        return asyncio.run(coro)


u = UserApi.__new__(UserApi)
u._cfg = SimpleNamespace(timeout=5.0, notify=None)
u.throttle_min = 0.0
u.throttle_max = 0.0
u.flood_wait_cap = 0.0
u._rt = SimpleNamespace(runner=FakeRunner())
tl_users = [
    SimpleNamespace(id=101, first_name='Олег', last_name='Горностаев',
                    username='oleg_g', phone='+79001234567'),
    SimpleNamespace(id=202, first_name='Аноним', last_name=None,
                    username=None, phone=None),
]
u._rt.client = FakeTLClient(tl_users)
res = u.get_contacts()
check('UserApi.get_contacts: поля (id/имена/username/телефон)',
      len(res) == 2 and res[0]['id'] == 101
      and res[0]['first_name'] == 'Олег'
      and res[0]['last_name'] == 'Горностаев'
      and res[0]['username'] == 'oleg_g'
      and res[0]['phone'] == '+79001234567')
check('UserApi.get_contacts: None-поля — пустые строки',
      res[1]['last_name'] == '' and res[1]['username'] == ''
      and res[1]['phone'] == '')
res = u.get_contacts(limit=1)
check('UserApi.get_contacts: limit — срезка',
      len(res) == 1 and res[0]['id'] == 101)
check('UserApi.get_contacts: вызван GetContactsRequest',
      len(u._rt.client.calls) == 2
      and u._rt.client.calls[0].__class__.__name__ == 'GetContactsRequest')


# 7. MockUserApi: демо-контакты -----------------------------------------------------------

m = MockUserApi()
res = m.get_contacts()
check('MockUserApi.get_contacts: демо-контакты',
      len(res) == 2 and res[0]['id'] == 333333333
      and res[0]['username'] == 'demo_friend'
      and len(m.get_contacts(limit=1)) == 1)


# --- итог -----------------------------------------------------------------------------

print(f'\nвсего: {TOTAL}, провалов: {len(FAILED)}')
if FAILED:
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

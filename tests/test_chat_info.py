# -*- coding: utf-8 -*-
"""Юнит-тесты тула chat_info (п162): информация о чате — бот getChat
первым, фолбэк на аккаунт владельца при 400/403 (§5.2 rev: read-оп,
повтор безопасен); нормализация выдачи модели (_chat_info_view);
chat_to_dict: has_photo (признак фото), member_count (п166);
get_chat_about: Full-сущность (GetFullUser/GetFullChannel/GetFullChat —
стабы, Telethon не нужен).

Покрытие: бот-путь (поля, урезание описания, permissions), фолбэк
(403/400), БЕЗ фолбэка (429/таймаут), bot-режим — понятная ошибка
недоступного чата (требование владельца 2026-12-28) и транзиентные
как есть, ошибка аккаунта в dual-режиме наверх, без chat —
CommandError, белый список и схема тула, chat_to_dict (private/
supergroup/channel/group/unknown; фото есть/пустое/нет),
get_chat_about (user/channel/группа/ошибка/запрещённая сущность),
bio-дополнение (требование 2026-12-28: бот-путь + description с
аккаунта; не перезаписывает; аккаунт не видит чат — база стоит;
bot-режим — без дополнения) и независимость от allow-списка.

Запуск: python test_chat_info.py (cwd не важен).
"""
import asyncio
import logging
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli import user_api
from tg_cli import user_api_base
from tg_cli import user_api_messages
from tg_cli.api import TelegramError
from tg_cli.user_api import MockUserApi, UserApi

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
_CHAT_BOT = {
    'id': _CHAT_ID, 'type': 'supergroup',
    'title': 'Тест-группа', 'username': 'test_group',
    # описание > 500 — проверка урезания в _chat_info_view
    'description': 'описание группы ' + 'x' * 600,
    'photo': {'small_file_id': 's1', 'file_id': 'f1'},
    'slow_mode_delay': 60, 'has_protected_content': True,
    'permissions': {'can_send_messages': True},
    # п166: getChat супергруппы/каналов отдаёт member_count
    'member_count': 42,
}


class FakeBot:
    """Bot API: get_chat с записью вызовов; exc_queue — исключения по
    очереди (пусто — успех); payload — возвращаемый Chat (по умолчанию
    _CHAT_BOT)."""

    def __init__(self, payload=None):
        self.calls = []
        self.exc_queue = []
        self.payload = payload

    def get_chat(self, chat):
        self.calls.append(('get_chat', chat))
        if self.exc_queue:
            raise self.exc_queue.pop(0)
        return dict(self.payload
                    if self.payload is not None else _CHAT_BOT)


class FakeUser:
    """UserApi: get_chat + get_chat_about с записью вызовов."""

    def __init__(self):
        self.calls = []

    def get_chat(self, chat):
        self.calls.append(('get_chat', chat))
        return {'id': _CHAT_ID, 'type': 'supergroup',
                'title': 'Тест-группа', 'username': 'test_group',
                'has_photo': True, 'member_count': 7}

    def get_chat_about(self, chat):
        self.calls.append(('get_chat_about', chat))
        return 'описание с аккаунта'


def make_daemon(bot=None, user=None, user_state='connected'):
    """Минимальный демон для op_chat_info (паттерн test_dual_routing:
    AgentDaemon.__new__ + _init_state, только трогаемые оп-методом
    атрибуты)."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.api = bot if bot is not None else FakeBot()
    d._user.user_api = user
    d._user._user_state = user_state
    d.lock = threading.RLock()
    d.log = logging.getLogger('test_chat_info')
    return d


# 1. Бот успешен — полный вид, аккаунт не дёргался -------------------------------

d = make_daemon(user=FakeUser())
r = d.op_chat_info({'chat': _CHAT_ID})
check('chat_info: бот успешен — account=bot, аккаунт не дёргался',
      r['account'] == 'bot' and not d._user.user_api.calls
      and d.api.calls == [('get_chat', _CHAT_ID)])
check('chat_info: поля чата (бот)',
      r['id'] == _CHAT_ID and r['type'] == 'supergroup'
      and r['title'] == 'Тест-группа' and r['username'] == 'test_group')
check('chat_info: описание урезано до 500',
      len(r['description']) == 500
      and r['description'].startswith('описание группы '))
check('chat_info: фото, настройки, permissions',
      r['has_photo'] is True and r['slow_mode_delay'] == 60
      and r['has_protected_content'] is True
      and r['permissions'] == {'can_send_messages': True})
check('chat_info: member_count — бот-путь (п166)',
      r['member_count'] == 42)

# 2. Бот 403 — фолбэк на аккаунт --------------------------------------------------

d = make_daemon(user=FakeUser())
d.api.exc_queue = [TelegramError('Forbidden: bot was kicked', 403)]
r = d.op_chat_info({'chat': _CHAT_ID})
check('chat_info: 403 бота — фолбэк на аккаунт (account=user)',
      r['account'] == 'user'
      and d._user.user_api.calls == [('get_chat', _CHAT_ID),
                                     ('get_chat_about', _CHAT_ID)])
check('chat_info: аккаунт — поля и описание из Full',
      r['type'] == 'supergroup' and r['title'] == 'Тест-группа'
      and r['has_photo'] is True
      and r['description'] == 'описание с аккаунта')
check('chat_info: аккаунт — bot-полей нет (permissions/slow_mode)',
      'permissions' not in r and 'slow_mode_delay' not in r)
check('chat_info: member_count — аккаунт-путь (п166)',
      r['member_count'] == 7)

# 3. Бот 400 (чат не найден) — фолбэк ----------------------------------------------

d = make_daemon(user=FakeUser())
d.api.exc_queue = [TelegramError('Bad Request: chat not found', 400)]
r = d.op_chat_info({'chat': _CHAT_ID})
check('chat_info: 400 — фолбэк на аккаунт', r['account'] == 'user')

# 4. Сеть/429/таймаут — БЕЗ фолбэка ------------------------------------------------

d = make_daemon(user=FakeUser())
d.api.exc_queue = [TelegramError('Too Many Requests', 429)]
try:
    d.op_chat_info({'chat': _CHAT_ID})
    check('chat_info: 429 — ошибка наверх, БЕЗ фолбэка', False)
except TelegramError:
    check('chat_info: 429 — ошибка наверх, БЕЗ фолбэка',
          not d._user.user_api.calls)

_e_timeout = TelegramError('timeout')
_e_timeout.is_timeout = True
d = make_daemon(user=FakeUser())
d.api.exc_queue = [_e_timeout]
try:
    d.op_chat_info({'chat': _CHAT_ID})
    check('chat_info: таймаут — БЕЗ фолбэка', False)
except TelegramError:
    check('chat_info: таймаут — БЕЗ фолбэка',
          not d._user.user_api.calls)

# 5. Bot-режим: чат боту недоступен — понятная ошибка
#    (требование владельца 2026-12-28; не сырая ошибка Telegram) ----

d = make_daemon(user=None)                 # user-клиента нет вовсе
d.api.exc_queue = [TelegramError('Bad Request: chat not found', 400)]
try:
    d.op_chat_info({'chat': _CHAT_ID})
    check('chat_info: bot-режим, 400 — CommandError', False)
except agentd.CommandError as e:
    msg = str(e)
    check('chat_info: bot-режим, 400 — понятная: чат, причина, '
          'user-клиент',
          'chat_info' in msg and str(_CHAT_ID) in msg
          and 'user-клиент не подключён' in msg and 'Bad Request' in msg)
d = make_daemon(user=FakeUser(), user_state='error')
d.api.exc_queue = [TelegramError('Forbidden: bot was kicked', 403)]
try:
    d.op_chat_info({'chat': _CHAT_ID})
    check('chat_info: клиент не подключён — понятная ошибка', False)
except agentd.CommandError:
    check('chat_info: клиент не подключён — понятная ошибка', True)

# транзиентная ошибка (429) — не «чат недоступен»: как есть
d = make_daemon(user=None)
d.api.exc_queue = [TelegramError('Too Many Requests', 429)]
try:
    d.op_chat_info({'chat': _CHAT_ID})
    check('chat_info: bot-режим, 429 — TelegramError как есть', False)
except agentd.CommandError:
    check('chat_info: bot-режим, 429 — TelegramError как есть', False)
except TelegramError:
    check('chat_info: bot-режим, 429 — TelegramError как есть', True)

# dual-режим: аккаунт подключён, но чат недоступен и ему — ошибка
# аккаунта наверх (не оборачивается bot-веткой)
class FailUser(FakeUser):
    """Аккаунт тоже не видит чат."""

    def get_chat(self, chat):
        self.calls.append(('get_chat', chat))
        raise user_api.UserApiError('Чат не найден или недоступен')


d = make_daemon(user=FailUser())
d.api.exc_queue = [TelegramError('Forbidden', 403)]
try:
    d.op_chat_info({'chat': _CHAT_ID})
    check('chat_info: dual, аккаунт тоже не видит — его ошибка наверх',
          False)
except agentd.CommandError:
    # bot-обёртка не должна срабатывать: аккаунт был подключён
    check('chat_info: dual, аккаунт тоже не видит — его ошибка наверх',
          False)
except user_api.UserApiError:
    check('chat_info: dual, аккаунт тоже не видит — его ошибка наверх',
          True)

# 6. Без chat — CommandError --------------------------------------------------------

d = make_daemon()
try:
    d.op_chat_info({})
    check('chat_info: без chat — CommandError', False)
except agentd.CommandError as e:
    check('chat_info: без chat — CommandError', 'chat_info' in str(e))

# 7. Тул в белом списке и схема -----------------------------------------------------

check('chat_info: в HARNESS_TOOL_NAMES',
      'chat_info' in agentd.HARNESS_TOOL_NAMES)
_schema = next((t for t in agentd.HARNESS_TOOL_SCHEMAS
                if t['function']['name'] == 'chat_info'), None)
check('chat_info: схема есть, параметр chat',
      _schema is not None
      and 'chat' in _schema['function']['parameters']['properties'])

# 8. chat_to_dict: has_photo (стабы — паттерн test_user_chat_action) ----------------


class _T:
    User = type('User', (), {})
    Channel = type('Channel', (), {})
    Chat = type('Chat', (), {})


_orig_base = user_api_base._telethon
user_api_base._telethon = lambda: (None, None, None, _T, None)
try:
    u = _T.User()
    u.id = 1
    u.first_name = 'Иван'
    u.last_name = 'Иванов'
    u.username = 'ivan'
    d1 = user_api_base.chat_to_dict(u)
    check('chat_to_dict: private без фото — без has_photo',
          d1['type'] == 'private' and 'has_photo' not in d1)
    check('chat_to_dict: private — без member_count (п166: у User '
          'participants_count нет)',
          'member_count' not in d1)
    u.photo = SimpleNamespace(photo_id=123)
    d2 = user_api_base.chat_to_dict(u)
    check('chat_to_dict: User с фото — has_photo',
          d2['has_photo'] is True)
    u.photo = SimpleNamespace()          # Empty-вариант: нет photo_id
    d3 = user_api_base.chat_to_dict(u)
    check('chat_to_dict: пустое фото — без has_photo',
          'has_photo' not in d3)
    c = _T.Channel()
    c.id = -1001
    c.title = 'Канал'
    c.megagroup = True
    c.username = None                     # поле есть всегда (Telethon)
    c.photo = SimpleNamespace(photo_id=7)
    c.participants_count = 100            # п166: у Channel есть
    d4 = user_api_base.chat_to_dict(c)
    check('chat_to_dict: Channel (supergroup) с фото',
          d4['type'] == 'supergroup' and d4['has_photo'] is True)
    check('chat_to_dict: Channel — member_count из participants_count '
          '(п166)',
          d4['member_count'] == 100)
    c.megagroup = False
    d5 = user_api_base.chat_to_dict(c)
    check('chat_to_dict: Channel (канал) — type channel',
          d5['type'] == 'channel')
    g = _T.Chat()
    g.id = 42
    g.title = 'Группа'
    d6 = user_api_base.chat_to_dict(g)
    check('chat_to_dict: Chat (группа) без фото',
          d6['type'] == 'group' and 'has_photo' not in d6)
    check('chat_to_dict: Chat без participants_count — без '
          'member_count (п166)',
          'member_count' not in d6)
    g.participants_count = 5
    d6b = user_api_base.chat_to_dict(g)
    check('chat_to_dict: Chat с participants_count — member_count '
          '(п166)',
          d6b['member_count'] == 5)
    f = SimpleNamespace(id=5)             # ChatForbidden и прочее
    d7 = user_api_base.chat_to_dict(f)
    check('chat_to_dict: неизвестный тип — unknown, без фото',
          d7['type'] == 'unknown' and 'has_photo' not in d7)
finally:
    user_api_base._telethon = _orig_base

# 9. get_chat_about: Full-сущность (стабы) ------------------------------------------


class _ReqUser:
    def __init__(self, entity):
        self.entity = entity


class _ReqChannel:
    def __init__(self, entity):
        self.entity = entity


class _ReqChat:
    def __init__(self, entity):
        self.entity = entity


functions_fake = SimpleNamespace(
    users=SimpleNamespace(GetFullUserRequest=_ReqUser),
    channels=SimpleNamespace(GetFullChannelRequest=_ReqChannel),
    messages=SimpleNamespace(GetFullChatRequest=_ReqChat))
types_fake = SimpleNamespace(User=_T.User, Channel=_T.Channel,
                             Chat=_T.Chat)
rec = {'req': None, 'full': None}
_orig_user = user_api_messages._telethon
user_api_messages._telethon = lambda: (None, None, functions_fake,
                                       types_fake, None)


async def _client(req):
    rec['req'] = req
    return rec['full']


def _tl_call(fn, retry_on_flood=False):
    res = fn()
    return asyncio.run(res) if asyncio.iscoroutine(res) else res


obj = object.__new__(UserApi)
obj._throttle = lambda: None
obj._tl_call = _tl_call
obj._rt = SimpleNamespace(client=_client)


def _entity_factory(chat_id):
    if chat_id == 'u':
        e = _T.User()
        e.id = 1
        return e
    if chat_id == 'c':
        e = _T.Channel()
        e.id = -1001
        return e
    if chat_id == 'g':
        e = _T.Chat()
        e.id = 42
        return e
    return object()                        # ChatForbidden и прочее


obj._entity = _entity_factory
try:
    rec['full'] = SimpleNamespace(about='о себе')
    check('get_chat_about: User — GetFullUserRequest(entity), about',
          obj.get_chat_about('u') == 'о себе'
          and isinstance(rec['req'], _ReqUser)
          and rec['req'].entity.id == 1)
    rec['full'] = SimpleNamespace(about='')
    check('get_chat_about: Channel — GetFullChannelRequest, пустой '
          'about — пустая строка',
          obj.get_chat_about('c') == ''
          and isinstance(rec['req'], _ReqChannel))
    rec['full'] = SimpleNamespace()        # нет поля about
    check('get_chat_about: группа — GetFullChatRequest(entity.id), '
          'без about — пустая строка',
          obj.get_chat_about('g') == ''
          and isinstance(rec['req'], _ReqChat)
          and rec['req'].entity == 42)

    # ошибка запроса (нет доступа) — пустая строка (chat_info не
    # падает из-за описания)
    def _boom(fn, retry_on_flood=False):
        raise TelegramError('Could not get peer info')

    obj._tl_call = _boom
    check('get_chat_about: ошибка запроса — пустая строка',
          obj.get_chat_about('c') == '')
    obj._tl_call = _tl_call

    # запрещённая сущность — без запроса, пустая строка
    obj._entity = lambda cid: object()
    rec['req'] = None
    check('get_chat_about: запрещённая сущность — пустая строка '
          'без запроса',
          obj.get_chat_about('x') == '' and rec['req'] is None)

    # чат не найден (_entity) — UserApiError наверх
    def _no_entity(cid):
        raise user_api.UserApiError('Чат не найден или недоступен')

    obj._entity = _no_entity
    try:
        obj.get_chat_about('u')
        check('get_chat_about: чат не найден — UserApiError наверх',
              False)
    except user_api.UserApiError:
        check('get_chat_about: чат не найден — UserApiError наверх',
              True)
finally:
    user_api_messages._telethon = _orig_user

# 10. MockUserApi: get_chat_about (демо-режим) --------------------------------------

m = MockUserApi()
check('MockUserApi.get_chat_about: демо-канал — описание',
      m.get_chat_about('-1009876543210') == 'Демо-канал: описание (п162).')
check('MockUserApi.get_chat_about: прочий чат — пустая строка',
      m.get_chat_about('333333333') == '')

# 11. Bio-дополнение: база от бота + description с аккаунта
#     (требование владельца 2026-12-28: приват-чат — Bot API
#     description не отдаёт; аккаунт запрашивается напрямую,
#     allow-список на поиск не влияет) ------------------------------------

_PRIVATE_BOT = {'id': 716828753, 'type': 'private',
                'first_name': 'Artem', 'username': 'elqelinho',
                'photo': {'small_file_id': 's', 'file_id': 'f'}}


class BioUser(FakeUser):
    """Аккаунт с известным bio."""

    def get_chat_about(self, chat):
        self.calls.append(('get_chat_about', chat))
        return 'bio с аккаунта'


# бот успешен (приват-чат, описания нет) + аккаунт доступен —
# bio добавлено, account остаётся источником базы
d = make_daemon(bot=FakeBot(payload=_PRIVATE_BOT), user=BioUser())
r = d.op_chat_info({'chat': 716828753})
check('bio-дополнение: бот-путь — description добавлен с аккаунта',
      r['account'] == 'bot' and r['description'] == 'bio с аккаунта'
      and r['first_name'] == 'Artem' and r['has_photo'] is True)
check('bio-дополнение: get_chat_about аккаунта вызван',
      ('get_chat_about', 716828753) in d._user.user_api.calls)

# у бота есть описание (группа) — аккаунт не перезаписывает и не
# дёргается лишний раз
d = make_daemon(user=BioUser())
r = d.op_chat_info({'chat': _CHAT_ID})
check('bio-дополнение: у бота есть описание — не перезаписано, '
      'аккаунт не дёргался',
      r['description'].startswith('описание группы ')
      and not any(c[0] == 'get_chat_about'
                  for c in d._user.user_api.calls))

# аккаунт не видит чат (об ошибка) — база стоит, падения нет
class NoBioUser(FakeUser):
    """Аккаунт не может получить about."""

    def get_chat_about(self, chat):
        self.calls.append(('get_chat_about', chat))
        raise user_api.UserApiError('Чат не найден или недоступен')


d = make_daemon(bot=FakeBot(payload=_PRIVATE_BOT), user=NoBioUser())
r = d.op_chat_info({'chat': 716828753})
check('bio-дополнение: аккаунт не видит чат — база без description, '
      'без падения',
      r['account'] == 'bot' and 'description' not in r
      and r['first_name'] == 'Artem')

# bot-режим (аккаунта нет) — приват без description (дополнять нечем)
d = make_daemon(bot=FakeBot(payload=_PRIVATE_BOT), user=None)
r = d.op_chat_info({'chat': 716828753})
check('bio-дополнение: bot-режим — без description (дополнять нечем)',
      r['account'] == 'bot' and 'description' not in r)

# allow-список не влияет на поиск информации (требование владельца
# 2026-12-28): чата в allow-списке нет — информация всё равно
# возвращается (оп не читает allow-список)
d = make_daemon(bot=FakeBot(payload=_PRIVATE_BOT), user=BioUser())
d._run.filt_allow = ['-999999']
r = d.op_chat_info({'chat': 716828753})
check('allow-список: чат вне списка — информация возвращается '
      '(bio-дополнение работает)',
      r['account'] == 'bot' and r['description'] == 'bio с аккаунта')

print()
if FAILED:
    print(f'FAILED: {len(FAILED)}/{TOTAL}')
    for name in FAILED:
        print('  -', name)
    sys.exit(1)
print(f'OK: {TOTAL} проверок пройдено')
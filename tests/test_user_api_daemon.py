# -*- coding: utf-8 -*-
"""Юнит-тест п185.1 (+нюансы п185.3): DaemonUserApi — тонкий клиент
демона.

Проверяет: whitelist (⊆ публичные методы UserApi; жизненный цикл/
поток событий/internals/bytes-метод — вне), форвардинг через user_call
(params/результат/пер-call таймаут, восстановление кортежа
(path, info)), маппинг ошибок (SessionNotRunning/CommandError →
UserApiError), контракт hasattr-стражей (read_notify,
get_user_profile_photos — False, как до п185), маршрутизацию
(_daemon_user_connected: connected/error/нет user_login/демон мёртв/
demo; _make_user_api: DaemonUserApi при живом демоне, локальный
UserApi иначе), op_user_call демона (whitelist/подключён/
прокидывание args-kwargs/аудит send_*: origin send/media/poll,
account='user'; не-send — без записи; ошибки UserApi — проброс) и
резолв диспетчером (getattr op_). п185.3: нормализация dest_dir
(относительный → абсолютный, cwd REPL), JSON-конвенция результата
user_call (Path/datetime → JSON; bytes — ValueError), аудит
пер-call таймаутов (дефолт ≥ внутренних потолков + запас).
"""
import logging
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_agentd
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli import commands_common, commands_core
from tg_cli.agentd_ops_user import _json_safe
from tg_cli.commands_common import CommandError, _daemon_user_connected
from tg_cli.user_api import UserApi, UserApiError
from tg_cli.user_api_daemon import (DaemonUserApi, USER_API_PASSTHROUGH,
                                    _TIMEOUT_DEFAULT, _TIMEOUTS)

_orig_client_call = agentd.client_call

# 1. Whitelist: ⊆ публичные методы UserApi; вне — жизненный цикл,
#    поток событий (п185.2), internals, n/a для user-зоны
_public = {n for n in dir(UserApi)
           if not n.startswith('_') and callable(getattr(UserApi, n, None))}
_missing = sorted(set(USER_API_PASSTHROUGH) - _public)
assert not _missing, f'методы whitelist не в UserApi: {_missing}'
for _excl in ('connect', 'close', 'is_authorized', 'login', 'drain_queue',
              'get_updates', 'resolve_forward', 'set_my_commands',
              'fetch_message'):   # п185.3: bytes — вне JSON-конвенции
    assert _excl not in USER_API_PASSTHROUGH, _excl
print('1. п185.1 OK: whitelist ⊆ публичные методы UserApi '
      f'({len(USER_API_PASSTHROUGH)} шт.); жизненный цикл/поток/'
      'internals — вне')

# 2. Форвардинг: params → user_call; результат; кортеж; таймауты;
#    ошибки → UserApiError
class _FakeConfig:
    """Конфиг-стаб прокси (порт/auth/throttle)."""
    agent_port = 12345
    agent_auth = 'x'
    throttle = (1.5, 4.0)


_calls = []


def _fake_client_call(config, op, params=None, timeout=15.0):
    """Фейковый client_call: журнал вызовов + правдоподобные результаты."""
    _calls.append((config, op, params, timeout))
    method = (params or {}).get('method')
    if method == 'download_file':
        return {'result': ['/tmp/x.txt', {'size': 1}]}
    if method == 'send_message':
        return {'result': {'message_id': 7, 'date': 1, 'text': 'привет'}}
    return {'result': {'ok': True}}


agentd.client_call = _fake_client_call
try:
    cfg2 = _FakeConfig()
    api2 = DaemonUserApi(cfg2)
    # policy-поля — из конфига; жизненный цикл — семантика прокси
    assert api2.throttle_min == 1.5 and api2.throttle_max == 4.0
    assert api2.flood_wait_cap == 120.0
    assert api2.connect() is None and api2.close() is None
    assert api2.is_authorized() is True
    # форвардинг: method/args/kwargs → params user_call
    msg = api2.send_message(123, 'привет', reply_to=7)
    cfgc, opc, params, timeout = _calls[-1]
    assert cfgc is cfg2 and opc == 'user_call'
    assert params == {'method': 'send_message', 'args': [123, 'привет'],
                      'kwargs': {'reply_to': 7}}, params
    assert timeout == _TIMEOUT_DEFAULT
    assert msg == {'message_id': 7, 'date': 1, 'text': 'привет'}
    # пустые kwargs — прокидываются пустым словарём
    api2.get_chat(5)
    assert _calls[-1][2] == {'method': 'get_chat', 'args': [5],
                             'kwargs': {}}, _calls[-1][2]
    # кортежный результат восстанавливается (JSON — массив)
    path, info = api2.download_file('fid')
    assert (path, info) == ('/tmp/x.txt', {'size': 1})
    # per-call таймаут долгого метода
    api2.export_history(123)
    assert _calls[-1][3] == _TIMEOUTS['export_history']
finally:
    agentd.client_call = _orig_client_call


def _raise_snr(config, op, params=None, timeout=15.0):
    raise agentd.SessionNotRunning('агент-сессия не запущена')


def _raise_ce(config, op, params=None, timeout=15.0):
    raise CommandError('демон отказал: тест')


api2b = DaemonUserApi(_FakeConfig())
try:
    for _raise, _frag in ((_raise_snr, 'демон не запущен'),
                          (_raise_ce, 'демон отказал: тест')):
        agentd.client_call = _raise
        try:
            api2b.send_message(1, 'x')
            raise AssertionError('ожидался UserApiError')
        except UserApiError as e:
            assert _frag in str(e), str(e)
finally:
    agentd.client_call = _orig_client_call

# 3. hasattr-контракт (стражи команд сохраняются): whitelist — True,
#    остальное — AttributeError (read_notify/userphoto — как до п185)
assert hasattr(api2b, 'send_message') and hasattr(api2b, 'export_history')
assert hasattr(api2b, 'download_message')      # agent export → telethon
assert not hasattr(api2b, 'read_notify')       # chatting — колбэка нет
assert not hasattr(api2b, 'get_user_profile_photos')   # userphoto — бот
# поток событий — прокси-метод п185.2 (кольцо user_events, не whitelist)
assert hasattr(api2b, 'get_updates') and callable(api2b.get_updates)
assert not hasattr(api2b, 'drain_queue')       # internals демона
assert not hasattr(api2b, 'resolve_forward')   # internals демона
print('2-3. п185.1 OK: форвардинг user_call (params/результат/кортеж/'
      'таймауты), ошибки → UserApiError, hasattr-стражи сохранены')

# 4. Маршрутизация: _daemon_user_connected (один зонд статуса) и
#    _make_user_api (прокси при живом демоне, локальный UserApi иначе)
class _Ctx4:
    """Минимальный стаб контекста REPL (без реального Config)."""

    def __init__(self, demo=False):
        self.demo = demo
        self.config = _FakeConfig()
        self.backend = 'user'
        self.ui = None
        self._api = None


def _status_call(status, exc=None):
    def fake(config, op, params=None, timeout=15.0):
        if exc is not None:
            raise exc
        return status
    return fake


agentd.client_call = _status_call({'user_login': {'state': 'connected'}})
try:
    assert _daemon_user_connected(_Ctx4()) is True
    agentd.client_call = _status_call({'user_login': {'state': 'error'}})
    assert _daemon_user_connected(_Ctx4()) is False
    agentd.client_call = _status_call({})          # user_login нет
    assert _daemon_user_connected(_Ctx4()) is False
    agentd.client_call = _status_call(
        None, exc=agentd.SessionNotRunning('x'))   # демон мёртв
    assert _daemon_user_connected(_Ctx4()) is False
    # demo — без зонда (даже при «живом» демоне)
    agentd.client_call = _status_call({'user_login': {'state': 'connected'}})
    assert _daemon_user_connected(_Ctx4(demo=True)) is False
finally:
    agentd.client_call = _orig_client_call

# _make_user_api: демон подключён — DaemonUserApi (api_id/hash не нужны)
ctx4 = _Ctx4()
_orig_dn = commands_core._daemon_user_connected
commands_core._daemon_user_connected = lambda c: True
try:
    assert isinstance(commands_core.Context._make_user_api(ctx4),
                      DaemonUserApi)
finally:
    commands_core._daemon_user_connected = _orig_dn
# демон не живёт — локальный UserApi (_new_user_api — стаб)
ctx4b = _Ctx4()
ctx4b.config = SimpleNamespace(throttle=(0.0, 0.0), user_api_id=1,
                               user_api_hash='h')
_sentinel = object()
_orig_nu = commands_core._new_user_api
commands_core._new_user_api = lambda c, notify=None: _sentinel
commands_core._daemon_user_connected = lambda c: False
try:
    assert commands_core.Context._make_user_api(ctx4b) is _sentinel
finally:
    commands_core._new_user_api = _orig_nu
    commands_core._daemon_user_connected = _orig_dn
print('4. п185.1 OK: маршрутизация — connected → DaemonUserApi, '
      'иначе локальный UserApi; _daemon_user_connected: '
      'connected/error/нет user_login/демон мёртв/demo — верно')

# 5. Демон op_user_call: whitelist, состояние клиента, прокидывание,
#    аудит send_* (решение б), не-send — без записи; резолв
#    диспетчером (getattr op_)
class _FakeUserApi5:
    """Фейковый UserApi демона: журнал вызовов, Bot-стиль результаты."""

    def __init__(self):
        self.calls = []

    def send_message(self, chat_id, text, reply_to=None, silent=False,
                     **extra):
        self.calls.append(('send_message', chat_id, text, reply_to))
        return {'message_id': 7, 'date': 100, 'text': text}

    def send_photo(self, chat_id, source, caption=None, reply_to=None,
                   **kw):
        self.calls.append(('send_photo', chat_id, caption))
        return {'message_id': 8, 'date': 101, 'caption': caption}

    def send_poll(self, chat_id, question, options, **kw):
        self.calls.append(('send_poll', chat_id, question))
        return {'message_id': 9, 'date': 102}

    def send_chat_action(self, chat_id, action='typing'):
        self.calls.append(('send_chat_action', chat_id, action))

    def get_chat(self, chat_id):
        self.calls.append(('get_chat', chat_id))
        return {'id': chat_id, 'title': 'Тест'}


def _mk42():
    """Стаб демона (паттерн _mk38 test_agentd): __new__ + _init_state."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.log = logging.getLogger('tg_cli.test_p185')
    d.log.addHandler(logging.NullHandler())
    d.log.propagate = False
    d.lock = threading.RLock()
    d._user._user_state = 'connected'
    d._user.user_api = _FakeUserApi5()
    d.sent = []
    d._log_sent = (lambda chat, msg, text, origin, extra=None:
                   d.sent.append((chat, msg, text, origin, extra)))
    return d


d42 = _mk42()
# метод вне whitelist — отказ; пустой method — отказ
for _req in ({'method': 'drain_queue'}, {'method': 'get_updates'}, {}):
    try:
        d42.op_user_call(_req)
        raise AssertionError(f'ожидался CommandError: {_req}')
    except CommandError as e:
        assert 'недоступен' in str(e), str(e)
# user-клиент не подключён — отказ
d42._user._user_state = 'error'
try:
    d42.op_user_call({'method': 'get_chat', 'args': [1]})
    raise AssertionError('ожидался CommandError')
except CommandError as e:
    assert 'не подключён' in str(e), str(e)
d42._user._user_state = 'connected'
# прокидывание: args/kwargs → UserApi; результат → {'result': ...}
r42 = d42.op_user_call({'method': 'send_message', 'args': [123, 'привет'],
                        'kwargs': {'reply_to': 7}})
assert r42 == {'result': {'message_id': 7, 'date': 100,
                          'text': 'привет'}}, r42
assert d42._user.user_api.calls[-1] == ('send_message', 123, 'привет', 7)
# аудит (решение б): sent_log — origin 'send', account 'user', reply_to
chat, msg, text, origin, extra = d42.sent[-1]
assert (str(chat), text, origin) == ('123', 'привет', 'send')
assert extra.account == 'user' and extra.reply_to == 7
assert msg.get('message_id') == 7
# медиа — origin 'media', тип медиа, caption
d42.op_user_call({'method': 'send_photo', 'args': [5, '/tmp/p.jpg'],
                  'kwargs': {'caption': 'картинка'}})
chat, msg, text, origin, extra = d42.sent[-1]
assert (str(chat), text, origin, extra.media) == (
    '5', 'картинка', 'media', 'photo'), (chat, text, origin, extra.media)
# опрос — origin 'poll', вопрос
d42.op_user_call({'method': 'send_poll', 'args': [5, 'Вопрос?', ['а', 'б']]})
chat, msg, text, origin, extra = d42.sent[-1]
assert (str(chat), text, origin) == ('5', 'Вопрос?', 'poll')
# не-send — без записи (индикатор, чтение)
n42 = len(d42.sent)
d42.op_user_call({'method': 'send_chat_action', 'args': [5]})
d42.op_user_call({'method': 'get_chat', 'args': [5]})
assert len(d42.sent) == n42
# ошибка UserApi — проброс (конверт {'ok': False} строит _handle_conn)
class _Boom5:
    def get_chat(self, chat_id):
        raise UserApiError('чат не найден')


d42._user.user_api = _Boom5()
try:
    d42.op_user_call({'method': 'get_chat', 'args': [1]})
    raise AssertionError('ожидался UserApiError')
except UserApiError as e:
    assert str(e) == 'чат не найден'
# Резолв диспетчером: op_user_call находится через getattr(self, 'op_'+op)
assert callable(getattr(agentd.AgentDaemon, 'op_user_call', None))
print('5. п185.1 OK: op_user_call — whitelist/подключён/прокидывание; '
      'аудит send_* (send/media/poll, account=user); не-send — без '
      'записи; ошибки — проброс; op виден диспетчеру')

# 6. п185.3: нормализация dest_dir (относительный → абсолютный, cwd
#    REPL — демон не резолвит против своего cwd); JSON-конвенция
#    результата user_call (Path/datetime → JSON; bytes — ValueError);
#    аудит пер-call таймаутов (дефолт ≥ внутренних потолков + запас)
agentd.client_call = _fake_client_call
try:
    api6 = DaemonUserApi(_FakeConfig())
    # позиционный dest_dir → абсолютный (cwd REPL)
    api6.download_message(1, 2, 'tmp')
    assert _calls[-1][2]['args'][2] == str(Path('tmp').resolve())
    # kwargs dest_dir → абсолютный
    api6.download_message(1, 2, dest_dir='x')
    assert _calls[-1][2]['kwargs']['dest_dir'] == str(Path('x').resolve())
    # абсолютный — как есть (разделители не трогает)
    api6.download_message(1, 2, 'C:/tmp/dl')
    assert _calls[-1][2]['args'][2] == 'C:/tmp/dl'
    # download_file: dest_dir — второй позиционный
    api6.download_file('fid', 'rel')
    assert _calls[-1][2]['args'][1] == str(Path('rel').resolve())
    # без dest_dir — аргументы как есть
    api6.download_message(1, 2)
    assert _calls[-1][2]['args'] == [1, 2]
finally:
    agentd.client_call = _orig_client_call
# аудит таймаутов: дефолт ≥ внутренних потолков демона (flood-пауза
# 120; download_media 120) + запас; export_history — дольше дефолта
assert _TIMEOUT_DEFAULT >= 120.0 + 30.0
assert _TIMEOUTS['export_history'] > _TIMEOUT_DEFAULT
# _json_safe: Path → str; datetime → isoformat; рекурсия; tuple → list
_p6a = Path('a/b.txt')
assert _json_safe(_p6a) == str(_p6a)
assert _json_safe({'p': Path('a'), 'n': [1, 2],
                   't': (Path('b'), {'s': 1})}) \
    == {'p': 'a', 'n': [1, 2], 't': ['b', {'s': 1}]}
assert _json_safe(datetime(2026, 12, 30, 12, 0)) == '2026-12-30T12:00:00'
assert _json_safe('plain') == 'plain' and _json_safe(5) == 5
try:
    _json_safe(b'bytes')
    raise AssertionError('ожидался ValueError для bytes')
except ValueError as e:
    assert 'JSON' in str(e)
# op_user_call: результат санитизирован (Path → str; tuple → list —
# JSON-форма; клиент восстановит кортеж _TUPLE_RESULTS)
d6 = _mk42()
_p6 = Path('dl/f.txt')
d6._user.user_api = SimpleNamespace(
    download_message=lambda chat, mid, dest: (_p6, {'file_size': 10}))
r6 = d6.op_user_call({'method': 'download_message', 'args': [1, 2, 'dl']})
assert r6 == {'result': [str(_p6), {'file_size': 10}]}, r6
# bytes-результат — ValueError (явная ошибка, а не падение json.dumps
# в потоке соединения демона)
d6._user.user_api = SimpleNamespace(get_chat=lambda chat_id: b'\x00raw')
try:
    d6.op_user_call({'method': 'get_chat', 'args': [1]})
    raise AssertionError('ожидался ValueError для bytes')
except ValueError:
    pass
print('6. п185.3 OK: dest_dir нормализован (cwd REPL; абсолютный — как '
      'есть); JSON-конвенция (Path/datetime → JSON; bytes — ValueError); '
      'таймауты: дефолт ≥ потолки+запас')

print('п185.1+п185.3 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

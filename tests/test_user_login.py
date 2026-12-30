# -*- coding: utf-8 -*-
"""Юнит-тесты первичной аутентификации dual-режима (USER_ASISTANCE.md §9).

Проверяет: конфиг-гейт user_login_enabled (дефолт/значение), отказ
старта демона без api_id/api_hash, состояния user-клиента (connected /
awaiting_login / error — fake UserApi), повтор при ошибке соединения,
дренаж очереди (UserApi.drain_queue + счётчик демона), блок user_login
в agent status, close user-клиента при остановке, демо-пропуск,
CLI-гейт user login/logout при живом демоне (_user_session_busy_error).

Запуск: python test_user_login.py (cwd не важен).
"""
import json
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

# Герметичность секретов (п103 уровень 1): MemoryStore вместо keyring
# ОС — тесты не трогают настоящее хранилище (run_all.py ставит то же)
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.commands import (CommandError, Context,
                             _user_session_busy_error,
                             _user_session_conflict_warning)
from tg_cli.config import Config
from tg_cli.user_api import UserApi, UserApiError

# telethon (п77): секция 10 (форма 2FA-логина) требует Telethon — без
# него файл пропускается, регрессия не краснеет целиком (полный прогон:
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


TMP = Path(tempfile.gettempdir()) / 'tgcli_unit_user_login'
if TMP.exists():
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

cfg_path = TMP / 'config.json'
cfg_path.write_text(json.dumps({'owner_id': '42'}), encoding='utf-8')
config = Config(str(cfg_path))
# Токен — только keyring (п106): инъекция в хранилище процесса
config.set_token('X')
ctx = Context(config)
ctx._api = object()   # демон в этих тестах не опрашивает Telegram


# ---- fake UserApi (управляемый: авторизация/сбой/закрытия) ------------------

CONTROL = {'authorized': True, 'exc': None,
           'me': {'id': 777, 'first_name': 'Тест', 'last_name': 'Тестов',
                  'username': 'test_user', 'is_bot': False}}


class FakeUserApi:
    instances = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.connected = False
        self.closed = False
        self._queue = queue.Queue()
        FakeUserApi.instances.append(self)

    def connect(self):
        if CONTROL['exc'] is not None:
            raise CONTROL['exc']
        self.connected = True
        return bool(CONTROL['authorized'])

    def get_me_quiet(self):
        if self.connected and CONTROL['authorized']:
            return dict(CONTROL['me'])
        return None

    def close(self):
        self.closed = True

    def drain_queue(self):
        out = []
        try:
            while True:
                out.append(self._queue.get_nowait())
        except queue.Empty:
            pass
        return out


def make_daemon(user_login=True, api_id='123', api_hash='hash'):
    config.data['user_login_enabled'] = user_login
    # Реквизиты user-режима — только keyring (п103/п106)
    if api_id is None:
        config._secrets.delete('user_api_id')
        config._secrets.delete('user_api_hash')
    else:
        config._secrets.set('user_api_id', api_id)
        config._secrets.set('user_api_hash', api_hash)
    return agentd.AgentDaemon(ctx, None, 'open')


# 1. Конфиг-гейт ----------------------------------------------------------------

cfg2_path = TMP / 'cfg2.json'
cfg2_path.write_text(json.dumps({}), encoding='utf-8')
cfg2 = Config(str(cfg2_path))
check('конфиг: user_login_enabled по умолчанию False',
      cfg2.user_login_enabled is False)
cfg2.data['user_login_enabled'] = True
check('конфиг: свойство читает True', cfg2.user_login_enabled is True)

# 2. Валидация старта демона ----------------------------------------------------

try:
    make_daemon(user_login=True, api_id=None)
    check('демон: enabled без api_id/api_hash — отказ старта', False)
except CommandError as e:
    check('демон: enabled без api_id/api_hash — отказ старта',
          'api_id' in str(e))

d = make_daemon(user_login=True)
check('демон: enabled — состояние connecting', d._user._user_state == 'connecting')
check('демон: enabled — user_api не строится в __init__ (фон в run())',
      d._user.user_api is None and d._user._user_thread is None)
d = make_daemon(user_login=False)
check('демон: выключен — состояние disabled', d._user._user_state == 'disabled')

# 3. Попытка подключения: три состояния -----------------------------------------

_orig_user_api = agentd.UserApi
agentd.UserApi = FakeUserApi
try:
    CONTROL['exc'] = None
    CONTROL['authorized'] = True
    d = make_daemon(user_login=True)
    state = d._user_login_attempt()
    check('попытка: сессия валидна — connected',
          state == 'connected' and d._user._user_state == 'connected')
    check('попытка: connected — user_api удерживается', d._user.user_api is not None)
    check('попытка: connected — id/имя в _user_info',
          (d._user._user_info or {}).get('id') == 777
          and d._user._user_info.get('first_name') == 'Тест')
    fake = d._user.user_api
    check('попытка: путь сессии — каталог конфига/user.session',
          str(fake.args[0]).endswith(str(Path(config.path).parent
                                         / 'user.session')))
    check('попытка: реквизиты переданы', fake.args[1] == 123
          and fake.args[2] == 'hash')
    check('попытка: throttle из конфига (дефолт 3/10)',
          fake.throttle_min == 3.0 and fake.throttle_max == 10.0)
    check('попытка: notify анти-flood задан',
          fake.kwargs.get('notify') == d._user_flood_notify)

    CONTROL['authorized'] = False
    d = make_daemon(user_login=True)
    state = d._user_login_attempt()
    check('попытка: сессия невалидна — awaiting_login',
          state == 'awaiting_login' and d._user._user_state == 'awaiting_login')
    inst = FakeUserApi.instances[-1]
    check('попытка: awaiting_login — клиент закрыт (файл освобождён)',
          inst.closed)
    check('попытка: awaiting_login — user_api не удерживается',
          d._user.user_api is None and d._user._user_info is None)

    CONTROL['exc'] = RuntimeError('нет сети')
    d = make_daemon(user_login=True)
    state = d._user_login_attempt()
    check('попытка: сбой — error + текст',
          state == 'error' and 'нет сети' in (d._user._user_error or ''))
    inst = FakeUserApi.instances[-1]
    check('попытка: сбой — клиент закрыт', inst.closed)

    # 4. Повтор при ошибке соединения (_user_login_start) -----------------------
    CONTROL['exc'] = RuntimeError('нет сети')
    d = make_daemon(user_login=True)
    _orig_retry = agentd.USER_LOGIN_RETRY_SEC
    agentd.USER_LOGIN_RETRY_SEC = 0.01
    try:
        n0 = len(FakeUserApi.instances)
        t = threading.Thread(target=d._user_login_start, daemon=True)
        t.start()
        time.sleep(0.3)
        d.stop_event.set()
        t.join(timeout=5)
        check('старт: повтор при error (>=2 попыток за 0.3 с)',
              len(FakeUserApi.instances) - n0 >= 2)
        check('старт: состояние — error', d._user._user_state == 'error')
    finally:
        agentd.USER_LOGIN_RETRY_SEC = _orig_retry
finally:
    agentd.UserApi = _orig_user_api

# 5. Дренаж очереди user-апдейтов ------------------------------------------------

api = UserApi(str(TMP / 'sess.unit'), 1, 'hash')
check('drain_queue: пустая очередь — []', api.drain_queue() == [])
api._rt.queue.put('a')
api._rt.queue.put('b')
check('drain_queue: вычерпал всё', len(api.drain_queue()) == 2)

agentd.UserApi = FakeUserApi
try:
    CONTROL['exc'] = None
    CONTROL['authorized'] = True
    d = make_daemon(user_login=True)
    d._user_login_attempt()
    fake = d._user.user_api
    fake._queue.put('x')
    fake._queue.put('y')
    fake._queue.put('z')
    n = d._user_drain_once()
    check('демон: дренаж — вернул число', n == 3)
    check('демон: дренаж — счётчик накоплен', d._user._user_drained == 3)
    check('демон: дренаж — очередь пуста', fake._queue.empty())
    d._user.user_api = None
    check('демон: дренаж без клиента — 0', d._user_drain_once() == 0)
finally:
    agentd.UserApi = _orig_user_api

# 6. Блок user_login в agent status ----------------------------------------------

agentd.UserApi = FakeUserApi
try:
    CONTROL['exc'] = None
    CONTROL['authorized'] = True
    d = make_daemon(user_login=True)
    d._user_login_attempt()
    st = d.op_status({}).get('user_login') or {}
    check('статус: connected — блок есть, состояние верное',
          st.get('state') == 'connected')
    check('статус: user — id/имя (телефона нет)',
          st.get('user', {}).get('id') == 777 and 'phone' not in json.dumps(st))
    check('статус: drained присутствует', 'drained' in st)

    CONTROL['authorized'] = False
    d = make_daemon(user_login=True)
    d._user_login_attempt()
    st = d.op_status({}).get('user_login') or {}
    check('статус: awaiting_login — состояние видно',
          st.get('state') == 'awaiting_login')

    CONTROL['exc'] = RuntimeError('нет сети')
    d = make_daemon(user_login=True)
    d._user_login_attempt()
    st = d.op_status({}).get('user_login') or {}
    check('статус: error — текст ошибки виден',
          st.get('state') == 'error' and 'нет сети' in (st.get('error') or ''))

    d = make_daemon(user_login=False)
    check('статус: выключен — блока нет',
          'user_login' not in d.op_status({}))
finally:
    agentd.UserApi = _orig_user_api

# 7. Остановка демона закрывает user-клиент --------------------------------------

agentd.UserApi = FakeUserApi
try:
    CONTROL['exc'] = None
    CONTROL['authorized'] = True
    d = make_daemon(user_login=True)
    d._user_login_attempt()
    fake = d._user.user_api
    d.shutdown()
    check('остановка: user-клиент закрыт', fake.closed)
finally:
    agentd.UserApi = _orig_user_api

# 8. Демо: user-клиент не поднимается ---------------------------------------------

ctx.demo = True
try:
    d = make_daemon(user_login=True)
    check('демо: состояние disabled (клиент не поднимается)',
          d._user._user_state == 'disabled')
finally:
    ctx.demo = False

# 9. CLI-гейт: один владелец session-файла ----------------------------------------

_orig_call = agentd.client_call
config.data['user_login_enabled'] = False
check('гейт: user_login выключен — файл свободен',
      _user_session_busy_error(ctx) is None)
config.data['user_login_enabled'] = True
try:
    def _dead_call(config_, op, params=None, timeout=15.0):
        raise agentd.SessionNotRunning('нет')

    def _live_call(config_, op, params=None, timeout=15.0):
        return {'pid': 1}

    agentd.client_call = _dead_call
    check('гейт: демон не запущен — файл свободен',
          _user_session_busy_error(ctx) is None)
    agentd.client_call = _live_call
    err = _user_session_busy_error(ctx)
    check('гейт: демон жив с user_login — отказ с инструкцией',
          bool(err) and 'agent stop' in err)
finally:
    agentd.client_call = _orig_call
    config.data['user_login_enabled'] = False

# 9b. REPL-гард user-режима (п182; п185.1 — маршрутизация через
# демона): демон-владелец user.session — предупреждение о гонке
# записей на выходе (database is locked) при любом НЕ-connect
# состоянии (файл демоном уже открыт); connected — REPL сессию не
# открывает (DaemonUserApi): предупреждения нет; демо-режим сессии
# не касается — предупреждения нет
config.data['user_login_enabled'] = True
try:
    agentd.client_call = _dead_call
    check('REPL-гард: демон не запущен — предупреждения нет',
          _user_session_conflict_warning(ctx) is None)

    def _live_state_call(state):
        def fake(config_, op, params=None, timeout=15.0):
            return {'pid': 1,
                    'user_login': {'enabled': True, 'state': state}}
        return fake

    for _state in ('error', 'connecting', 'awaiting_login'):
        agentd.client_call = _live_state_call(_state)
        warn = _user_session_conflict_warning(ctx)
        check(f'REPL-гард: демон жив, user "{_state}" — warning '
              'с инструкцией',
              bool(warn) and 'agent stop' in warn
              and 'database is locked' in warn)
    agentd.client_call = _live_state_call('connected')
    check('REPL-гард (п185.1): user connected — маршрутизация через '
          ' демона, предупреждения нет',
          _user_session_conflict_warning(ctx) is None)
finally:
    agentd.client_call = _orig_call
    config.data['user_login_enabled'] = False

ctx.demo = True
try:
    config.data['user_login_enabled'] = True
    agentd.client_call = _live_call
    check('REPL-гард: демо — даже при живом демоне предупреждения нет',
          _user_session_conflict_warning(ctx) is None)
finally:
    ctx.demo = False
    agentd.client_call = _orig_call
    config.data['user_login_enabled'] = False

# 10. UserApi.login: форма 2FA-вызова (v1.48.117 — инцидент 2026-12-20) ----------
# Баг: повторный sign_in передавал code+password вместе — ветка
# `elif code:` у Telethon игнорирует пароль: повторно уходил
# SignInRequest с уже израсходованным кодом, сервер отвечал
# SESSION_PASSWORD_NEEDED — верный пароль трактовался как «неверный».
# Фикс: второй вызов — только password (CheckPasswordRequest).

from telethon import errors as _tl_errors_mod


class _FakeUserObj:
    id = 555
    first_name = 'Юзер'
    last_name = ''
    username = 'tester'
    bot = False


class _FakeSentCode:
    phone_code_hash = 'hash123'
    type = 'app'


class _FakeClientForLogin:
    """Фейк-клиент логина: записывает аргументы sign_in; первый вызов
    (с кодом) — SessionPasswordNeededError (сервер просит пароль)."""

    def __init__(self, wrong_password=False):
        self.calls = []
        self.signed_in = False
        self.wrong_password = wrong_password

    async def get_me(self):
        return _FakeUserObj() if self.signed_in else None

    async def send_code_request(self, phone):
        self.calls.append(('send_code_request', phone))
        return _FakeSentCode()

    async def sign_in(self, phone=None, code=None, password=None,
                      phone_code_hash=None):
        self.calls.append(('sign_in', phone, code, password,
                           phone_code_hash))
        if code is not None:
            raise _tl_errors_mod.SessionPasswordNeededError(request=None)
        if self.wrong_password:
            raise _tl_errors_mod.SessionPasswordNeededError(request=None)
        self.signed_in = True
        return _FakeUserObj()

    async def disconnect(self):
        pass


def _mk_login_api(fake):
    api = UserApi(str(TMP / 'sess.login'), 1, 'hash')
    api.connect = lambda: True      # без реальной сети
    api._rt.client = fake
    return api


fake = _FakeClientForLogin()
api = _mk_login_api(fake)
try:
    me = api.login('+79001234567', prompt_code=lambda sent: '49521',
                   prompt_password=lambda: 'секрет-пароль')
    check('login: возвращает пользователя', (me or {}).get('id') == 555)
except Exception as e:
    check('login: возвращает пользователя', False)
    print(f'     {type(e).__name__}: {e}')
finally:
    api.close()
sign_ins = [c for c in fake.calls if c[0] == 'sign_in']
check('login: первый sign_in — с кодом',
      len(sign_ins) >= 1 and sign_ins[0][2] == '49521')
check('login: второй sign_in — ТОЛЬКО пароль (без code) — фикс v1.48.117',
      len(sign_ins) == 2 and sign_ins[1][1] is None
      and sign_ins[1][2] is None and sign_ins[1][3] == 'секрет-пароль')

fake2 = _FakeClientForLogin()
api2 = _mk_login_api(fake2)
try:
    api2.login('+79001234567', prompt_code=lambda sent: '49521',
               prompt_password=lambda: '')
    check('login: пустой пароль — понятная ошибка', False)
except UserApiError as e:
    check('login: пустой пароль — понятная ошибка', 'не введён' in str(e))
    check('login: пустой пароль — второй sign_in не делался',
          len([c for c in fake2.calls if c[0] == 'sign_in']) == 1)
except Exception as e:
    check('login: пустой пароль — понятная ошибка', False)
    print(f'     {type(e).__name__}: {e}')
finally:
    api2.close()

fake3 = _FakeClientForLogin(wrong_password=True)
api3 = _mk_login_api(fake3)
try:
    api3.login('+79001234567', prompt_code=lambda sent: '49521',
               prompt_password=lambda: 'неверный')
    check('login: неверный пароль — «Неверный облачный пароль»', False)
except UserApiError as e:
    check('login: неверный пароль — «Неверный облачный пароль»',
          'Неверный облачный пароль' in str(e))
except Exception as e:
    check('login: неверный пароль — «Неверный облачный пароль»', False)
    print(f'     {type(e).__name__}: {e}')
finally:
    api3.close()

# 11. login/logout НЕ переключает backend; поллинг демона — всегда Bot API
# (v1.48.118 — инцидент 2026-12-20)
# Баг: user login вызывал set_backend('user') и сохранял выбор в конфиг —
# после рестарта демон строил ctx.api (UserApi) и «поллил» очередь
# user-событий: сообщения боту отсеивались как «своё эхо», апдейты токена
# копились неразобранными. Фикс: логин/логаут не трогают backend
# (переключают только явные user on/off); демон берёт Bot API через
# ctx.bot_api независимо от backend.

from tg_cli import commands as commands_mod
from tg_cli.api import MockApi as _MockApi
from tg_cli.api import TelegramApi as _TelegramApi


class _FakeUI:
    def __init__(self):
        self.msgs = []

    def success(self, t):
        self.msgs.append(str(t))

    def print(self, t):
        self.msgs.append(str(t))

    def info(self, t):
        self.msgs.append(str(t))

    def dim(self, t):
        self.msgs.append(str(t))


class _FakeLoginApi:
    """Фейк _new_user_api для проверок CLI-логина: login — успешный."""

    def __init__(self, *a, **k):
        self.closed = False

    def login(self, phone, prompt_code, prompt_password):
        return dict(CONTROL['me'])

    def close(self):
        self.closed = True


_orig_new_user_api = commands_mod._new_user_api
_orig_backend = ctx.backend
_saved_phone = config.user_phone
try:
    config.data['user_login_enabled'] = False   # session-файл свободен
    commands_mod._new_user_api = lambda c, notify=None: _FakeLoginApi()

    # Телефон через командную строку запрещён (п103 уровень 1: argv
    # виден всем процессам) — отказ с подсказкой
    ctx.backend = 'bot'
    ctx._api = None
    ui = _FakeUI()
    try:
        commands_mod.cmd_user(ctx, ['login', '+79001234567'], ui)
        check('login: телефон через argv — отказ', False)
    except CommandError as e:
        check('login: телефон через argv — отказ',
              'командную строку' in str(e))

    # Боевой логин: backend не переключается (телефон заранее сохранён:
    # prompt его спросит, argv-формы больше нет)
    config.set_user_phone('+79001234567')
    ctx.backend = 'bot'
    ctx._api = None
    ui = _FakeUI()
    commands_mod.cmd_user(ctx, ['login'], ui)
    check('login: backend не переключён (остался bot)',
          ctx.backend == 'bot'
          and config.data.get('backend') in (None, 'bot'))
    check('login: сообщение — backend не переключён',
          any('backend не переключён' in m for m in ui.msgs))
    check('login: клиент сохранён в ctx._api',
          isinstance(ctx._api, _FakeLoginApi))
    check('login: телефон сохранён (keyring, не config.json)',
          config.user_phone == '+79001234567'
          and 'user_phone' not in json.loads(
              cfg_path.read_text(encoding='utf-8')))

    # Демо-логин: backend не переключается
    ctx.demo = True
    ctx.backend = 'user'
    ui = _FakeUI()
    commands_mod.cmd_user(ctx, ['login'], ui)
    check('login демо: backend не переключён (остался user)',
          ctx.backend == 'user'
          and any('backend не переключён' in m for m in ui.msgs))
    ctx.demo = False

    # Логаут: backend не переключается (симметрия с логином)
    ctx.backend = 'user'
    ui = _FakeUI()
    commands_mod.cmd_user(ctx, ['logout'], ui)
    check('logout: backend не переключён (остался user)',
          ctx.backend == 'user')
    check('logout: сообщение — сессия удалена',
          any('сессия удалена' in m for m in ui.msgs))
finally:
    commands_mod._new_user_api = _orig_new_user_api
    ctx.backend = _orig_backend
    ctx._api = object()
    if _saved_phone is None:
        config.delete_secret('user_phone')
    else:
        config.set_user_phone(_saved_phone)

# bot_api — Bot API независимо от backend (демон его использует);
# инъекция _api не мешает: на время проверок клиент «голый»
try:
    ctx._api = None
    ctx.backend = 'bot'
    check('bot_api: backend=bot — TelegramApi',
          isinstance(ctx.bot_api, _TelegramApi))
    ctx.backend = 'user'
    check('bot_api: backend=user — всё равно TelegramApi (не UserApi)',
          isinstance(ctx.bot_api, _TelegramApi)
          and not isinstance(ctx.bot_api, UserApi))
    ctx.demo = True
    check('bot_api: демо — MockApi', isinstance(ctx.bot_api, _MockApi))
    ctx.demo = False
    # Демон при backend='user' в поллинг берёт Bot API (фикс инцидента)
    d = agentd.AgentDaemon(ctx, None, 'open')
    check('демон: backend=user — главный API TelegramApi (bot_api)',
          isinstance(d.api, _TelegramApi))
finally:
    ctx.backend = _orig_backend
    ctx._api = object()

# --- итог ------------------------------------------------------------------------

print(f'\nвсего: {TOTAL}, провалов: {len(FAILED)}')
if FAILED:
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
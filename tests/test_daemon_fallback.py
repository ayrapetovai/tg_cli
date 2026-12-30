# -*- coding: utf-8 -*-
"""Юнит-тест п185.4: политика — прозрачный фолбэк при смерти демона
в сессии REPL.

Проверяет: маппинг DaemonLostError (порт отказал → фолбэк; отказ
демона ok:false — демон жив, обычная UserApiError, фолбэк не нужен),
маркер via_daemon (третья ветка баннера), Context.fallback_from_daemon
(сброс кеша + перепроверка: демон мёртв → локальный UserApi; нет
api_id/api_hash → CommandError, кеш сброшен), execute (фолбэк +
уведомление + повтор команды один раз; фолбэк невозможен — ошибка,
повтора нет; обычные ошибки — как прежде), watch (фолбэк + поллинг
продолжается; невозможен — остановка), receiver chatting (фолбэк +
снимок ses.api обновлён; невозможен — приём остановлен), баннер
chatting (третья ветка «через демона»; локальный user / bot — без
изменений), _user_route_info (connected — строка; не подключён /
демон мёртв — None).
"""
import os
import queue
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_agentd
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.agentd_proto import SessionNotRunning
from tg_cli.commands_chatting import (_ChattingFlow, _ChattingOut,
                                      _chatting_banner, _chatting_receiver)
from tg_cli.commands_common import CommandError, _user_route_info
from tg_cli.commands_core import Command, Context, execute, registry
from tg_cli.commands_send import cmd_watch
from tg_cli.user_api import UserApi, UserApiError
from tg_cli.user_api_daemon import DaemonLostError, DaemonUserApi

_orig_client_call = agentd.client_call
_tmp = Path(tempfile.mkdtemp(prefix='tgcli_p1854_'))


class _FakeConfig:
    """Конфиг-стаб прокси (порт/auth/throttle)."""
    agent_port = 12345
    agent_auth = 'x'
    throttle = (1.5, 4.0)


class _CtxConfig:
    """Конфиг-стаб REPL-контекста (локальный путь UserApi)."""

    def __init__(self, with_creds=True):
        self.backend = 'user'
        self.path = _tmp / 'config.jsonc'
        self.user_api_id = 123 if with_creds else None
        self.user_api_hash = 'h' if with_creds else None
        self.throttle = (3.0, 10.0)
        self.user_login_enabled = True


class _Ui:
    """UI-стаб: журнал строк (tag, текст)."""

    def __init__(self):
        self.lines = []

    def _add(self, tag, text):
        self.lines.append((tag, str(text)))

    def error(self, t):
        self._add('error', t)

    def warn(self, t):
        self._add('warn', t)

    def dim(self, t):
        self._add('dim', t)

    def print(self, t):
        self._add('print', t)

    def success(self, t):
        self._add('success', t)

    def info(self, t):
        self._add('info', t)

    def has(self, tag, frag):
        return any(t == tag and frag in s for t, s in self.lines)


def _raise_snr(config, op, params=None, timeout=15.0):
    raise SessionNotRunning('агент-сессия не запущена')


def _raise_ce(config, op, params=None, timeout=15.0):
    raise CommandError('демон отказал: тест')


# 1. Маппинг DaemonLostError: порт отказал → фолбэк; ok:false — демон
#    жив (обычная UserApiError, не DaemonLostError); маркер via_daemon
assert issubclass(DaemonLostError, UserApiError)
api1 = DaemonUserApi(_FakeConfig())
try:
    agentd.client_call = _raise_snr
    for _call in (lambda: api1.send_message(1, 'x'),
                  lambda: api1.get_updates()):
        try:
            _call()
            raise AssertionError('ожидался DaemonLostError')
        except DaemonLostError as e:
            assert 'демон не запущен' in str(e), str(e)
    agentd.client_call = _raise_ce
    for _call in (lambda: api1.send_message(1, 'x'),
                  lambda: api1.get_updates()):
        try:
            _call()
            raise AssertionError('ожидался UserApiError')
        except DaemonLostError:
            raise AssertionError('ok:false — демон жив, фолбэк не нужен')
        except UserApiError as e:
            assert 'демон отказал' in str(e), str(e)
finally:
    agentd.client_call = _orig_client_call
assert DaemonUserApi.via_daemon is True
assert getattr(UserApi, 'via_daemon', False) is False
print('1. п185.4 OK: DaemonLostError — порт отказал (user_call + '
      'get_updates); ok:false — обычная UserApiError; via_daemon — '
      'маркер прокси')

# 2. Context.fallback_from_daemon: сброс кеша + перепроверка живости;
#    демон мёртв → локальный UserApi; нет api_id/api_hash → CommandError
ctx2 = Context(_CtxConfig())
ctx2._api = DaemonUserApi(_FakeConfig())      # кеш — маршрутизация была
try:
    agentd.client_call = _raise_snr           # демон мёртв: status отказал
    new_api = ctx2.fallback_from_daemon()
finally:
    agentd.client_call = _orig_client_call
assert isinstance(new_api, UserApi) and not isinstance(new_api, DaemonUserApi)
assert ctx2._api is new_api                   # кеш — новый клиент
ctx2b = Context(_CtxConfig(with_creds=False))
ctx2b._api = DaemonUserApi(_FakeConfig())
try:
    agentd.client_call = _raise_snr
    try:
        ctx2b.fallback_from_daemon()
        raise AssertionError('ожидался CommandError')
    except CommandError as e:
        assert 'api_id/api_hash' in str(e), str(e)
finally:
    agentd.client_call = _orig_client_call
assert ctx2b._api is None                      # кеш сброшен, клиент не создан
print('2. п185.4 OK: fallback_from_daemon — демон мёртв → локальный '
      'UserApi; нет api_id/api_hash → CommandError (кеш сброшен)')

# 3. execute: DaemonLostError → фолбэк + уведомление + повтор команды
#    один раз; фолбэк невозможен — ошибка, повтора нет; обычные ошибки
#    — как прежде (CommandError с usage, TelegramError, KeyboardInterrupt)
state3 = {'n': 0}


def _handler_lost(ctx, args, ui):
    state3['n'] += 1
    if state3['n'] == 1:
        raise DaemonLostError('демон не запущен')
    return 'повтор-ok'


registry.add(Command('p1854_retry', _handler_lost, 'usage p1854_retry', 'описание'))
ctx3 = Context(_CtxConfig())
ctx3._api = DaemonUserApi(_FakeConfig())
ui3 = _Ui()
try:
    agentd.client_call = _raise_snr
    res3 = execute(ctx3, ['p1854_retry'], ui3)
finally:
    agentd.client_call = _orig_client_call
assert res3 is True
assert state3['n'] == 2                        # повтор состоялся
assert isinstance(ctx3._api, UserApi)          # фолбэк: локальный клиент
assert ui3.has('warn', 'перехожу на локальный UserApi')
# фолбэк невозможен: нет api_id/api_hash — ошибка, повтор НЕ делается
state3b = {'n': 0}


def _handler_lost2(ctx, args, ui):
    state3b['n'] += 1
    raise DaemonLostError('демон не запущен')


registry.add(Command('p1854_nofb', _handler_lost2, 'u', 'd'))
ctx3b = Context(_CtxConfig(with_creds=False))
ctx3b._api = DaemonUserApi(_FakeConfig())
ui3b = _Ui()
try:
    agentd.client_call = _raise_snr
    res3b = execute(ctx3b, ['p1854_nofb'], ui3b)
finally:
    agentd.client_call = _orig_client_call
assert res3b is True
assert state3b['n'] == 1                       # без повтора
assert ui3b.has('error', 'локальный фолбэк недоступен')
# обычные ошибки — поведение как прежде
def _handler_ce(ctx, args, ui):
    raise CommandError('тест-ошибка')


registry.add(Command('p1854_ce', _handler_ce, 'usage p1854_ce', 'd'))
ui3c = _Ui()
ctx3c = Context(_CtxConfig())
execute(ctx3c, ['p1854_ce'], ui3c)
assert ui3c.has('error', 'тест-ошибка')
assert ui3c.has('dim', 'usage p1854_ce')
print('3. п185.4 OK: execute — фолбэк + повтор один раз + уведомление; '
      'фолбэк невозможен — ошибка без повтора; обычные ошибки — как прежде')

# 4. watch: DaemonLostError → фолбэк + поллинг продолжается; невозможен
#    — остановка с ошибкой


class _ApiW1:
    """Первый вызов get_updates — демон умер."""

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None):
        raise DaemonLostError('демон не запущен')


class _ApiW2:
    """Второй api (после фолбэка): выход из лупа KeyboardInterrupt."""

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None):
        raise KeyboardInterrupt


class _CtxW:
    """Стаб контекста watch: фейковый api + переключатель фолбэка
    (п185.5: cmd_watch маршрутизирует поллинг через _bot_events_get —
    user-режим: прямой api.get_updates без демона)."""
    demo = False
    backend = 'user'

    def __init__(self, fallback_ok=True):
        self.config = SimpleNamespace(
            last_offset=7, set_last_offset=lambda o: None)
        self.api = _ApiW1()
        self.fallbacks = 0
        self._fallback_ok = fallback_ok

    def fallback_from_daemon(self):
        self.fallbacks += 1
        if not self._fallback_ok:
            raise CommandError('нет api_id/api_hash')
        self.api = _ApiW2()


ctx4 = _CtxW()
ui4 = _Ui()
cmd_watch(ctx4, [], ui4)
assert ctx4.fallbacks == 1
assert ui4.has('warn', 'перехожу на локальный UserApi')
ctx4b = _CtxW(fallback_ok=False)
ui4b = _Ui()
cmd_watch(ctx4b, [], ui4b)
assert ctx4b.fallbacks == 1
assert ui4b.has('warn', 'перехожу на локальный UserApi')
assert ui4b.has('error', 'watch остановлен')
print('4. п185.4 OK: watch — фолбэк + поллинг продолжается; фолбэк '
      'невозможен — остановка с ошибкой')

# 5. receiver chatting: DaemonLostError → фолбэк + снимок ses.api
#    обновлён (приём продолжается); невозможен — приём остановлен


class _ApiR1:
    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None):
        raise DaemonLostError('демон не запущен')


class _ApiR2:
    """После фолбэка: стоп + пусто (завершение приёма)."""

    def __init__(self, flow):
        self.flow = flow

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None):
        self.flow.stop.set()
        return []


class _CtxR:
    # п185.5: receiver маршрутизирует поллинг через _bot_events_get
    # (user-режим — прямой api.get_updates без демона)
    demo = False
    backend = 'user'

    def __init__(self, flow):
        self.api = _ApiR1()
        self.calls = 0
        self._flow = flow

    def fallback_from_daemon(self):
        self.calls += 1
        self.api = _ApiR2(self._flow)


flow5 = _ChattingFlow(100, 1)
ctxR = _CtxR(flow5)
sesR = SimpleNamespace(api=ctxR.api, ui=None, chat=42, my_id=99, ctx=ctxR)
outR = _ChattingOut()
_chatting_receiver(sesR, flow5, outR)
assert ctxR.calls == 1                          # фолбэк состоялся
assert sesR.api is ctxR.api                     # снимок обновлён
assert flow5.stop.is_set()
lines5 = []
while True:
    try:
        lines5.append(flow5.pending.get_nowait())
    except queue.Empty:
        break
assert any('перехожу на локальный UserApi' in ln for ln in lines5)
# фолбэк невозможен — приём остановлен


class _CtxRF:
    demo = False
    backend = 'user'
    api = _ApiR1()

    def fallback_from_daemon(self):
        raise CommandError('нет api_id/api_hash')


flow6 = _ChattingFlow(100, 1)
sesR2 = SimpleNamespace(api=_ApiR1(), ui=None, chat=42, my_id=99,
                        ctx=_CtxRF())
outR2 = _ChattingOut()
_chatting_receiver(sesR2, flow6, outR2)
assert flow6.stop.is_set()
lines6 = []
while True:
    try:
        lines6.append(flow6.pending.get_nowait())
    except queue.Empty:
        break
assert any('приём остановлен' in ln for ln in lines6)
print('5. п185.4 OK: receiver — фолбэк + снимок ses.api обновлён '
      '(приём продолжается); невозможен — приём остановлен')

# 6. Баннер chatting: третья ветка — через демона (via_daemon);
#    локальный user (read_notify) и bot — без изменений


class _ApiBD:
    via_daemon = True


class _ApiBL:
    read_notify = None


ui6 = _Ui()
_chatting_banner(_ApiBD(), ui6, 42, 'Чат')
assert ui6.has('dim', 'через демона')
assert not ui6.has('dim', 'Bot API не передаёт')
ui6b = _Ui()
_chatting_banner(_ApiBL(), ui6b, 42, '')
assert ui6b.has('dim', '(MTProto)')
assert not ui6b.has('dim', 'Bot API не передаёт')
ui6c = _Ui()
_chatting_banner(object(), ui6c, 42, '')
assert ui6c.has('dim', 'Bot API не передаёт')
print('6. п185.4 OK: баннер — третья ветка «через демона» (via_daemon); '
      'локальный user / bot — без изменений')

# 7. _user_route_info: connected — строка маршрутизации; не подключён /
#    демон мёртв — None (конфликт — _user_session_conflict_warning)


class _CfgG:
    user_login_enabled = True


ctxG = SimpleNamespace(demo=False, config=_CfgG())
try:
    agentd.client_call = lambda config, op, params=None, timeout=15.0: \
        {'user_login': {'state': 'connected'}}
    info7 = _user_route_info(ctxG)
    assert info7 and 'маршрутизация через демона' in info7
    agentd.client_call = lambda config, op, params=None, timeout=15.0: \
        {'user_login': {'state': 'awaiting_login'}}
    assert _user_route_info(ctxG) is None
    agentd.client_call = _raise_snr
    assert _user_route_info(ctxG) is None
finally:
    agentd.client_call = _orig_client_call
print('7. п185.4 OK: _user_route_info — connected → строка; '
      'awaiting_login / демон мёртв → None')

print('п185.4 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

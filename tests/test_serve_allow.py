# -*- coding: utf-8 -*-
"""Юнит-тесты гейта белого списка agent serve (п126).

Решение владельца (2026-12-26): заданного owner_id в конфиге
достаточно для запуска демона — фолбэк: ни списка, ни --open, но
owner_id задан → белый список = только владелец. Приоритет:
--allow (CLI) > agent_allow (конфиг) > owner_id (фолбэк). --open
совместим с owner_id (конфликт только у --open со списком).

Демон не запускается (герметично: без сокетов и сети): AgentDaemon,
client_call и spawn_detached — стабы; токен — MemoryStore.

Запуск: python test_serve_allow.py (cwd не важен).
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ['TG_CLI_SECRETS_MEMORY'] = '1'

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd, secrets_store  # noqa: E402
from tg_cli.commands import CommandError, Context, _agent_serve  # noqa: E402
from tg_cli.config import Config  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_serve_allow'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0
_N = [0]


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


OWNER = '777'


class _FakeDaemon:
    """Стаб демона: аргументы конструктора — в last, run() — no-op."""
    last = None

    def __init__(self, ctx, filt_allow, mode, **kw):
        self.filt_allow = filt_allow
        self.mode = mode
        _FakeDaemon.last = self

    def run(self):
        pass


class _FakeProc:
    """Стаб detached-процесса: жив (poll — None)."""
    pid = 999

    def poll(self):
        return None


class _UI:
    def success(self, t):
        pass

    def warn(self, t):
        pass

    def error(self, t):
        pass

    def print(self, t):
        pass

    def info(self, t):
        pass

    def dim(self, t):
        pass


def make_cfg(owner=None, allow=None):
    _N[0] += 1
    p = TMP / f'cfg_{_N[0]}.json'
    data = {'token': 'x'}
    if owner is not None:
        data['owner_id'] = owner
    if allow is not None:
        data['agent_allow'] = allow
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Config(str(p))


_orig_daemon = agentd.AgentDaemon
_orig_call = agentd.client_call
_orig_spawn = agentd.spawn_detached


def dead_call(cfg, op, params=None, **kw):
    """Стаб «демон мёртв»: явный отказ порта."""
    raise agentd.SessionNotRunning('порт отказал')


def run_serve(args, cfg, call=dead_call):
    """_agent_serve со стабами; (filt_allow, mode) последнего демона."""
    agentd.AgentDaemon = _FakeDaemon
    agentd.client_call = call
    _FakeDaemon.last = None
    try:
        _agent_serve(Context(cfg), args, _UI())
        d = _FakeDaemon.last
        return (d.filt_allow, d.mode) if d else None
    finally:
        agentd.AgentDaemon = _orig_daemon
        agentd.client_call = _orig_call


# 1. Фолбэк: только owner_id — запуск без --allow/--open/agent_allow
filt, mode = run_serve([], make_cfg(owner=OWNER))
check('serve: owner_id — фолбэк (список = владелец)',
      filt == {OWNER} and mode == 'allow')

# 2. --allow перекрывает owner_id (приоритет CLI)
filt, mode = run_serve(['--allow', '111,222'], make_cfg(owner=OWNER))
check('serve: --allow приоритетнее owner_id',
      filt == {'111', '222'} and mode == 'allow')

# 3. agent_allow приоритетнее owner_id
filt, mode = run_serve([], make_cfg(owner=OWNER, allow=['111']))
check('serve: agent_allow приоритетнее owner_id',
      filt == {'111'} and mode == 'allow')

# 4. Ничего не задано (owner_id нет/пуст) — ошибка с упоминанием
#    owner_id (fail-closed не сломан)
for owner in (None, ''):
    try:
        run_serve([], make_cfg(owner=owner))
        check(f'serve: owner_id={owner!r} — отказ', False)
    except CommandError as e:
        check(f'serve: owner_id={owner!r} — отказ',
              'Белый список не задан' in str(e) and 'owner_id' in str(e))

# 5. --open совместим с owner_id (для всех, без фильтра)
filt, mode = run_serve(['--open'], make_cfg(owner=OWNER))
check('serve: --open + owner_id — режим open, без фильтра',
      filt is None and mode == 'open')

# 6. --open со списком — по-прежнему конфликт (страж существующего)
try:
    run_serve(['--open', '--allow', '111'], make_cfg(owner=OWNER))
    check('serve: --open + список — конфликт', False)
except CommandError as e:
    check('serve: --open + список — конфликт', 'несовместим' in str(e))

# 7. Квитанция detached: allow отражает фолбэк (список = владелец)
_CALLS = []


def scripted_call(cfg, op, params=None, **kw):
    """Стаб: первый вызов (живость) — порт отказал; далее — ответ."""
    _CALLS.append(op)
    if len(_CALLS) == 1:
        raise agentd.SessionNotRunning('порт отказал')
    return {'pid': 42}


agentd.AgentDaemon = _FakeDaemon
agentd.client_call = scripted_call
agentd.spawn_detached = lambda serve_args, ctx: _FakeProc()
try:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _agent_serve(Context(make_cfg(owner=OWNER)),
                     ['--detach'], _UI())
    receipt = json.loads(buf.getvalue())
finally:
    agentd.AgentDaemon = _orig_daemon
    agentd.client_call = _orig_call
    agentd.spawn_detached = _orig_spawn
check('serve --detach: квитанция allow = [owner_id] (фолбэк)',
      receipt.get('ok') is True and receipt.get('serving') is True
      and receipt.get('allow') == [OWNER]
      and receipt.get('owner_id') == OWNER)

# ---- сводка -----------------------------------------------------------------

print()
if FAILED:
    print(f'FAIL: {len(FAILED)} из {TOTAL}')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print(f'OK: {TOTAL}/{TOTAL}')

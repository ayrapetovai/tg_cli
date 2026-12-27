# -*- coding: utf-8 -*-
"""Юнит-тесты п19: белый список на лету (whitelist-add/del).

Проверяет: Config.whitelist_add/del (запись в agent_allow, no-op дубля,
ошибка del чужого id, сохранение); op_whitelist демона (add/del в
filt_allow памяти, no-op, ошибка чужого id, отказ в режимах chat/open);
CLI-команды (_agent_whitelist: конфиг + демон, демон не запущен —
только конфиг, отказ демона — конфиг записан, честное сообщение);
статус показывает память демона; семантика «только авторы» (чат-записи
двери не открывают: автор вне списка отбрасывается, даже если его чат
в списке; автор в списке проходит из любого чата — решение владельца
2026-12-19).

Запуск: python test_whitelist.py (cwd не важен).
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): MemoryStore вместо keyring
# ОС — тесты не трогают настоящее хранилище (run_all.py ставит то же)
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_whitelist_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


ADMIN_ID = '777'


def make_cfg(allow=None, **extra):
    p = TMP / f'cfg_{abs(hash(json.dumps(extra) + str(allow)))}.json'
    data = {'token': 'x', 'owner_id': ADMIN_ID}
    if allow is not None:
        data['agent_allow'] = allow
    data.update(extra)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Config(p)


# 1. Config.whitelist_add / whitelist_del
cfg = make_cfg(allow=['111'])
ok, lst = cfg.whitelist_add('222')
check('config add: новый id — записан', ok and '222' in lst)
check('config add: сохранён в файле', '222' in cfg.agent_allow)
ok, lst = cfg.whitelist_add('222')
check('config add: дубль — no-op (конфиг не переписан)', not ok)
ok, lst = cfg.whitelist_del('111')
check('config del: существующий — удалён', ok and '111' not in lst)
ok, lst = cfg.whitelist_del('999')
check('config del: чужой id — False', not ok)

# 2. op_whitelist демона
class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


def make_daemon(allow=None, mode='allow'):
    cfg = make_cfg(allow=allow)
    return agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                              set(allow or []), mode)


d = make_daemon(allow=['111'])
r = d.op_whitelist({'action': 'add', 'id': '222'})
check('демон add: в памяти, статус-снимок',
      r['ok'] and '222' in d._run.filt_allow and '222' in r['allow'])
r = d.op_whitelist({'action': 'add', 'id': '222'})
check('демон add: дубль — noop', r.get('noop') is True)
r = d.op_whitelist({'action': 'del', 'id': '111'})
check('демон del: удалён из памяти',
      r['ok'] and '111' not in d._run.filt_allow)
try:
    d.op_whitelist({'action': 'del', 'id': '999'})
    check('демон del: чужой id — ошибка', False)
except CommandError as e:
    check('демон del: чужой id — ошибка', 'не в списке' in str(e))
try:
    d.op_whitelist({'action': 'x', 'id': '1'})
    check('демон: неверный action — ошибка', False)
except CommandError:
    check('демон: неверный action — ошибка', True)

# Режим open — список не используется
d_open = make_daemon(mode='open')
try:
    d_open.op_whitelist({'action': 'add', 'id': '222'})
    check('демон open: отказ', False)
except CommandError:
    check('демон open: отказ', True)

# 3. Сообщение проходит после whitelist-add (без рестарта)
# Демон с allow=['111']; автор 222 не в списке → отбрасывается;
# после add — проходит.
import threading


class FakeUpdAPI:
    """API с апдейтами: getUpdates возвращает заданные updates."""

    def __init__(self, updates):
        self.updates = list(updates)

    def get_updates(self, offset=None, timeout=None, allowed_updates=None):
        return self.updates

    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def get_me(self):
        return {'id': 1, 'username': 'bot'}


def upd(author_id, text='hello', chat_id='100'):
    return {'update_id': 1, 'message': {
        'message_id': 10, 'date': 0, 'chat': {'id': int(chat_id),
                                              'type': 'private'},
        'from': {'id': int(author_id), 'first_name': 'A'},
        'text': text}}


d2 = make_daemon(allow=['111'])
d2.api = FakeUpdAPI([upd('222')])
# обходим приватный цикл: вызываем внутреннюю обработку напрямую
d2._process_updates([upd('222')])
check('фильтр: автор вне списка — сообщение отброшено',
      len(d2._inbox.inbox) == 0 and '222' in d2._guards.strangers)
d2.op_whitelist({'action': 'add', 'id': '222'})
d2._process_updates([upd('222')])
check('фильтр: после whitelist-add сообщение прошло',
      len(d2._inbox.inbox) == 1 and d2._inbox.inbox[0]['author_id'] == '222')
d2.op_whitelist({'action': 'del', 'id': '222'})
d2._process_updates([upd('222')])
check('фильтр: после whitelist-del сообщение отброшено',
      len(d2._inbox.inbox) == 1)

# 3b. Семантика «только авторы» (решение владельца 2026-12-19):
# чат-записи двери не открывают — автор вне списка отбрасывается,
# даже если его чат в allow; автор в списке проходит из любого чата.
def upd_group(author_id, chat_id='-100555', text='привет'):
    return {'update_id': 2, 'message': {
        'message_id': 11, 'date': 0,
        'chat': {'id': int(chat_id), 'type': 'supergroup'},
        'from': {'id': int(author_id), 'first_name': 'B'},
        'text': text}}


d9 = make_daemon(allow=['-100555', '333'])
d9._process_updates([upd_group('444')])
check('авторы: чат-запись двери не открывает (автор отброшен)',
      len(d9._inbox.inbox) == 0 and '444' in d9._guards.strangers)
d9._process_updates([upd_group('333')])
check('авторы: автор в списке проходит из любого чата',
      len(d9._inbox.inbox) == 1 and d9._inbox.inbox[0]['author_id'] == '333')
check('ID записи — строки (числа Telegram приводятся на границе)',
      isinstance(d9._inbox.inbox[0]['chat_id'], str)
      and isinstance(d9._inbox.inbox[0]['author_id'], str))

# 4. Статус: filt_allow из памяти (после add — новый id виден)
d3 = make_daemon(allow=['111'])
d3.op_whitelist({'action': 'add', 'id': '333'})
st = d3.op_status({})
check('статус: allow из памяти демона (после add)',
      '333' in st.get('allow', []))

# 5. CLI _agent_whitelist: конфиг + демон
from tg_cli import commands as cmd_mod


class FakeClientCall:
    """Подменяет agentd.client_call:writes к демон-оп."""

    def __init__(self, daemon=None, raise_exc=None):
        self.daemon = daemon
        self.raise_exc = raise_exc
        self.calls = []

    def __call__(self, config, op, params=None, timeout=15.0):
        self.calls.append((op, params))
        if self.raise_exc:
            raise self.raise_exc
        if self.daemon is None:
            raise agentd.SessionNotRunning()
        fn = getattr(self.daemon, 'op_' + op)
        return fn(params or {})


# add при живом демоне: конфиг + память
cfg5 = make_cfg(allow=['111'])
d5 = make_daemon(allow=['111'])
orig_call = agentd.client_call
agentd.client_call = FakeClientCall(daemon=d5)
try:
    ctx = SimpleNamespace(config=cfg5, api=FakeAPI())
    out = []
    cmd_mod._agent_out = lambda x: out.append(x)
    cmd_mod._agent_whitelist(ctx, ['444'], None, 'add')
    check('CLI add: конфиг обновлён', '444' in cfg5.agent_allow)
    check('CLI add: демон обновил память', '444' in d5._run.filt_allow)
    check('CLI add: квитанция ok', out and out[0]['ok']
          and out[0]['daemon'] is True)
finally:
    agentd.client_call = orig_call

# add при мёртвом демоне: только конфиг
cfg6 = make_cfg(allow=['111'])
agentd.client_call = FakeClientCall(daemon=None)
try:
    ctx = SimpleNamespace(config=cfg6, api=FakeAPI())
    out = []
    cmd_mod._agent_out = lambda x: out.append(x)
    cmd_mod._agent_whitelist(ctx, ['555'], None, 'add')
    check('CLI add (демон мёртв): конфиг обновлён',
          '555' in cfg6.agent_allow)
    check('CLI add (демон мёртв): квитанция daemon=False',
          out and out[0]['daemon'] is False)
finally:
    agentd.client_call = orig_call

# del при живом демоне: из обоих
cfg7 = make_cfg(allow=['111', '222'])
d7 = make_daemon(allow=['111', '222'])
agentd.client_call = FakeClientCall(daemon=d7)
try:
    ctx = SimpleNamespace(config=cfg7, api=FakeAPI())
    out = []
    cmd_mod._agent_out = lambda x: out.append(x)
    cmd_mod._agent_whitelist(ctx, ['222'], None, 'del')
    check('CLI del: конфиг обновлён', '222' not in cfg7.agent_allow)
    check('CLI del: демон обновил память', '222' not in d7._run.filt_allow)
finally:
    agentd.client_call = orig_call

# del чужого id — ошибка (конфиг не тронут)
cfg8 = make_cfg(allow=['111'])
d8 = make_daemon(allow=['111'])
agentd.client_call = FakeClientCall(daemon=d8)
try:
    ctx = SimpleNamespace(config=cfg8, api=FakeAPI())
    cmd_mod._agent_whitelist(ctx, ['999'], None, 'del')
    check('CLI del чужого id — ошибка', False)
except CommandError as e:
    check('CLI del чужого id — ошибка', 'не в списке' in str(e))
finally:
    agentd.client_call = orig_call

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
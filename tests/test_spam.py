# -*- coding: utf-8 -*-
"""Юнит-тесты п20: лимит спама — spam_max_per_min.

Проверяет: свойство Config (дефолт 60, мусор — дефолт, ≤0 — выключен);
демон _process_updates (сообщения в пределах лимита проходят; сверх —
отбрасываются со счётчиком spam_drops; скользящее окно 60 с — старые
метки истечения пропускают; админам не применяется; незнакомцы лимит
не тратят (отфильтрованы раньше), а временно разрешённые тратят;
лимит выключен — всё проходит; авторы независимы; отброшенные не
падают в inbox и не увеличивают received); статус (spam_drops).

Запуск: python test_spam.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_spam_unit'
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
_n = 0


def make_cfg(allow=None, **extra):
    global _n
    _n += 1
    p = TMP / f'cfg_{_n}.json'
    data = {'token': 'x', 'owner_id': ADMIN_ID}
    if allow is not None:
        data['agent_allow'] = allow
    data.update(extra)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Config(p)


class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


def make_daemon(cfg, allow):
    return agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                              set(allow or []), 'allow')


def upd(author_id, text='hello', chat_id='100', n=0):
    return {'update_id': n + 1, 'message': {
        'message_id': 10, 'date': 0, 'chat': {'id': int(chat_id),
                                              'type': 'private'},
        'from': {'id': int(author_id), 'first_name': 'A'},
        'text': text}}


# 1. Config.spam_max_per_min
cfg = make_cfg()
check('config: дефолт — 60', cfg.spam_max_per_min == 60)
cfg = make_cfg(spam_max_per_min=5)
check('config: значение — 5', cfg.spam_max_per_min == 5)
cfg = make_cfg(spam_max_per_min=0)
check('config: 0 — выключен (None)', cfg.spam_max_per_min is None)
cfg = make_cfg(spam_max_per_min=-3)
check('config: отрицательный — выключен (None)',
      cfg.spam_max_per_min is None)
cfg = make_cfg(spam_max_per_min='мусор')
check('config: мусор — дефолт 60', cfg.spam_max_per_min == 60)

# 2. Демон: лимит по автору
cfg2 = make_cfg(allow=['111'], spam_max_per_min=3)
d2 = make_daemon(cfg2, ['111'])
for i in range(3):
    d2._process_updates([upd('111', n=i)])
check('демон: в пределах лимита — сообщения прошли', len(d2._inbox.inbox) == 3
      and d2._inbox.received == 3)
d2._process_updates([upd('111', n=3)])
check('демон: сверх лимита — сообщение отброшено', len(d2._inbox.inbox) == 3
      and d2._inbox.received == 3)
check('демон: счётчик spam_drops', d2._guards.spam_drops.get('111') == 1)
d2._process_updates([upd('111', n=4)])
check('демон: окно полное — продолжает отбрасывать',
      len(d2._inbox.inbox) == 3 and d2._guards.spam_drops.get('111') == 2)

# 3. Окно: скользящие 60 с — старые метки истечения пропускают
cfg3 = make_cfg(allow=['111'], spam_max_per_min=2)
d3 = make_daemon(cfg3, ['111'])
d3._process_updates([upd('111', n=0)])
d3._process_updates([upd('111', n=1)])
d3._process_updates([upd('111', n=2)])   # отброшено (окно 2/2)
check('демон: окно — третий отброшен', len(d3._inbox.inbox) == 2
      and d3._guards.spam_drops.get('111') == 1)
win = d3._guards.spam_windows['111']
win[0] -= 61   # старая метка — вне окна 60 с
d3._process_updates([upd('111', n=3)])
check('демон: окно — после истечения метки сообщение прошло',
      len(d3._inbox.inbox) == 3 and len(win) == 2)

# 4. Админам лимит не применяется (сообщения владельца — не спам)
cfg4 = make_cfg(allow=[ADMIN_ID], spam_max_per_min=2)
d4 = make_daemon(cfg4, [ADMIN_ID])
for i in range(6):
    d4._process_updates([upd(ADMIN_ID, n=i)])
check('демон: админ — не ограничен', len(d4._inbox.inbox) == 6
      and not d4._guards.spam_drops and not d4._guards.spam_windows)

# 5. Незнакомец лимит не тратит (отфильтрован ДО лимита)
cfg5 = make_cfg(allow=['111'], spam_max_per_min=2)
d5 = make_daemon(cfg5, ['111'])
for i in range(5):
    d5._process_updates([upd('999', n=i)])
check('демон: незнакомец — лимит не тратится',
      not d5._guards.spam_drops and '999' not in d5._guards.spam_windows
      and '999' in d5._guards.strangers and len(d5._inbox.inbox) == 0)
d5.op_whitelist({'action': 'add', 'id': '999'})
d5._process_updates([upd('999', n=10)])
check('демон: после разрешения автор тратит лимит обычно',
      len(d5._inbox.inbox) == 1 and d5._guards.spam_windows.get('999') is not None)

# 6. Временно разрешённый незнакомец (stranger_ok) подчиняется лимиту
cfg6 = make_cfg(allow=['111'], spam_max_per_min=2)
d6 = make_daemon(cfg6, ['111'])
d6.op_allow_stranger({'author': '888'})
for i in range(3):
    d6._process_updates([upd('888', n=i)])
check('демон: stranger_ok — подчиняется лимиту',
      len(d6._inbox.inbox) == 2 and d6._guards.spam_drops.get('888') == 1)

# 7. Лимит выключен (0) — всё проходит
cfg7 = make_cfg(allow=['111'], spam_max_per_min=0)
d7 = make_daemon(cfg7, ['111'])
for i in range(10):
    d7._process_updates([upd('111', n=i)])
check('демон: лимит выключен — все прошли', len(d7._inbox.inbox) == 10
      and not d7._guards.spam_drops)

# 8. Авторы независимы (свои окна и счётчики)
cfg8 = make_cfg(allow=['111', '222'], spam_max_per_min=2)
d8 = make_daemon(cfg8, ['111', '222'])
for i in range(2):
    d8._process_updates([upd('222', n=i + 10)])
for i in range(3):
    d8._process_updates([upd('111', n=i)])
check('демон: авторы — независимые окна', len(d8._inbox.inbox) == 4
      and d8._guards.spam_drops == {'111': 1})

# 9. Статус: spam_drops виден; без отброшенных поля нет
st6 = d6.op_status({})
check('статус: spam_drops виден', st6.get('spam_drops') == {'888': 1})
d9 = make_daemon(make_cfg(allow=['111'], spam_max_per_min=5), ['111'])
d9._process_updates([upd('111', n=0)])
st9 = d9.op_status({})
check('статус: без отброшенных — поля нет', 'spam_drops' not in st9)

print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ ({TOTAL})')

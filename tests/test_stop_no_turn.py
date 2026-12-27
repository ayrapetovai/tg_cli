# -*- coding: utf-8 -*-
"""Юнит-тесты п157 (PROPOSALS.md): сообщение со стоп-словом НЕ
заводит ход харнеса (решение владельца 2026-12-27, вариант A):
/stop пишется в inbox (аудит) и историю чата, но модель не
вызывается — /stop это тишина, квитанцию доставляет прерванный
ход. Инцидент-прародитель (личка админа 2026-12-27): серия
/stop'ов — каждый гасил текущий ход И заводил новый на самом
/stop (модель отвечала на стоп-слово, тратя контекст); после
п157 стоп-слово — только прерывание.

Проверяет: админ /stop в личном чате — inbox (аудит) есть,
очередь харнеса пуста, флаг poll/wait поднят, chat_history
записан; контрольное обычное сообщение — очередь заполняется;
/stop во время активного хода ЧАТА — событие прерывания ставится,
повторный ход не заводится (очередь и steer inbox пусты);
/stop не-админа в личном чате — ход не заводится, soft-флаг не
поднят (решение 2026-12-22); edited_message со стоп-словом — то
же исключение; стоп-слово с текстом и в ином регистре — тоже.

Стабы: FakeAPI, конфиг-файлы (прецедент test_harness_send_approval).
Запуск: python test_stop_no_turn.py (cwd не важен)."""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_stop_noturn_unit'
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
USER_ID = '888'
CFG_N = [0]


class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


def make_daemon():
    """Голый демон с включённым харнесом (прецедент
    test_harness_send_approval): каждый — свой подкаталог (runtime.db,
    chat_history.db, harness.session рядом с конфигом)."""
    CFG_N[0] += 1
    d = TMP / f'cfg{CFG_N[0]}'
    d.mkdir(parents=True, exist_ok=True)
    p = d / 'cfg.json'
    data = {'token': 'x', 'owner_id': ADMIN_ID,
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                        'merge_window': 0}}
    p.write_text(json.dumps(data, ensure_ascii=False),
                 encoding='utf-8')
    api = FakeAPI()
    ctx = SimpleNamespace(config=Config(p), api=api)
    # белый список: админ + обычный пользователь (п142: конфиг-only)
    return agentd.AgentDaemon(ctx, {ADMIN_ID, USER_ID}, 'allow'), d


def upd(uid, author_id, text=None, chat_id=None, kind='message'):
    m = {'message_id': uid, 'date': 1700000000 + uid,
         'chat': {'id': chat_id or author_id, 'type': 'private',
                  'first_name': 'Юзер'},
         'from': {'id': author_id, 'first_name': 'Юзер'}}
    if text is not None:
        m['text'] = text
    return {'update_id': uid, kind: m}


def hist_rows(ddir):
    """Записи chat_history (SQLite-аудит рядом с конфигом)."""
    con = sqlite3.connect(
        f'file:{ddir / "chat_history.db"}?mode=ro', uri=True)
    n = con.execute('SELECT COUNT(*) FROM chat_history').fetchone()[0]
    con.close()
    return n


# 1. Админ /stop в личном чате: inbox (аудит) есть, ход НЕ заводится,
# флаг poll/wait поднят, история чата записана
d, ddir = make_daemon()
d._process_updates([upd(1, ADMIN_ID, '/stop')])
check('stop: inbox запись — есть (аудит)',
      len(d._inbox.inbox) == 1 and d._inbox.received == 1)
check('stop: очередь харнеса пуста — ход не заведён',
      d._turn._harness_q.qsize() == 0)
check('stop: флаг poll/wait поднят', d._ui.interrupt is True)
check('stop: история чата — запись есть (аудит)', hist_rows(ddir) == 1)

# 2. Контроль: обычное сообщение — ход заводится как раньше
d, ddir = make_daemon()
d._process_updates([upd(2, ADMIN_ID, 'сделай')])
check('контроль: обычное сообщение — очередь харнеса',
      d._turn._harness_q.qsize() == 1)

# 3. /stop во время активного хода ЧАТА: жёсткое прерывание работает
# (событие), повторный ход на самом /stop НЕ заводится
d, ddir = make_daemon()
d._turn._harness_turn_chat = ADMIN_ID   # чат активного хода
d._process_updates([upd(3, ADMIN_ID, '/stop')])
check('активный ход: событие прерывания установлено',
      d._turn._harness_stop.is_set())
check('активный ход: очередь пуста — повторный ход не заведён',
      d._turn._harness_q.qsize() == 0)
check('активный ход: steer inbox пуст',
      not d._turn._harness_steer.get(ADMIN_ID))

# 4. /stop не-админа в личном чате: ход не заводится; soft-флаг не
# поднят (решение владельца 2026-12-22), inbox (аудит) есть
d, ddir = make_daemon()
d._process_updates([upd(4, USER_ID, '/stop')])
check('пользователь: очередь пуста — ход не заведён',
      d._turn._harness_q.qsize() == 0)
check('пользователь: inbox запись — есть (аудит)',
      len(d._inbox.inbox) == 1)
check('пользователь: soft-флаг не поднят', d._ui.interrupt is False)

# 5. edited_message со стоп-словом: то же исключение (правка —
# триггер наравне с новым сообщением)
d, ddir = make_daemon()
d._process_updates(
    [upd(5, ADMIN_ID, '/stop', kind='edited_message')])
check('правка: очередь пуста — ход не заведён',
      d._turn._harness_q.qsize() == 0)
check('правка: inbox запись — есть (аудит)',
      len(d._inbox.inbox) == 1)

# 6. Стоп-слово с текстом и в ином регистре — всё равно стоп-слово
d, ddir = make_daemon()
d._process_updates([upd(6, ADMIN_ID, '/STOP отмени всё')])
check('регистр/текст: /STOP с текстом — ход не заведён',
      d._turn._harness_q.qsize() == 0)

if FAILED:
    print(f'\nПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

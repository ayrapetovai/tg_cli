# -*- coding: utf-8 -*-
"""Юнит-тесты потолка очереди харнеса (п52, решение владельца
2026-12-26): harness_queue_max (дефолт 10, 0 — не ограничен),
переполнение — отбрасывание НОВОГО сообщения (порядок сообщений
чата важен), счётчик harness_dropped (agent status), аудит-строка
журнала, уведомление в чат происхождения (best-effort, прецедент
_report_restart). Ре-енqueue окна объединения (_merge_burst)
потолком не ограничен — путь кода не тронут; steer-inbox — без
изменения (решение владельца 2026-12-26: оставить как есть —
ограничен спам-лимитом, автором и одним ходом).

Запуск: python test_queue_cap.py (cwd не важен)."""
import json
import logging
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_queuecap_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0


def check(name, cond, debug=None):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)
        if debug is not None:
            print(f'       подробно: {debug}')


ADMIN_ID = '777'
ALLOW_ID = '888'
CHAT = '100'   # в очереди демона chat_id — строка (cid_s)


class FakeAPI:
    def __init__(self, send_fail=False):
        self.sent = []          # (chat, text)
        self.send_fail = send_fail

    def send_message(self, chat, text, **kw):
        if self.send_fail:
            raise RuntimeError('сеть упала')
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


_n_cfg = [0]


def make_daemon(queue_max=None, send_fail=False):
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID,
                'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                            'merge_window': 0}}
    if queue_max is not None:
        cfg_data['harness']['queue_max'] = queue_max
    _n_cfg[0] += 1
    p = TMP / f'cfg_qc_{_n_cfg[0]}.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI(send_fail=send_fail)
    ctx = SimpleNamespace(config=cfg, api=api)
    d = agentd.AgentDaemon(ctx, {ALLOW_ID}, 'allow')
    return d, api, cfg


def msg(uid, text='сообщение', author=ALLOW_ID):
    return {'message_id': uid, 'date': 1700000000 + uid, 'text': text,
            'author_id': author, 'admin': author == ADMIN_ID}


class Capture(logging.Handler):
    def __init__(self, box):
        logging.Handler.__init__(self)
        self.box = box

    def emit(self, record):
        self.box.append(record.getMessage())


log = logging.getLogger('tg_cli')
log.setLevel(logging.INFO)   # иначе INFO-аудит отфильтруется до хендлера

# 1. Конфиг: дефолт 10; переопределение; мусор/отрицательное → дефолт;
#    0 — не ограничен
_, _, cfg1 = make_daemon()
check('конфиг: дефолт потолка 10', cfg1.harness_queue_max == 10)
_, _, cfg2 = make_daemon(queue_max=3)
check('конфиг: переопределение 3', cfg2.harness_queue_max == 3)
_, _, cfg3 = make_daemon(queue_max='мусор')
check('конфиг: мусор → дефолт 10', cfg3.harness_queue_max == 10)
_, _, cfg4 = make_daemon(queue_max=-5)
check('конфиг: отрицательное → дефолт 10', cfg4.harness_queue_max == 10)
_, _, cfg5 = make_daemon(queue_max=0)
check('конфиг: 0 — не ограничен', cfg5.harness_queue_max == 0)

# 2. Ниже потолка: всё в очередь, дропов и уведомлений нет
d, api, _ = make_daemon(queue_max=2)
d._harness_enqueue(CHAT, msg(1))
d._harness_enqueue(CHAT, msg(2))
check('ниже потолка: обе записи в очереди',
      d._turn._harness_q.qsize() == 2)
check('ниже потолка: дропов нет', d._inbox.harness_dropped == 0)
check('ниже потолка: уведомлений нет', api.sent == [])

# 3. Переполнение: НОВОЕ сообщение отброшено, счётчик + аудит +
#    уведомление в чат происхождения
recs = []
h = Capture(recs)
log.addHandler(h)
try:
    d._harness_enqueue(CHAT, msg(3))
    check('переполнение: очередь не растёт', d._turn._harness_q.qsize() == 2)
    check('переполнение: счётчик 1', d._inbox.harness_dropped == 1)
    check('переполнение: уведомление в чат происхождения',
          len(api.sent) == 1 and api.sent[0][0] == CHAT
          and 'не доставлено' in api.sent[0][1], api.sent)
    d._harness_enqueue(CHAT, msg(4))
    check('переполнение: счётчик 2', d._inbox.harness_dropped == 2)
    check('переполнение: уведомление второе', len(api.sent) == 2)
    check('переполнение: аудит-строка в журнале',
          any('очередь переполнена' in m and CHAT in m for m in recs),
          recs)
finally:
    log.removeHandler(h)

# 4. Потолок 0 — не ограничен (проверка пропускается)
d, api, _ = make_daemon(queue_max=0)
for i in range(1, 13):
    d._turn._harness_q.put((CHAT, msg(i)))
d._harness_enqueue(CHAT, msg(99))
check('ноль — не ограничен: запись прошла сверх потолка',
      d._turn._harness_q.qsize() == 13)
check('ноль — не ограничен: дропов нет', d._inbox.harness_dropped == 0)
check('ноль — не ограничен: уведомлений нет', api.sent == [])

# 5. Сбой уведомления — best-effort: демон жив, счётчик работает,
#    warning в журнале
recs5 = []
h5 = Capture(recs5)
log.addHandler(h5)
try:
    d, api, _ = make_daemon(queue_max=1, send_fail=True)
    d._harness_enqueue(CHAT, msg(1))      # ниже потолка — в очередь
    d._harness_enqueue(CHAT, msg(2))      # переполнение — уведомление падёт
    check('сбой уведомления: счётчик растёт', d._inbox.harness_dropped == 1)
    check('сбой уведомления: очередь не растёт',
          d._turn._harness_q.qsize() == 1)
    check('сбой уведомления: warning в журнале',
          any('сбой отправки' in m for m in recs5), recs5)
finally:
    log.removeHandler(h5)

# 6. Статус: op_status содержит harness_dropped (agent status)
d, api, _ = make_daemon(queue_max=1)
snap = d.op_status({})
check('статус: harness_dropped присутствует (0)',
      snap.get('harness_dropped') == 0, snap)
d._harness_enqueue(CHAT, msg(1))
d._harness_enqueue(CHAT, msg(2))          # переполнение
snap = d.op_status({})
check('статус: harness_dropped = 1 после дропа',
      snap.get('harness_dropped') == 1, snap)

# 7. Ре-енqueue окна объединения (_merge_burst) потолком НЕ ограничен:
#    путь кода не тронут (put напрямую в очередь, без проверки).
#    Структурный факт — решение владельца 2026-12-26, пункт 2:
#    потолок только на пути сообщений (_harness_enqueue).

# Итог
print()
shutil.rmtree(TMP, ignore_errors=True)
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ПРОШЛИ ({TOTAL})')
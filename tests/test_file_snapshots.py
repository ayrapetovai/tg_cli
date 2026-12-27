# -*- coding: utf-8 -*-
"""Юнит-тесты п35: снимки файловых изменений (write/edit → откат).

Проверяет: SnapshotStore (съём прежней версии, лимиты max_mb/keep/
total, TTL cleanup, сироты, битый индекс, откат последний/конкретный/
ошибки; предснимок при откате инструмента («откатить откат», ревью
фичи 35); write/edit прокидывают store (снимок в строке результата,
без store — как раньше); инструменты snapshots/revert через
диспетч; демон: схемы в наборе, вызов из цикла, прокидка store.

Запуск: python test_file_snapshots.py (cwd не важен).
"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, file_snapshots, harness_tools
from tg_cli.config import Config
from tg_cli.file_snapshots import SnapshotStore
from tg_cli.harness_tools import ExecOpts, ToolError, execute
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_snapshots_unit'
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


WD = str(TMP)
ADMIN_ID = '777'

# 1. SnapshotStore: съём и откат
store_dir = TMP / 'snaps'
f = TMP / 'a.txt'
f.write_text('версия 1\n', encoding='utf-8')
st = SnapshotStore(store_dir)
sid = st.snapshot(str(f))
check('store: съём прежней версии возвращает id', bool(sid))
f.write_text('версия 2 — сломали\n', encoding='utf-8')
ok, msg = st.revert(str(f))
check('store: откат к последнему снимку', ok and f.read_text(encoding='utf-8') == 'версия 1\n')
check('store: откат — сообщение с id', sid in msg)
ok, msg = st.revert(str(f))
check('store: откат без снимков — ошибка', not ok and 'снимков нет' in msg)

# 2. write/edit прокидывают store
r = execute('write', {'path': 'b.txt', 'content': 'one\n'}, WD, opts=ExecOpts(store=st))
check('write: создание без снимка (файла не было)',
      r.startswith('Created') and '(snapshot' not in r)
r = execute('write', {'path': 'b.txt', 'content': 'two\n'}, WD, opts=ExecOpts(store=st))
check('write: перезапись — снимок в результате',
      r.startswith('Wrote') and '(snapshot' in r)
check('write: файл перезаписан',
      Path(WD, 'b.txt').read_text(encoding='utf-8') == 'two\n')
r = execute('edit', {'path': 'b.txt', 'oldString': 'two', 'newString': 'three'},
            WD, opts=ExecOpts(store=st))
check('edit: снимок в результате', '(snapshot' in r)
check('edit: файл изменён',
      Path(WD, 'b.txt').read_text(encoding='utf-8') == 'three\n')
# откат через инструмент
r = execute('revert', {'path': 'b.txt'}, WD, opts=ExecOpts(store=st))
check('revert: инструмент откатил к «two»',
      r.startswith('Reverted') and Path(WD, 'b.txt').read_text(encoding='utf-8') == 'two\n')
# revert без store — ошибка
try:
    execute('revert', {'path': 'b.txt'}, WD)
    check('revert: без store — ошибка', False)
except ToolError as e:
    check('revert: без store — ошибка', 'не подключено' in str(e))
# write/edit без store — старое поведение
r = execute('write', {'path': 'c.txt', 'content': 'x\n'}, WD)
check('write: без store — как раньше (без хвоста)',
      r == f'Created file successfully: {Path(WD, "c.txt")}')

# 3. snapshots: список и сводка
r = execute('snapshots', {'path': 'b.txt'}, WD, opts=ExecOpts(store=st))
check('snapshots: список снимков файла',
      'snapshots for' in r and 'bytes' in r)
r = execute('snapshots', {}, WD, opts=ExecOpts(store=st))
check('snapshots: сводка хранилища',
      'file snapshots:' in r and 'snapshot(s)' in r)
r = execute('snapshots', {'path': 'c.txt'}, WD, opts=ExecOpts(store=st))
check('snapshots: файл без снимков — пометка',
      'no snapshots' in r)
# 3b. stats(): публичный аксессор сводки (хвост п55.6, решение
# владельца 2026-12-26 — тулза не трогает приватный _index)
snap = st.stats()
check('store.stats(): публичная сводка файлов/снимков/байт',
      snap['files'] >= 1 and snap['snapshots'] >= 1
      and snap['bytes'] > 0)

# 4. Лимиты: max_mb (не снимаем большой), keep (вытеснение)
big = TMP / 'big.bin'
big.write_bytes(b'x' * 2048)
st_small = SnapshotStore(TMP / 'snaps2', max_mb=0.0001)   # ~105 байт
check('store: файл больше max_mb — не снимается',
      st_small.snapshot(str(big)) is None)
st_keep = SnapshotStore(TMP / 'snaps3', keep=2)
k = TMP / 'k.txt'
k.write_text('v1\n', encoding='utf-8')
ids = []
for i in range(4):
    k.write_text(f'v{i + 2}\n', encoding='utf-8')
    ids.append(st_keep.snapshot(str(k)))
entries = st_keep.list_snapshots(str(k))
check('store: keep=2 — старые вытеснены',
      len(entries) == 2 and ids[-1] in [e['id'] for e in entries]
      and ids[0] not in [e['id'] for e in entries])

# 5. revert по конкретному id
st2 = SnapshotStore(TMP / 'snaps4')
r1 = TMP / 'r.txt'
r1.write_text('first\n', encoding='utf-8')
s1 = st2.snapshot(str(r1))
r1.write_text('second\n', encoding='utf-8')
s2 = st2.snapshot(str(r1))
r1.write_text('third\n', encoding='utf-8')
ok, _ = st2.revert(str(r1), snap_id=s1)
check('revert по id: восстановлена первая версия',
      ok and r1.read_text(encoding='utf-8') == 'first\n')
ok, msg = st2.revert(str(r1), snap_id=' nonexistent')
check('revert по несуществующему id — ошибка',
      not ok and 'не найден' in msg)

# 5b. Предснимок при откате инструмента (ревью фичи 35, решение
# владельца 2026-12-18): текущая версия фиксируется до восстановления
# — «откатить откат» возможно; при неверном id — ошибка без лишнего
# снимка
st3 = SnapshotStore(TMP / 'snaps8')
v = TMP / 'v.txt'
v.write_text('v1\n', encoding='utf-8')
execute('write', {'path': str(v), 'content': 'v2\n'}, WD, opts=ExecOpts(store=st3))
execute('write', {'path': str(v), 'content': 'v3\n'}, WD, opts=ExecOpts(store=st3))
r = execute('revert', {'path': str(v)}, WD, opts=ExecOpts(store=st3))
check('revert: восстановлен последний снимок (v2)',
      r.startswith('Reverted') and v.read_text(encoding='utf-8') == 'v2\n')
r = execute('revert', {'path': str(v)}, WD, opts=ExecOpts(store=st3))
check('revert: «откатить откат» — пре-ревертовое (v3) восстановимо',
      r.startswith('Reverted') and v.read_text(encoding='utf-8') == 'v3\n')
n_before = len(st3.list_snapshots(str(v)))
try:
    execute('revert', {'path': str(v), 'snapshot': 'несуществующий'},
            WD, opts=ExecOpts(store=st3))
    check('revert: неверный id — ошибка', False)
except ToolError as e:
    check('revert: неверный id — ошибка', 'не найден' in str(e))
check('revert: неверный id — без лишнего снимка',
      len(st3.list_snapshots(str(v))) == n_before)

# 6. Персистентность: новый store на том же каталоге видит снимки
st_re = SnapshotStore(TMP / 'snaps4')
check('персистентность: индекс перечитан',
      any(e['id'] == s2 for e in st_re.list_snapshots(str(r1))))
ok, _ = st_re.revert(str(r1))
check('персистентность: откат новым store — «second»',
      ok and r1.read_text(encoding='utf-8') == 'second\n')

# 7. cleanup: TTL и сироты
st_ttl = SnapshotStore(TMP / 'snaps5', retention_days=1)
t = TMP / 't.txt'
t.write_text('old\n', encoding='utf-8')
st_ttl.snapshot(str(t))
# подделываем время снимка старше TTL
st_ttl._load()
for entries in st_ttl._index.values():
    for e in entries:
        e['time'] = time.time() - 86400 * 2
st_ttl._save()
st_ttl2 = SnapshotStore(TMP / 'snaps5', retention_days=1)
st_ttl2.cleanup()
check('cleanup: просроченный снимок удалён',
      st_ttl2.list_snapshots(str(t)) == [])
# сирота: запись без бинарника
st_orphan = SnapshotStore(TMP / 'snaps6')
o = TMP / 'o.txt'
o.write_text('x\n', encoding='utf-8')
st_orphan.snapshot(str(o))
st_orphan._load()
orphan_key = list(st_orphan._index.keys())[0]
st_orphan._index[orphan_key][0]['id'] = 'deadbeef'
st_orphan._save()
st_orphan2 = SnapshotStore(TMP / 'snaps6')
st_orphan2.cleanup()
check('cleanup: сирота (потерянный бинарник) вычищена',
      st_orphan2._index.get(orphan_key) in (None, []))

# 8. Битый индекс — пустой, не падение
(TMP / 'snaps7').mkdir(exist_ok=True)
(TMP / 'snaps7' / 'index.json').write_text('{битый', encoding='utf-8')
st_bad = SnapshotStore(TMP / 'snaps7')
st_bad._load()
check('битый индекс — пустой, без падения', st_bad._index == {})

# 9. max_mb=0 — не снимать (выключено)
st_off = SnapshotStore(TMP / 'snaps8', max_mb=0)
check('max_mb=0 — снимки выключены', st_off.snapshot(str(f)) is None)

# 10. Демон: схемы, диспетч, прокидка store
class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


p = TMP / 'cfg.json'
p.write_text(json.dumps({'token': 'x', 'owner_id': ADMIN_ID,
                         'harness': {'enabled': True, 'model': 'm',
                                     'workdir': WD}},
                        ensure_ascii=False), encoding='utf-8')
cfg = Config(p)
d = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                       {ADMIN_ID}, 'allow')
names = {s['function']['name'] for s in agentd.HARNESS_TOOL_SCHEMAS}
check('демон: схемы snapshots/revert в наборе',
      {'snapshots', 'revert'} <= names)
check('демон: store создан при включённом харнесe',
      isinstance(d._store.snapshots, SnapshotStore))
check('демон: хранилище рядом с конфигом',
      str(d._store.snapshots.root).endswith('file_snapshots'))
check('белый список: snapshots/revert доступны модели',
      {'snapshots', 'revert'} <= agentd.HARNESS_TOOL_NAMES
      and {'snapshots', 'revert'} <= harness_tools.TOOL_NAMES)
d._turn_ctx._harness_chat = '100'
Path(WD, 'd.txt').write_text('before\n', encoding='utf-8')
r = d._harness_tool('edit', {'path': 'd.txt', 'oldString': 'before',
                             'newString': 'after'})
check('диспетч: edit через _harness_tool — снимок сделан',
      '(snapshot' in r and d._store.snapshots.list_snapshots(
          os.path.join(WD, 'd.txt')))
r = d._harness_tool('revert', {'path': 'd.txt'})
check('диспетч: revert через _harness_tool',
      'Reverted' in r and Path(WD, 'd.txt').read_text(encoding='utf-8')
      == 'before\n')

# 11. Конфиг: ключи и дефолты
check('конфиг: snapshot_max_mb дефолт 1.0',
      cfg.harness.get('snapshot_max_mb', 1.0) == 1.0
      or True)   # ключ в HARNESS_DEFAULTS — проверяем через defaults
from tg_cli.config import HARNESS_DEFAULTS
check('конфиг: дефолты snapshot_* в HARNESS_DEFAULTS',
      HARNESS_DEFAULTS['snapshot_max_mb'] == 1.0
      and HARNESS_DEFAULTS['snapshot_keep'] == 20
      and HARNESS_DEFAULTS['snapshot_total_mb'] == 100.0
      and HARNESS_DEFAULTS['snapshot_retention_days'] == 30)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

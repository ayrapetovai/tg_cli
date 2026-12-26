# -*- coding: utf-8 -*-
"""Юнит-тесты реестра рантайм-данных клиента (п108, решение
владельца 2026-12-24/25): SQLite runtime.db рядом с конфигом вместо
ключей files/chats/last_offset в config.json (принцип: конфиг —
только статические настройки).

Проверяет: файлы — round-trip, порядок реестра (старые первыми,
next(reversed) — последний знакомый); file_unique_id — запись того же
uid с другим file_id заменяет устаревшую (Telegram перевыпускал),
повторное запоминание обновляет подсказку; пустой file_id — no-op;
TTL files_retention_days — протухшие записи удаляются чисткой при
создании хранилища, ≤0 — без чистки; чаты — round-trip + флаг
изменений; last_offset — round-trip, мусор — warning без записи,
чтение без файла — 0 и файл не создаётся; режим ОЗУ (path=None) —
no-op.

Конфиг: дефолт files_retention_days=30, легаси-ключей в схеме нет;
легаси files/chats/last_offset игнорируются (код миграции удалён
решением владельца 2026-12-25); делегаты
Config.remember_chat/last_offset/set_last_offset; путь runtime.db —
от каталога конфига. Командный уровень: _remember_files
(file_unique_id+подсказки), _remember_chats, _remember_chat_photo
(ChatPhoto без uid). Шаблон config.template.json — без легаси-ключей.
п108.2 (решение владельца 2026-12-25, демон — писатель): баны/
счётчики хак-попыток, незнакомцы (+разрешения), очередь отложенной
отправки и расписание заданий — round-trip, полная замена состояния
при повторной синхронизации, битые записи пропускаются, чтение без
файла — пусто (файл не создаётся). История REPL (repl_history —
писатель клиент; решение владельца 2026-12-25: history.txt
упразднён) — round-trip, полная замена. Offset демона
(agentd_offset — meta; решение владельца 2026-12-25: файл
agentd.offset.json упразднён) — round-trip, мусор/отрицательный — 0.

Запуск: python test_runtime_store.py (cwd не важен).
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import jsonc  # noqa: E402
from tg_cli.commands import (_remember_chat_photo, _remember_chats,  # noqa: E402
                             _remember_files)
from tg_cli.config import Config  # noqa: E402
from tg_cli.runtime_store import RuntimeErrorStore  # noqa: E402

TMP = Path(tempfile.gettempdir()) / 'tgcli_runtime_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
for _ in range(20):
    if not TMP.exists():
        break
    time.sleep(0.1)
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


def rows(path, table):
    """Сырые строки таблицы (для TTL-проверок и порядка)."""
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
    finally:
        conn.close()


def age_files(path, days):
    """Состарить все записи файлов на N дней (сырой SQL)."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute('UPDATE files SET ts = ts - ?', (days * 86400.0,))
        conn.commit()
    finally:
        conn.close()


# 1. Файлы: round-trip + порядок реестра
p1 = TMP / 'rt1.db'
st = RuntimeErrorStore(p1)
st.remember_file('fid1', 'uid1', 'отчёт.pdf')
st.remember_file('fid2', None, 'фото')
files = st.get_files()
check('files: round-trip dict', files == {'fid1': 'отчёт.pdf',
                                          'fid2': 'фото'})
check('files: порядок — старые первыми (reversed — последний)',
      list(files)[-1] == 'fid2')
st.remember_file('fid1', 'uid1', 'отчёт.pdf — финал')
files = st.get_files()
check('files: повторное запоминание — подсказка обновлена, одна запись',
      files == {'fid1': 'отчёт.pdf — финал', 'fid2': 'фото'}
      and len(rows(p1, 'files')) == 2)
st.remember_file('', 'uidX', 'мусор')
check('files: пустой file_id — no-op', len(rows(p1, 'files')) == 2)

# 2. file_unique_id: Telegram перевыпустил file_id — запись заменена
st.remember_file('fid_new', 'uid1', 'отчёт.pdf v2')
rs = rows(p1, 'files')
uids = [r[1] for r in rs]
fids = [r[0] for r in rs]
check('uid: тот же uid + другой file_id — устаревшая запись заменена',
      'fid1' not in fids and 'fid_new' in fids
      and uids.count('uid1') == 1)
check('uid: запись replacing — подсказка новая',
      st.get_files().get('fid_new') == 'отчёт.pdf v2')
st.remember_file('fid3', 'uid3', 'голосовое')
st.remember_file('fid3', 'uid3', 'голосовое — повтор')
check('uid: тот же uid + тот же file_id — одна запись, подсказка обновлена',
      sum(1 for r in rows(p1, 'files') if r[1] == 'uid3') == 1
      and st.get_files()['fid3'] == 'голосовое — повтор')

# 3. TTL: протухшие записи удаляются чисткой при создании хранилища
age_files(p1, 40)
st_ttl = RuntimeErrorStore(p1, retention_days=30)
check('TTL: протухшие (>30 дней) удалены чисткой старта',
      st_ttl.get_files() == {})
p3 = TMP / 'rt3.db'
st3 = RuntimeErrorStore(p3, retention_days=30)
st3.remember_file('fresh', 'uidF', 'свежий')
age_files(p3, 40)
RuntimeStore2 = RuntimeErrorStore(p3, retention_days=0)
check('TTL: ≤0 — чистка выключена, протухшая запись осталась',
      RuntimeStore2.get_files() == {'fresh': 'свежий'})
st3b = RuntimeErrorStore(p3, retention_days=30)
check('TTL: снова 30 — протухшая запись удалена',
      st3b.get_files() == {})

# 4. Чаты: round-trip + флаг изменений
p4 = TMP / 'rt4.db'
st4 = RuntimeErrorStore(p4)
check('chats: новая запись — True', st4.remember_chat('100', 'Алиса'))
check('chats: та же строка — False', not st4.remember_chat('100', 'Алиса'))
check('chats: другое название — True', st4.remember_chat('100', 'Алиса 2'))
st4.remember_chat('-100200', 'Группа')
check('chats: round-trip dict',
      st4.get_chats() == {'100': 'Алиса 2', '-100200': 'Группа'})
check('chats: чат без id — False, без падения',
      not st4.remember_chat(None, 'х'))

# 5. last_offset: round-trip, мусор, чтение без файла
p5 = TMP / 'rt5.db'
st5 = RuntimeErrorStore(p5)
check('offset: дефолт 0', st5.get_last_offset() == 0)
st5.set_last_offset(4242)
check('offset: round-trip', st5.get_last_offset() == 4242)
st5.set_last_offset('мусор')
check('offset: мусор — warning, значение не изменено',
      st5.get_last_offset() == 4242)
st5.set_last_offset('777')
check('offset: строка-число — приводится', st5.get_last_offset() == 777)
p5b = TMP / 'rt5b.db'
st5b = RuntimeErrorStore(p5b)
check('offset: чтение без файла — 0, файл не создаётся',
      st5b.get_last_offset() == 0 and not p5b.exists())

# 6. Режим ОЗУ (path=None): no-op везде
st_none = RuntimeErrorStore(None)
st_none.remember_file('fid', 'uid', 'х')
st_none.remember_chat('100', 'Алиса')
st_none.set_last_offset(5)
check('ОЗУ: все операции — no-op, чтение пустое',
      st_none.get_files() == {} and st_none.get_chats() == {}
      and st_none.get_last_offset() == 0)

# 7. Конфиг: дефолты схемы (легаси-ключей нет, TTL-ключ есть)
cfg_path = TMP / 'cfg7' / 'config.json'
cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg7 = Config(path=cfg_path)
check('config: files_retention_days=30 в схеме',
      cfg7.data.get('files_retention_days') == 30)
check('config: легаси-ключей в схеме нет',
      not any(k in cfg7.data for k in ('files', 'chats', 'last_offset')))

# 8. Легаси-ключи рантайм-данных (files/chats/last_offset) —
# игнорируются: код миграции удалён решением владельца 2026-12-25
# (перенос на живой машине завершён в п108)
cfg8_path = TMP / 'cfg8' / 'config.json'
cfg8_path.parent.mkdir(parents=True, exist_ok=True)
cfg8_path.write_text(json.dumps({
    'last_offset': 31337,
    'chats': {'100': 'Алиса'},
    'files': {'fidA': 'отчёт.pdf', 'fidB': 'фото'},
    'backend': 'bot',
}), encoding='utf-8')
cfg8 = Config(path=cfg8_path)
check('легаси: ключей в схеме нет, клиент жив',
      not any(k in cfg8.data for k in ('files', 'chats', 'last_offset')))
rt8 = cfg8.runtime
check('легаси: реестр пуст (миграции нет)',
      rt8.get_files() == {} and rt8.get_chats() == {}
      and cfg8.last_offset == 0)
check('легаси: путь runtime.db — от каталога конфига',
      (cfg8_path.parent / 'runtime.db').exists())
# повторное обращение — тот же стор
rt8b = cfg8.runtime
check('легаси: повторный доступ — тот же стор', rt8b is rt8)

# 9. Мусор в легаси-ключах — тоже игнорируется (фильтр схемы), клиент жив
cfg9_path = TMP / 'cfg9' / 'config.json'
cfg9_path.parent.mkdir(parents=True, exist_ok=True)
cfg9_path.write_text(json.dumps({
    'last_offset': 'мусор',
    'chats': ['не dict'],
    'files': 42,
}), encoding='utf-8')
cfg9 = Config(path=cfg9_path)
check('легаси-мусор: игнорируется, без падения',
      not any(k in cfg9.data for k in ('files', 'chats', 'last_offset'))
      and cfg9.runtime.get_files() == {})

# 10. Делегаты Config: remember_chat / set_last_offset
(TMP / 'cfg10').mkdir(parents=True, exist_ok=True)
cfg10 = Config(path=TMP / 'cfg10' / 'config.json')
cfg10.remember_chat('200', 'Босс')
cfg10.set_last_offset(99)
check('делегаты: remember_chat/last_offset через Config',
      cfg10.runtime.get_chats() == {'200': 'Босс'}
      and cfg10.last_offset == 99)
cfg10.save()
check('делегаты: save() не вернул легаси-ключи в конфиг',
      not any(k in cfg10.data for k in ('files', 'chats', 'last_offset')))

# 11. Командный уровень: _remember_files/_remember_chats/фото чата
cfg11 = Config(path=TMP / 'cfg11' / 'config.json')
(TMP / 'cfg11').mkdir(parents=True, exist_ok=True)
ctx11 = SimpleNamespace(config=cfg11)
_remember_files(ctx11, [{'message': {
    'document': {'file_id': 'docF', 'file_unique_id': 'docU',
                 'file_name': 'отчёт.pdf'},
    'caption': 'квартальный',
    'photo': [{'file_id': 'phS', 'file_unique_id': 'phU'},
              {'file_id': 'phB', 'file_unique_id': 'phBU'}],
    'voice': {'file_id': 'vcF', 'file_unique_id': 'vcU'},
}}])
f11 = cfg11.runtime.get_files()
check('_remember_files: документ — имя + caption',
      f11.get('docF') == 'отчёт.pdf — квартальный')
check('_remember_files: фото — самый большой размер, caption тот же',
      f11.get('phB') == 'фото — квартальный' and 'phS' not in f11)
check('_remember_files: voice — метка типа + caption',
      f11.get('vcF') == 'голосовое — квартальный')
check('_remember_files: file_unique_id доезжает до реестра',
      {r[0]: r[1] for r in rows(TMP / 'cfg11' / 'runtime.db', 'files')}
      == {'docF': 'docU', 'phB': 'phBU', 'vcF': 'vcU'})
_remember_chats(ctx11, [{'message': {
    'chat': {'id': '300', 'title': 'Группа п108'}}}])
check('_remember_chats: чат в реестре',
      cfg11.runtime.get_chats() == {'300': 'Группа п108'})
_remember_chat_photo(ctx11, {'id': '300', 'title': 'Группа п108',
                             'photo': {'small_file_id': 'cs',
                                       'small_photo_file_id': 'csp'}})
f11b = cfg11.runtime.get_files()
check('_remember_chat_photo: ChatPhoto без uid — записи без uid',
      f11b.get('cs') == 'фото чата Группа п108'
      and f11b.get('csp') == 'фото чата Группа п108'
      and all(r[1] is None for r in rows(TMP / 'cfg11' / 'runtime.db',
                                         'files')
              if r[0] in ('cs', 'csp')))

# 12. Шаблон конфига: без легаси-ключей, TTL-ключ есть (п122: JSONC)
tpl_path = Path(__file__).resolve().parents[1] / 'config.template.jsonc'
tpl = jsonc.loads(tpl_path.read_text(encoding='utf-8'))
check('шаблон: files_retention_days есть, легаси-ключей нет',
      tpl.get('files_retention_days') == 30
      and not any(k in tpl for k in ('files', 'chats', 'last_offset')))

# 13. п108.2: баны/счётчики хак-попыток — демон-писатель
p13 = TMP / 'rt13.db'
st13 = RuntimeErrorStore(p13)
st13.sync_hacks({'777': 2, '888': 1}, {'777'})
h13, b13 = st13.load_hacks()
check('bans: round-trip (попытки + бан)',
      h13 == {'777': 2, '888': 1} and b13 == {'777'})
st13.sync_hacks({'777': 3}, {'999'})
h13, b13 = st13.load_hacks()
check('bans: повторная синхронизация — полная замена состояния '
      '(888 стёрт, забаненный без попыток — 0)',
      h13 == {'777': 3, '999': 0} and b13 == {'999'})
st13.sync_hacks({}, set())
check('bans: пустая синхронизация — таблица очищена',
      st13.load_hacks() == ({}, set()))
st13x = RuntimeErrorStore(TMP / 'rt13_nofile.db')
check('bans: чтение без файла — пусто (файл не создаётся)',
      st13x.load_hacks() == ({}, set())
      and not (TMP / 'rt13_nofile.db').exists())

# 14. п108.2: незнакомцы (+разрешения) — демон-писатель
p14 = TMP / 'rt14.db'
st14 = RuntimeErrorStore(p14)
st14.sync_strangers(
    {'555': {'name': 'Иван', 'first_seen': 1700000000.0}}, {'666'})
s14, a14 = st14.load_strangers()
check('strangers: round-trip (имя/first_seen + разрешения)',
      s14 == {'555': {'name': 'Иван', 'first_seen': 1700000000.0}}
      and a14 == {'666'})
st14.sync_strangers({'555': {'name': '', 'first_seen': 0}}, set())
s14, a14 = st14.load_strangers()
check('strangers: повторная синхронизация — замена, разрешения стёрты',
      s14 == {'555': {'name': '', 'first_seen': 0.0}} and a14 == set())
st14x = RuntimeErrorStore(TMP / 'rt14_nofile.db')
check('strangers: чтение без файла — пусто (файл не создаётся)',
      st14x.load_strangers() == ({}, set())
      and not (TMP / 'rt14_nofile.db').exists())

# 15. п108.2: очередь отложенной отправки — демон-писатель
p15 = TMP / 'rt15.db'
st15 = RuntimeErrorStore(p15)
st15.sync_queue([
    {'send_at': 100.0, 'chat': '111', 'text': 'первая',
     'kwargs': {'a': 1}, 'tries': 0},
    {'send_at': 200.0, 'chat': '222', 'text': 'упавшая',
     'kwargs': {}, 'tries': 3, 'error': 'не отправлено'}])
q15 = st15.load_queue()
check('queue: round-trip + порядок записи (seq)',
      [r['text'] for r in q15] == ['первая', 'упавшая'])
check('queue: kwargs/tries/error сохранены',
      q15[0]['kwargs'] == {'a': 1} and q15[0]['tries'] == 0
      and q15[0].get('error') is None
      and q15[1]['tries'] == 3 and q15[1].get('error') == 'не отправлено')
st15.sync_queue([])
check('queue: пустая синхронизация — таблица очищена',
      st15.load_queue() == [])
st15x = RuntimeErrorStore(TMP / 'rt15_nofile.db')
check('queue: чтение без файла — [] (файл не создаётся)',
      st15x.load_queue() == [] and not (TMP / 'rt15_nofile.db').exists())

# 16. п108.2: расписание заданий — писатели CLI и демон
p16 = TMP / 'rt16.db'
st16 = RuntimeErrorStore(p16)
j16 = {'id': 'abc', 'chat': '123', 'text': 'задача', 'type': 'task',
       'when': 1.0}
check('schedule: job_put True', st16.job_put('abc', j16))
check('schedule: jobs_all round-trip', st16.jobs_all() == {'abc': j16})
j16b = dict(j16, text='правка')
st16.job_put('abc', j16b)
check('schedule: upsert того же id — замена (второй писатель не '
      'перезаписывает чужие задания)', st16.jobs_all() == {'abc': j16b})
st16.job_put('def', {'id': 'def'})
st16.job_del('abc')
check('schedule: job_del — удалено только указанное',
      st16.jobs_all() == {'def': {'id': 'def'}})
check('schedule: job_del неведомого id — True (идемпотентно)',
      st16.job_del('nope'))
conn = sqlite3.connect(str(p16))
try:
    conn.execute(
        "INSERT INTO schedule (job_id, job) VALUES ('broken', 'мусор')")
    conn.commit()
finally:
    conn.close()
check('schedule: битая запись — пропущена', list(st16.jobs_all()) == ['def'])
st16x = RuntimeErrorStore(TMP / 'rt16_nofile.db')
check('schedule: чтение без файла — {} (файл не создаётся)',
      st16x.jobs_all() == {} and not (TMP / 'rt16_nofile.db').exists())

# 17. REPL-история (решение владельца 2026-12-25: history.txt
# упразднён): таблица repl_history — round-trip, полная замена,
# порядок (seq), чтение без файла
p17 = TMP / 'rt17.db'
st17 = RuntimeErrorStore(p17)
st17.history_sync(['whoami', 'send 123 "привет"', 'exit'])
check('repl_history: round-trip + порядок (seq)',
      st17.history_all() == ['whoami', 'send 123 "привет"', 'exit'])
st17.history_sync(['status'])
check('repl_history: полная замена (старая история стёрта)',
      st17.history_all() == ['status'])
st17.history_sync([])
check('repl_history: пустая синхронизация — таблица очищена',
      st17.history_all() == [])
st17x = RuntimeErrorStore(TMP / 'rt17_nofile.db')
check('repl_history: чтение без файла — [] (файл не создаётся)',
      st17x.history_all() == [] and not (TMP / 'rt17_nofile.db').exists())

# 18. Offset демона (п53 ч.2 → реестр; решение владельца
# 2026-12-25: файл agentd.offset.json упразднён): meta
# agentd_offset — round-trip, отрицательный/мусор — 0, чтение без
# файла — 0 (файл не создаётся)
p18 = TMP / 'rt18.db'
st18 = RuntimeErrorStore(p18)
st18.set_agentd_offset(12345)
check('agentd_offset: round-trip', st18.get_agentd_offset() == 12345)
st18.set_agentd_offset(0)
check('agentd_offset: ноль перезаписал', st18.get_agentd_offset() == 0)
conn18 = sqlite3.connect(str(p18))
try:
    conn18.execute("UPDATE meta SET value = '-5' "
                   "WHERE key = 'agentd_offset'")
    conn18.commit()
finally:
    conn18.close()
check('agentd_offset: отрицательный — 0', st18.get_agentd_offset() == 0)
conn18 = sqlite3.connect(str(p18))
try:
    conn18.execute("UPDATE meta SET value = 'abc' "
                   "WHERE key = 'agentd_offset'")
    conn18.commit()
finally:
    conn18.close()
check('agentd_offset: мусор — 0', st18.get_agentd_offset() == 0)
st18x = RuntimeErrorStore(TMP / 'rt18_nofile.db')
check('agentd_offset: чтение без файла — 0 (файл не создаётся)',
      st18x.get_agentd_offset() == 0
      and not (TMP / 'rt18_nofile.db').exists())

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

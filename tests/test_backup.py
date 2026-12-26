# -*- coding: utf-8 -*-
"""Юнит-тесты п24: резервная копия и восстановление данных демона
(backup/restore; решение владельца 2026-12-26).

Проверяет: состав архива (согласованный набор; models/ и user.session
исключены); SQLite-копия через backup API (консистентна и при открытой
ручке, валидна в архиве); ротации logs.jsonl; file_snapshots; кастомный
путь harness.session (роль в архиве, не basename); отсутствующие файлы —
не ошибка; битый SQLite — skipped с причиной; dest-каталог/нет каталога
данных — ошибка; атомарная замена существующего архива. Restore:
round-trip; существующие файлы/каталог в .bak (replaced); zip-slip
отклонён ЦЕЛИКОМ; незнакомые записи — ignored; легаси-роль кэша MCP
harness.mcp.json → mcp-config.jsonc (п124); не-zip/нет файла —
ошибка; config.json не в архиве — текущий конфиг не тронут. CLI:
парсинг аргументов _agent_backup/_agent_restore; гейт restore «демон
остановлен» (запущен/не отвечает/остановлен); диспетчер cmd_agent
роутит backup/restore и перечисляет их в «Доступны».

Запуск: python test_backup.py (cwd не важен).
"""
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as SN

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, backup                      # noqa: E402
from tg_cli.commands import CommandError, _agent_backup, _agent_restore  # noqa: E402
from tg_cli.config import Config                       # noqa: E402

TMP = Path(tempfile.gettempdir()) / 'tgcli_backup_unit'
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


def mk_sqlite(path, table, rows):
    con = sqlite3.connect(str(path))
    con.execute(f'CREATE TABLE {table} (x TEXT)')
    for r in rows:
        con.execute(f"INSERT INTO {table} VALUES ('{r}')")
    con.commit()
    con.close()


def make_data_dir(name, *, with_snap=True, with_models=True):
    """Каталог данных демона с полным согласованным составом."""
    d = TMP / name
    d.mkdir(parents=True)
    (d / 'config.json').write_text('{"agent_port": 8765}', encoding='utf-8')
    mk_sqlite(d / 'runtime.db', 'rt', ['runtime-row'])
    mk_sqlite(d / 'harness.session', 'hs', ['session-row'])
    mk_sqlite(d / 'chat_history.db', 'ch', ['history-row'])
    (d / 'logs.jsonl').write_text('{"n": 1}\n', encoding='utf-8')
    (d / 'logs.jsonl.1').write_text('{"n": 0}\n', encoding='utf-8')
    (d / 'mcp-config.jsonc').write_text('{}', encoding='utf-8')
    if with_snap:
        (d / 'file_snapshots').mkdir()
        (d / 'file_snapshots' / 'snap1.txt').write_text('snap-a',
                                                        encoding='utf-8')
        (d / 'file_snapshots' / 'sub').mkdir()
        (d / 'file_snapshots' / 'sub' / 'snap2.txt').write_text('snap-b',
                                                                encoding='utf-8')
    if with_models:
        # Исключаемые: models/ (большие) и user.session (чувствительный)
        (d / 'models').mkdir()
        (d / 'models' / 'big.bin').write_bytes(b'\x00' * 64)
        (d / 'user.session').write_text('secret-mtproto', encoding='utf-8')
    return d


def cfg_for(d):
    return Config(path=str(d / 'config.json'))


def zip_names(path):
    with zipfile.ZipFile(path) as zf:
        return sorted(zf.namelist())


def zip_read(path, member):
    with zipfile.ZipFile(path) as zf:
        return zf.read(member)


# 1. Состав архива: согласованный набор, исключаемые — вне
d1 = make_data_dir('d1')
dest1 = TMP / 'out1' / 'backup.zip'
rec1 = backup.backup_data(cfg_for(d1), dest1)
check('backup: квитанция ok', rec1.get('ok') is True)
check('backup: bytes > 0', rec1.get('bytes', 0) > 0)
check('backup: bytes == размер файла', rec1['bytes'] == dest1.stat().st_size)
names1 = rec1.get('files')
check('backup: files == содержимое zip', names1 == zip_names(dest1))
expected = {'config.json', 'runtime.db', 'harness.session', 'chat_history.db',
            'logs.jsonl', 'logs.jsonl.1', 'mcp-config.jsonc',
            'file_snapshots/snap1.txt', 'file_snapshots/sub/snap2.txt'}
check('backup: точный состав (роли)', set(names1) == expected)
check('backup: models/ исключены',
      not any(n.startswith('models/') for n in names1))
check('backup: user.session исключён', 'user.session' not in names1)
check('backup: без skipped (всё скопировалось)', 'skipped' not in rec1)

# 2. SQLite-копия в архиве валидна (backup API), данные на месте
db_path = TMP / 'check_rt.db'
db_path.write_bytes(zip_read(dest1, 'runtime.db'))
con = sqlite3.connect(str(db_path))
check('backup: runtime.db в архиве — валидный SQLite с данными',
      con.execute('SELECT x FROM rt').fetchone() == ('runtime-row',))
con.close()
db_path.unlink()

# 3. Консистентная копия при ОТКРЫТОЙ ручке SQLite (демон не остановлен)
d3 = make_data_dir('d3')
live = sqlite3.connect(str(d3 / 'runtime.db'))
live.execute("INSERT INTO rt VALUES ('during-backup')")
live.commit()          # фиксируем, но ручку НЕ закрываем
dest3 = TMP / 'out3' / 'b.zip'
rec3 = backup.backup_data(cfg_for(d3), dest3)
live.close()
check('backup: открытая ручка SQLite не мешает (без skipped)',
      rec3.get('ok') is True and 'skipped' not in rec3)
p3 = TMP / 'check3.db'
p3.write_bytes(zip_read(dest3, 'runtime.db'))
con = sqlite3.connect(str(p3))
check('backup: снапшот открытой БД содержит зафиксированные данные',
      con.execute('SELECT x FROM rt').fetchall()
      == [('runtime-row',), ('during-backup',)])
con.close()
p3.unlink()

# 4. Кастомный путь harness.session: роль в архиве — harness.session,
#    источник — кастомный файл (относительный путь от каталога конфига)
d4 = make_data_dir('d4')
mk_sqlite(d4 / 'custom.sess', 'cs', ['custom-row'])
cfg4 = cfg_for(d4)
cfg4.data['harness'] = {'session_path': 'custom.sess'}
dest4 = TMP / 'out4' / 'b.zip'
rec4 = backup.backup_data(cfg4, dest4)
check('backup: кастомный session_path — роль harness.session в архиве',
      'harness.session' in rec4.get('files', []))
p4 = TMP / 'check4.db'
p4.write_bytes(zip_read(dest4, 'harness.session'))
con = sqlite3.connect(str(p4))
check('backup: harness.session — данные из кастомного файла',
      con.execute('SELECT x FROM cs').fetchone() == ('custom-row',))
con.close()
p4.unlink()

# 5. Отсутствующие файлы — не ошибка (демон мог не работать)
d5 = TMP / 'd5'
d5.mkdir()
(d5 / 'config.json').write_text('{}', encoding='utf-8')
dest5 = TMP / 'out5' / 'b.zip'
rec5 = backup.backup_data(cfg_for(d5), dest5)
check('backup: минимум (только config.json) — ok, без skipped',
      rec5.get('ok') is True and rec5.get('files') == ['config.json']
      and 'skipped' not in rec5)

# 6. Битый SQLite — skipped с причиной, остальное в архиве
d6 = make_data_dir('d6')
(d6 / 'runtime.db').write_bytes(b'not-a-real-database-at-all')
dest6 = TMP / 'out6' / 'b.zip'
rec6 = backup.backup_data(cfg_for(d6), dest6)
sk6 = {s['file'] for s in rec6.get('skipped', [])}
check('backup: битый runtime.db — в skipped', 'runtime.db' in sk6)
check('backup: битый SQLite не роняет архив (остальное на месте)',
      rec6.get('ok') is True and 'config.json' in rec6.get('files', [])
      and 'runtime.db' not in rec6.get('files', []))

# 7. Ошибки пути: dest — каталог; каталог данных отсутствует
d7 = make_data_dir('d7')
try:
    backup.backup_data(cfg_for(d7), d7)      # dest = существующий каталог
    check('backup: dest-каталог — ошибка', False)
except CommandError as e:
    check('backup: dest-каталог — ошибка', 'каталогом' in str(e))
cfg_missing = Config(path=str(TMP / 'no_such_dir' / 'config.json'))
try:
    backup.backup_data(cfg_missing, TMP / 'out7' / 'b.zip')
    check('backup: нет каталога данных — ошибка', False)
except CommandError as e:
    check('backup: нет каталога данных — ошибка', 'не найден' in str(e))

# 8. Атомарная замена существующего архива
dest8 = TMP / 'out8' / 'b.zip'
backup.backup_data(cfg_for(make_data_dir('d8')), dest8)
size_before = dest8.stat().st_size
rec8 = backup.backup_data(cfg_for(TMP / 'd8'), dest8)
check('backup: повторный вызов заменяет архив',
      rec8.get('ok') is True and dest8.stat().st_size > 0)
leftovers = [p.name for p in (TMP / 'out8').iterdir() if '.tmp' in p.name]
check('backup: временных файлов не осталось', not leftovers)

print('--- backup_data: composition/SQLite/ошибки ---')

# 9. Restore round-trip: backup → restore в новый каталог
d9 = make_data_dir('d9')
dest9 = TMP / 'out9' / 'b.zip'
backup.backup_data(cfg_for(d9), dest9)
d9r = TMP / 'd9_restore'
d9r.mkdir()
cfg9 = Config(path=str(d9r / 'config.json'))
rec9 = backup.restore_data(cfg9, dest9)
check('restore: квитанция ok', rec9.get('ok') is True)
check('restore: все роли восстановлены',
      set(rec9.get('restored', [])) == expected)
check('restore: config.json на месте',
      (d9r / 'config.json').read_text(encoding='utf-8') == '{"agent_port": 8765}')
p9 = TMP / 'check9.db'
p9.write_bytes((d9r / 'runtime.db').read_bytes())
con = sqlite3.connect(str(p9))
check('restore: runtime.db валиден с данными',
      con.execute('SELECT x FROM rt').fetchone() == ('runtime-row',))
con.close()
p9.unlink()
check('restore: file_snapshots восстановлен',
      (d9r / 'file_snapshots' / 'sub' / 'snap2.txt').read_text(
          encoding='utf-8') == 'snap-b')
check('restore: исключаемые не создались',
      not (d9r / 'models').exists() and not (d9r / 'user.session').exists())
check('restore: без replaced (каталог был пуст)', 'replaced' not in rec9)

# 10. Существующие файлы/каталог отводятся в .bak (честный откат)
d10 = TMP / 'd10'
d10.mkdir()
(d10 / 'config.json').write_text('{"old": true}', encoding='utf-8')
(d10 / 'file_snapshots').mkdir()
(d10 / 'file_snapshots' / 'stale.txt').write_text('stale', encoding='utf-8')
cfg10 = Config(path=str(d10 / 'config.json'))
rec10 = backup.restore_data(cfg10, dest9)
check('restore: config.json перезаписан архивом',
      (d10 / 'config.json').read_text(encoding='utf-8') == '{"agent_port": 8765}')
check('restore: прежний config.json в .bak',
      (d10 / 'config.json.bak').read_text(encoding='utf-8') == '{"old": true}')
check('restore: file_snapshots отведён в .bak',
      (d10 / 'file_snapshots.bak' / 'stale.txt').read_text(
          encoding='utf-8') == 'stale')
check('restore: replaced содержит config.json и file_snapshots',
      any(c.endswith('config.json') for c in rec10.get('replaced', []))
      and any(c.endswith('file_snapshots') for c in rec10.get('replaced', [])))

# 11. zip-slip отклонён ЦЕЛИКОМ (ничего не записано)
for bad_name in ('../escape.txt', 'C:/evil.txt', '/abs.txt', '..\\win.txt'):
    evil = TMP / f'evil_{abs(hash(bad_name))}.zip'
    with zipfile.ZipFile(evil, 'w') as zf:
        zf.writestr(bad_name, 'bad')
    cfg_evil = Config(path=str(TMP / 'evil_dir' / 'config.json'))
    try:
        backup.restore_data(cfg_evil, evil)
        check(f'restore: zip-slip отклонён ({bad_name})', False)
    except CommandError as e:
        check(f'restore: zip-slip отклонён ({bad_name})',
              'недопустимый путь' in str(e))
    check(f'restore: zip-slip ничего не записал ({bad_name})',
          not (TMP / 'evil_dir').exists())

# 12. Незнакомые записи — ignored (не извлекаются)
d12 = TMP / 'd12'
d12.mkdir()
cfg12 = Config(path=str(d12 / 'config.json'))
mix = TMP / 'mix.zip'
with zipfile.ZipFile(mix, 'w') as zf:
    zf.writestr('config.json', '{"agent_port": 1}')
    zf.writestr('readme.txt', 'unknown')
    zf.writestr('weird/thing.bin', 'x')
rec12 = backup.restore_data(cfg12, mix)
check('restore: незнакомые записи — ignored',
      set(rec12.get('ignored', [])) == {'readme.txt', 'weird/thing.bin'})
check('restore: незнакомые не извлечены',
      not (d12 / 'readme.txt').exists() and not (d12 / 'weird').exists())
check('restore: известная роль восстановлена',
      (d12 / 'config.json').read_text(encoding='utf-8') == '{"agent_port": 1}')

# 12b. п124: легаси-роль кэша MCP (harness.mcp.json — архивы до
# переименования) восстанавливается в mcp-config.jsonc
d12b = TMP / 'd12b'
d12b.mkdir()
cfg12b = Config(path=str(d12b / 'config.json'))
old_zip = TMP / 'old_mcp_role.zip'
with zipfile.ZipFile(old_zip, 'w') as zf:
    zf.writestr('config.json', '{"agent_port": 2}')
    zf.writestr('harness.mcp.json', '{}')
rec12b = backup.restore_data(cfg12b, old_zip)
check('restore: легаси-роль harness.mcp.json → mcp-config.jsonc',
      'harness.mcp.json' in rec12b.get('restored', [])
      and (d12b / 'mcp-config.jsonc').read_text(encoding='utf-8') == '{}'
      and not (d12b / 'harness.mcp.json').exists())

# 13. Ошибки архива: не-zip, нет файла
try:
    notzip = TMP / 'notzip.zip'
    notzip.write_text('plain text', encoding='utf-8')
    backup.restore_data(cfg12, notzip)
    check('restore: не-zip — ошибка', False)
except CommandError as e:
    check('restore: не-zip — ошибка', 'не распознан' in str(e))
try:
    backup.restore_data(cfg12, TMP / 'no_such.zip')
    check('restore: нет файла — ошибка', False)
except CommandError as e:
    check('restore: нет файла — ошибка', 'не найден' in str(e))

# 14. config.json не в архиве — текущий конфиг не тронут (+ пометка)
d14 = TMP / 'd14'
d14.mkdir()
(d14 / 'config.json').write_text('{"keep": true}', encoding='utf-8')
cfg14 = Config(path=str(d14 / 'config.json'))
no_cfg = TMP / 'no_cfg.zip'
with zipfile.ZipFile(no_cfg, 'w') as zf:
    zf.writestr('runtime.db', zip_read(dest9, 'runtime.db'))
rec14 = backup.restore_data(cfg14, no_cfg)
check('restore: config.json не в архиве — текущий не тронут',
      (d14 / 'config.json').read_text(encoding='utf-8') == '{"keep": true}')
check('restore: пометка про config.json в note',
      'config.json' in rec14.get('note', ''))
check('restore: runtime.db восстановлен', 'runtime.db' in rec14.get('restored', []))

print('--- restore_data: round-trip/.bak/zip-slip/ошибки ---')

# ---- CLI-уровень -----------------------------------------------------------

def run_cli(fn, ctx, args):
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            fn(ctx, args, None)
        return True, json.loads(buf.getvalue())
    except CommandError as e:
        return False, str(e)


# 15. _agent_backup: парсинг аргументов
ok15, msg15 = run_cli(_agent_backup, SN(config=cfg_for(d1)), [])
check('CLI backup: без аргументов — ошибка использования',
      not ok15 and 'Использование' in msg15)
ok15, msg15 = run_cli(_agent_backup, SN(config=cfg_for(d1)), ['a.zip', 'b.zip'])
check('CLI backup: два аргумента — ошибка использования',
      not ok15 and 'Использование' in msg15)

# 16. _agent_backup: успех — JSON-квитанция в stdout
dest16 = TMP / 'out16' / 'b.zip'
ok16, out16 = run_cli(_agent_backup, SN(config=cfg_for(d1)), [str(dest16)])
check('CLI backup: успех, квитанция ok', ok16 and out16.get('ok') is True)
check('CLI backup: путь в квитанции', out16.get('path') == str(dest16))
check('CLI backup: архив создан', dest16.is_file())

# 17. _agent_restore: парсинг аргументов + нет файла
ok17, msg17 = run_cli(_agent_restore, SN(config=cfg12), [])
check('CLI restore: без аргументов — ошибка использования',
      not ok17 and 'Использование' in msg17)
ok17, msg17 = run_cli(_agent_restore, SN(config=cfg12), [str(TMP / 'x.zip')])
check('CLI restore: нет файла — ошибка до гейта демона',
      not ok17 and 'не найден' in msg17)

# 18. Гейт restore «демон остановлен»: запущен / не отвечает / остановлен
_orig_call = agentd.client_call
try:
    # 18a. демон запущен → отказ (pid в сообщении)
    agentd.client_call = lambda cfg, op, params=None, timeout=15.0: {'pid': 321}
    ok18, msg18 = run_cli(_agent_restore, SN(config=cfg12), [str(dest9)])
    check('CLI restore: демон запущен — отказ',
          not ok18 and 'демон запущен' in msg18 and '321' in msg18)

    # 18b. демон не отвечает (generic CommandError) → «не удалось проверить»
    def _dead(cfg, op, params=None, timeout=15.0):
        raise CommandError('демон не отвечает на 127.0.0.1:8765')
    agentd.client_call = _dead
    ok18, msg18 = run_cli(_agent_restore, SN(config=cfg12), [str(dest9)])
    check('CLI restore: демон не отвечает — «не удалось проверить»',
          not ok18 and 'не удалось проверить' in msg18)

    # 18c. демон остановлен (SessionNotRunning) → восстановление проходит
    d18 = TMP / 'd18'
    d18.mkdir()
    cfg18 = Config(path=str(d18 / 'config.json'))

    def _stopped(cfg, op, params=None, timeout=15.0):
        raise agentd.SessionNotRunning('агент-сессия не запущена')
    agentd.client_call = _stopped
    ok18, out18 = run_cli(_agent_restore, SN(config=cfg18), [str(dest9)])
    check('CLI restore: демон остановлен — восстановление прошло',
          ok18 and out18.get('ok') is True)
    check('CLI restore: состояние восстановлено на диске',
          (d18 / 'config.json').read_text(encoding='utf-8')
          == '{"agent_port": 8765}')
finally:
    agentd.client_call = _orig_call

# 19. Диспетчер cmd_agent: роутит backup/restore; «Доступны» их перечисляет
from tg_cli import commands as commands19    # noqa: E402

dest19 = TMP / 'out19' / 'b.zip'
ctx19 = SN(config=cfg_for(d1), exit_code=0)
ok19, out19 = run_cli(commands19.cmd_agent, ctx19,
                      ['backup', str(dest19)])
check('dispatch: cmd_agent роутит backup', ok19 and out19.get('ok') is True
      and dest19.is_file())

# неизвестная субкоманда — cmd_agent ловит CommandError сам: конверт
# {"ok": false, "error": ...}, в «Доступны» есть backup и restore
ctx19b = SN(config=cfg_for(d1), exit_code=0)
ok19, out19 = run_cli(commands19.cmd_agent, ctx19b, ['no_such_sub'])
err19 = out19.get('error', '') if isinstance(out19, dict) else str(out19)
check('dispatch: неизвестная субкоманда перечисляет backup/restore',
      ok19 and out19.get('ok') is False
      and 'backup' in err19 and 'restore' in err19)

# restore через диспетчер при остановленном демоне
d19r = TMP / 'd19r'
d19r.mkdir()
cfg19r = Config(path=str(d19r / 'config.json'))
ctx19r = SN(config=cfg19r, exit_code=0)
_orig_call19 = agentd.client_call
try:
    def _stopped19(cfg, op, params=None, timeout=15.0):
        raise agentd.SessionNotRunning('агент-сессия не запущена')
    agentd.client_call = _stopped19
    ok19, out19 = run_cli(commands19.cmd_agent, ctx19r,
                          ['restore', str(dest9)])
    check('dispatch: cmd_agent роутит restore (демон остановлен)',
          ok19 and out19.get('ok') is True)
    check('dispatch: restore применил состояние',
          (d19r / 'config.json').read_text(encoding='utf-8')
          == '{"agent_port": 8765}')
finally:
    agentd.client_call = _orig_call19

print('--- CLI/dispatch: парсинг, гейт демона, роутинг ---')

# Итог
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}:')
    for f in FAILED:
        print(f'  - {f}')
    sys.exit(1)
print(f'ВСЁ ЗЕЛЁНОЕ: {TOTAL} проверок')

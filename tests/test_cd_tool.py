# -*- coding: utf-8 -*-
"""Юнит-тесты инструмента cd (п56): смена рабочей директории сессии.

Проверяет: cd_workdir (успех, относительный/абсолютный путь, ошибка
несуществующей папки, пустой path); execute('cd', ...) — диспетч;
_HARNESS_TOOL_NAMES содержит 'cd'; схема инструмента есть в
HARNESS_TOOL_SCHEMAS; демон: cd от админа меняет workdir, cd не от
админа — отказ, workdir сбрасывается к конфигу на рестарте;
п56.2: изоляция сессий (cd в одной сессии не влияет на другую).

Запуск: python test_cd_tool.py (cwd не важен).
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

from tg_cli import agentd, harness_tools
from tg_cli.config import Config
from tg_cli.harness_tools import ToolError, execute
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_cd_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

# Подкаталоги для тестов
SUB = TMP / 'subdir'
SUB.mkdir()
( TMP / 'file.txt').write_text('hello', encoding='utf-8')
( SUB / 'inner.txt').write_text('inner', encoding='utf-8')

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
CHAT = '100'

# 1. cd_workdir: успех, относительный путь
r = harness_tools.cd_workdir({'path': 'subdir'}, str(TMP))
data = json.loads(r)
check('cd_workdir: успех — ok=True', data.get('ok') is True)
check('cd_workdir: workdir — абсолютный путь от TMP/subdir',
      data.get('workdir') == str(SUB.resolve()))

# 2. cd_workdir: абсолютный путь
r = harness_tools.cd_workdir({'path': str(TMP)}, str(SUB))
data = json.loads(r)
check('cd_workdir: абсолютный путь — ok', data.get('ok') is True)
check('cd_workdir: workdir совпадает с TMP', data.get('workdir') == str(TMP.resolve()))

# 3. cd_workdir: ошибка — несуществующая папка
try:
    harness_tools.cd_workdir({'path': 'nonexistent'}, str(TMP))
    check('cd_workdir: несуществующая папка — ошибка', False)
except ToolError as e:
    check('cd_workdir: несуществующая папка — ошибка', 'не существует' in str(e))

# 4. cd_workdir: ошибка — пустой path
try:
    harness_tools.cd_workdir({'path': ''}, str(TMP))
    check('cd_workdir: пустой path — ошибка', False)
except ToolError as e:
    check('cd_workdir: пустой path — ошибка', 'не задан' in str(e))

# 5. cd_workdir: путь к файлу (не каталог) — ошибка
try:
    harness_tools.cd_workdir({'path': 'file.txt'}, str(TMP))
    check('cd_workdir: файл вместо каталога — ошибка', False)
except ToolError as e:
    check('cd_workdir: файл вместо каталога — ошибка', 'не существует' in str(e))

# 6. execute('cd', ...) — диспетч
r = execute('cd', {'path': str(SUB)}, str(TMP))
data = json.loads(r)
check('execute cd: диспетч работает', data.get('ok') is True)

# 7. TOOL_NAMES содержит 'cd'
check('TOOL_NAMES содержит cd', 'cd' in harness_tools.TOOL_NAMES)

# 8. HARNESS_TOOL_NAMES содержит 'cd'
check('HARNESS_TOOL_NAMES содержит cd', 'cd' in agentd.HARNESS_TOOL_NAMES)

# 9. Схема инструмента есть в HARNESS_TOOL_SCHEMAS
names = {s['function']['name'] for s in agentd.HARNESS_TOOL_SCHEMAS}
check('HARNESS_TOOL_SCHEMAS содержит cd', 'cd' in names)

# 10. Демон: cd от админа меняет workdir
def make_daemon(admin=True):
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID if admin else None,
                'harness': {'enabled': True, 'model': 'm',
                            'workdir': str(TMP)}}
    p = TMP / 'cfg.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    api = SimpleNamespace(sent=[], send_message=lambda *a, **k: None)
    ctx = SimpleNamespace(config=cfg, api=api)
    filt = {ADMIN_ID} if admin else set()
    return agentd.AgentDaemon(ctx, filt, 'allow'), api

d, api = make_daemon(admin=True)
d._turn_ctx._harness_is_admin = True
d._turn_ctx._harness_chat = CHAT
r = d._harness_tool('cd', {'path': str(SUB)})
check('демон: cd от админа — успех', json.loads(r).get('ok') is True)
check('демон: workdir обновился (в сессии)',
      d._core.harness.sessions.get(CHAT).workdir == str(SUB.resolve()))

# 11. Демон: cd не от админа — отказ
d2, _ = make_daemon(admin=False)
d2._turn_ctx._harness_is_admin = False
d2._turn_ctx._harness_chat = CHAT
try:
    d2._harness_tool('cd', {'path': str(SUB)})
    check('демон: cd не от админа — отказ', False)
except agentd.CommandError as e:
    check('демон: cd не от админа — отказ', 'администратору' in str(e))

# 12. Демон: workdir по умолчанию — из конфига (новый демон, ход без cd)
d3, _ = make_daemon(admin=True)
check('демон: workdir по умолчанию — из конфига',
      d3._harness_cwd() == str(TMP))

# 13. cd: относительный путь от текущего workdir
d4, _ = make_daemon(admin=True)
d4._turn_ctx._harness_is_admin = True
d4._turn_ctx._harness_chat = CHAT
r = d4._harness_tool('cd', {'path': 'subdir'})
check('демон: cd относительный путь — от текущего workdir',
      d4._core.harness.sessions.get(CHAT).workdir == str(SUB.resolve()))

# 14. Чтение файла после cd — из нового workdir
(SUB / 'after_cd.txt').write_text('new location', encoding='utf-8')
r = harness_tools.execute('read', {'path': 'after_cd.txt'}, str(SUB))
check('после cd: read находит файл в новом workdir', 'new location' in r)

# 15. п56.2: изоляция сессий — cd в одной сессии не влияет на другую
d5, _ = make_daemon(admin=True)
d5._turn_ctx._harness_is_admin = True
d5._turn_ctx._harness_chat = 'CHAT_A'
d5._harness_tool('cd', {'path': str(SUB)})
check('изоляция: сессия A — cd сработал',
      d5._core.harness.sessions.get('CHAT_A').workdir == str(SUB.resolve()))
d5._turn_ctx._harness_chat = 'CHAT_B'
check('изоляция: сессия B — дефолт из конфига (не смена A)',
      d5._harness_cwd() == str(TMP))
d5._harness_tool('cd', {'path': str(TMP)})
check('изоляция: сессия B — свой workdir',
      d5._core.harness.sessions.get('CHAT_B').workdir == str(TMP.resolve()))
d5._turn_ctx._harness_chat = 'CHAT_A'
check('изоляция: сессия A — смена не тронута',
      d5._core.harness.sessions.get('CHAT_A').workdir == str(SUB.resolve()))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ ({TOTAL})')
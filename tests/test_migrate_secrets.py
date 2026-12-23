# -*- coding: utf-8 -*-
"""Юнит-тесты скрипта миграции секретов migrate_secrets.py (корень
репозитория; п103 уровень 1, решение владельца 2026-12-23: миграция —
разовая админ-операция, демон на старте не мигрирует).

Проверяет: перенос plaintext (верхний уровень + вложенные поля),
плейсхолдеры пропускаются, идемпотентность, очистка config.json,
отчёт и коды возврата main(), отсутствие конфига (явный путь — rc=1,
дефолт — rc=0), пустой конфиг, keyring недоступен (SecretError —
миграция не выполнена, конфиг не тронут).

Запуск: python test_migrate_secrets.py (cwd не важен)."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Герметичность: тесты не трогают настоящий keyring ОС
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
os.environ.pop('TELEGRAM_BOT_TOKEN', None)   # env-токен не мешает

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import migrate_secrets
from tg_cli import secrets_store
from tg_cli.config import Config

TMP = Path(tempfile.gettempdir()) / 'tgcli_migrate_secrets'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0


def check(name, cond, out=''):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)
        if out:
            print(f'       вывод: {out.strip()[:200]}')


def quiet_main(argv):
    """main() скрипта с перехватом stdout: (rc, вывод)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = migrate_secrets.main(argv)
    return rc, buf.getvalue()


# 1. Перенос: верхний уровень + вложенные поля; плейсхолдер
#    пропускается; plaintext срезан; json чист
p = TMP / 'cfg1.json'
p.write_text(json.dumps({
    'token': '<Telegram bot API KEY>',        # плейсхолдер — не мигрируем
    'user_api_hash': 'a' * 32,
    'user_phone': '+79001112233',
    'harness': {'api_key': 'sk-123', 'model': 'm'},
}), encoding='utf-8')
store = secrets_store.MemoryStore()
moved = migrate_secrets.migrate(p, store=store)
check('migrate: перенесённые поля',
      sorted(moved) == ['harness_api_key', 'user_api_hash', 'user_phone'])
saved1 = json.loads(p.read_text(encoding='utf-8'))
check('migrate: плейсхолдер пропущен',
      store.get('token') is None
      and str(saved1['token']).startswith('<'))
check('migrate: hash в keyring', store.get('user_api_hash') == 'a' * 32)
check('migrate: телефон в keyring', store.get('user_phone') == '+79001112233')
check('migrate: вложенное поле (harness.api_key)',
      store.get('harness_api_key') == 'sk-123')
cfg_reload = Config(str(p))
check('migrate: plaintext срезан (data)',
      cfg_reload.data['user_api_hash'] is None
      and cfg_reload.data['harness']['api_key'] is None
      and cfg_reload.data['harness']['model'] == 'm')
check('migrate: в json-файле секретов нет',
      saved1['user_api_hash'] is None
      and saved1['user_phone'] is None
      and saved1['harness']['api_key'] is None)

# 2. Идемпотентность: второй прогон — мигрировать нечего
moved2 = migrate_secrets.migrate(p, store=store)
check('migrate: идемпотентно (второй прогон — нечего)', moved2 == [])

# 3. main(): отчёт и код возврата
p3 = TMP / 'cfg3.json'
p3.write_text(json.dumps({'token': 't3'}), encoding='utf-8')
rc, out = quiet_main(['--config', str(p3)])
check('main: rc=0 + отчёт о переносе',
      rc == 0 and 'В keyring перенесено: token' in out, out)
check('main: отметка об очистке конфига',
      'открытые тексты срезаны из config.json' in out, out)

# 4. Отсутствие конфига: явный путь — rc=1, дефолт — rc=0
rc, out = quiet_main(['--config', str(TMP / 'no_such.json')])
check('main: явный конфиг отсутствует — rc=1',
      rc == 1 and 'не найден' in out, out)
orig_default = migrate_secrets.DEFAULT_PATH
migrate_secrets.DEFAULT_PATH = TMP / 'no_default.json'
try:
    rc, out = quiet_main([])
    check('main: дефолтный конфиг отсутствует — rc=0 (нечего мигрировать)',
          rc == 0 and 'мигрировать нечего' in out, out)
finally:
    migrate_secrets.DEFAULT_PATH = orig_default

# 5. Пустой конфиг — мигрировать нечего
p5 = TMP / 'cfg5.json'
p5.write_text('{}', encoding='utf-8')
rc, out = quiet_main(['--config', str(p5)])
check('main: пустой конфиг — мигрировать нечего',
      rc == 0 and 'мигрировать нечего' in out, out)

# 6. keyring недоступен: SecretError — миграция не выполнена,
#    конфиг не тронут
class BrokenStore:
    def set(self, name, value):
        raise secrets_store.SecretError(
            'keyring не установлен: pip install keyring')


p6 = TMP / 'cfg6.json'
p6.write_text(json.dumps({'token': 't6'}), encoding='utf-8')
try:
    migrate_secrets.migrate(p6, store=BrokenStore())
    check('keyring сломан: migrate — SecretError', False)
except secrets_store.SecretError:
    check('keyring сломан: migrate — SecretError', True)
orig_ds = migrate_secrets.default_store
migrate_secrets.default_store = lambda: BrokenStore()
try:
    rc, out = quiet_main(['--config', str(p6)])
    check('keyring сломан: main — rc=1 + понятная ошибка',
          rc == 1 and 'pip install keyring' in out, out)
finally:
    migrate_secrets.default_store = orig_ds
cfg6 = Config(str(p6))
check('keyring сломан: конфиг не тронут (plaintext сохранён)',
      cfg6.data['token'] == 't6')

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
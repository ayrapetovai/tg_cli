# -*- coding: utf-8 -*-
"""Юнит-тесты скрипта очистки секретов migrate_secrets.py (корень
репозитория; п106, решение владельца 2026-12-24: секреты только
keyring — нетрывиальные значения переносятся в keyring, поля
удаляются из конфига).

Проверяет: перенос нетрывиальных значений (верхний уровень +
вложенные поля), удаление полей из файла (значения, null,
плейсхолдеры), сохранение несекретных полей, идемпотентность,
очистка без keyring (нечего переносить), отчёт и коды возврата
main(), отсутствие конфига (явный путь — rc=1, дефолт — rc=0),
битый конфиг, keyring недоступен при переносе (SecretError —
очистка не выполнена, конфиг не тронут).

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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import migrate_secrets
from tg_cli import jsonc, secrets_store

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


# 1. Перенос + удаление: нетрывиальные значения — в keyring, поля
#    удалены из файла; плейсхолдер и null — только удалены;
#    несекретные поля сохранены
p = TMP / 'cfg1.json'
p.write_text(json.dumps({
    'token': '<Telegram bot API KEY>',        # плейсхолдер — не мигрируем
    'user_api_hash': 'a' * 32,
    'user_phone': '+79001112233',
    'agent_auth': None,                       # null — только удаление
    'tts_voice': '42',                         # несекретное — сохраняется
    'harness': {'api_key': 'sk-123', 'model': 'm'},
}), encoding='utf-8')
store = secrets_store.MemoryStore()
moved, dropped = migrate_secrets.migrate(p, store=store)
check('migrate: перенесённые поля',
      sorted(moved) == ['harness_api_key', 'user_api_hash', 'user_phone'])
saved1 = json.loads(p.read_text(encoding='utf-8'))
check('migrate: hash в keyring', store.get('user_api_hash') == 'a' * 32)
check('migrate: телефон в keyring', store.get('user_phone') == '+79001112233')
check('migrate: вложенное поле (harness.api_key)',
      store.get('harness_api_key') == 'sk-123')
check('migrate: плейсхолдер не мигрирован', store.get('token') is None)
check('migrate: все секретные поля удалены из json',
      'token' not in saved1 and 'user_api_hash' not in saved1
      and 'user_phone' not in saved1 and 'agent_auth' not in saved1
      and 'api_key' not in saved1['harness'])
check('migrate: несекретные поля сохранены',
      saved1.get('tts_voice') == '42' and saved1['harness']['model'] == 'm')
check('migrate: отчёт удалённых путей',
      sorted(dropped) == ['agent_auth', 'harness.api_key', 'token',
                          'user_api_hash', 'user_phone'])

# 2. Идемпотентность: второй прогон — чистить нечего
moved2, dropped2 = migrate_secrets.migrate(p, store=store)
check('migrate: идемпотентно (второй прогон — нечего)',
      moved2 == [] and dropped2 == [])

# 3. main(): отчёт и код возврата
p3 = TMP / 'cfg3.json'
p3.write_text(json.dumps({'token': 't3', 'admins': ['42']}),
              encoding='utf-8')
rc, out = quiet_main(['--config', str(p3)])
check('main: rc=0 + отчёт о переносе',
      rc == 0 and 'В keyring перенесено: token' in out, out)
check('main: отчёт об удалении поля',
      'Из конфига удалены поля: token' in out, out)
saved3 = json.loads(p3.read_text(encoding='utf-8'))
check('main: admins сохранены', saved3.get('admins') == ['42'])

# 4. Отсутствие конфига: явный путь — rc=1, дефолт — rc=0
rc, out = quiet_main(['--config', str(TMP / 'no_such.json')])
check('main: явный конфиг отсутствует — rc=1',
      rc == 1 and 'не найден' in out, out)
orig_default = migrate_secrets.DEFAULT_PATH
migrate_secrets.DEFAULT_PATH = TMP / 'no_default.json'
try:
    rc, out = quiet_main([])
    check('main: дефолтный конфиг отсутствует — rc=0 (нечего чистить)',
          rc == 0 and 'нечего' in out, out)
finally:
    migrate_secrets.DEFAULT_PATH = orig_default

# 5. Пустой конфиг — чистить нечего; файл не перезаписан
p5 = TMP / 'cfg5.json'
p5.write_text('{}', encoding='utf-8')
rc, out = quiet_main(['--config', str(p5)])
check('main: пустой конфиг — чистить нечего',
      rc == 0 and 'чист' in out and 'секретных полей нет' in out, out)

# 5b. Только null-поля: очистка без ключа keyring (переносить
#     нечего — set не вызывается)
p5b = TMP / 'cfg5b.json'
p5b.write_text(json.dumps({'token': None, 'agent_auth': None}),
               encoding='utf-8')


class NoSetStore:
    """Хранилище, падающее на set (при null-полях он не вызывается)."""

    def set(self, name, value):
        raise AssertionError('set не должен вызываться при null-полях')


orig_ds5b = migrate_secrets.default_store
migrate_secrets.default_store = lambda: NoSetStore()
try:
    rc, out = quiet_main(['--config', str(p5b)])
finally:
    migrate_secrets.default_store = orig_ds5b
saved5b = json.loads(p5b.read_text(encoding='utf-8'))
check('main: null-поля удалены без записи в keyring',
      rc == 0 and 'token' not in saved5b and 'agent_auth' not in saved5b,
      out)

# 6. keyring недоступен при переносе: SecretError — очистка не
#    выполнена, конфиг не тронут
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
saved6 = json.loads(p6.read_text(encoding='utf-8'))
check('keyring сломан: конфиг не тронут (значение сохранено)',
      saved6.get('token') == 't6')

# 7. Битый конфиг — rc=1 + понятная ошибка, без падения
p7 = TMP / 'cfg7.json'
p7.write_text('{не json', encoding='utf-8')
rc, out = quiet_main(['--config', str(p7)])
check('main: битый JSON — rc=1', rc == 1 and 'битый JSON' in out, out)
p7b = TMP / 'cfg7b.json'
p7b.write_text('[]', encoding='utf-8')
rc, out = quiet_main(['--config', str(p7b)])
check('main: конфиг — не объект — rc=1',
      rc == 1 and 'не JSON-объект' in out, out)

# 8. п122: JSONC — удаление хирургическое (комментарии сохранённых
#    полей целы, комментарий удалённого поля — вместе с ним)
p8 = TMP / 'cfg8.jsonc'
p8.write_text('{\n  // токен бота\n  "token": "t8",\n'
              '  "admins": ["42"] // список\n}\n', encoding='utf-8')
rc, out = quiet_main(['--config', str(p8)])
out8 = p8.read_text(encoding='utf-8')
check('jsonc: хирургическое удаление — данные',
      rc == 0 and jsonc.loads(out8) == {'admins': ['42']}, out8)
check('jsonc: комментарий удалённого поля ушёл, соседний цел',
      '// токен бота' not in out8 and '// список' in out8, out8)

# 8b. несколько полей в одной строке — fallback полная перезапись
p8b = TMP / 'cfg8b.jsonc'
p8b.write_text('{"token": "t8b", "admins": ["1"]}', encoding='utf-8')
rc, out = quiet_main(['--config', str(p8b)])
out8b = p8b.read_text(encoding='utf-8')
check('jsonc: shared-line — fallback (валидно, токен удалён)',
      rc == 0 and json.loads(out8b) == {'admins': ['1']}, out8b)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

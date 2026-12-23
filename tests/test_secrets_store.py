# -*- coding: utf-8 -*-
"""Юнит-тесты хранилища секретов (п103 уровень 1, решение владельца
2026-12-23: секреты только через keyring, сервис tg-harness).

Проверяет: MemoryStore (round-trip/purge); default_store (хук
окружения TG_CLI_SECRETS_MEMORY → MemoryStore, кеш на процесс);
Config — чтение секрета (plaintext-легаси приоритетнее keyring),
сеттеры (только keyring, plaintext срезается из data и json),
migrate_secrets (однократность, идемпотентность, плейсхолдеры
пропускаются), secret_status, ensure_agent_auth, delete_secret,
clear_token, set_user_api (int-преобразование api_id),
KeyringStore без пакета keyring — понятный SecretError.

Запуск: python test_secrets_store.py (cwd не важен)."""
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

from tg_cli import secrets_store
from tg_cli.config import Config

TMP = Path(tempfile.gettempdir()) / 'tgcli_secrets_store'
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


# 1. MemoryStore: round-trip и purge
ms = secrets_store.MemoryStore()
check('memory: has — нет', not ms.has('token'))
check('memory: get — нет → None', ms.get('token') is None)
ms.set('token', '123:abc')
check('memory: set/get round-trip', ms.get('token') == '123:abc')
check('memory: has — есть', ms.has('token'))
ms.delete('token')
check('memory: delete', not ms.has('token'))
ms.set('a', '1')
ms.set('b', '2')
n = ms.purge()
check('memory: purge — число и очистка', n == 2 and not ms.has('a'))

# 2. default_store: хук окружения → MemoryStore; кеш на процесс
secrets_store._store = None
try:
    st = secrets_store.default_store()
    check('default_store: хук окружения → MemoryStore',
          isinstance(st, secrets_store.MemoryStore))
    st2 = secrets_store.default_store()
    check('default_store: кеш на процесс (тот же экземпляр)', st is st2)
finally:
    secrets_store._store = None

# 3. Config: чтение секрета — plaintext-легаси приоритетнее keyring
p = TMP / 'cfg1.json'
p.write_text(json.dumps({'token': 'plain-token-1',
                         'user_phone': '+79001112233'}),
             encoding='utf-8')
store = secrets_store.MemoryStore()
cfg = Config(str(p), secrets=store)
check('read: plaintext (легаси) приоритетнее', cfg.token == 'plain-token-1')
check('read: token_source — config', cfg.token_source == 'config')
store.set('token', 'keyring-token')
check('read: plaintext приоритетнее keyring', cfg.token == 'plain-token-1')
check('read: user_phone из plaintext', cfg.user_phone == '+79001112233')

# 4. set_token: только keyring + plaintext срезан (data и json)
cfg.set_token('new-token')
check('set_token: значение в keyring', store.get('token') == 'new-token')
check('set_token: plaintext срезан из data', cfg.data['token'] is None)
check('set_token: чтение из keyring', cfg.token == 'new-token')
check('set_token: token_source — keyring', cfg.token_source == 'keyring')
saved = json.loads(p.read_text(encoding='utf-8'))
check('set_token: в json-файле токена нет', saved['token'] is None)

# 5. migrate_secrets: plaintext → keyring, идемпотентно,
#    плейсхолдеры пропускаются
p2 = TMP / 'cfg2.json'
p2.write_text(json.dumps({
    'token': '<Telegram bot API KEY>',       # плейсхолдер — не мигрируем
    'user_api_hash': 'a' * 32,
    'harness': {'api_key': 'sk-123', 'model': 'm'},
}), encoding='utf-8')
store2 = secrets_store.MemoryStore()
cfg2 = Config(str(p2), secrets=store2)
moved = cfg2.migrate_secrets()
check('migrate: перенесённые поля',
      sorted(moved) == ['harness_api_key', 'user_api_hash'])
check('migrate: плейсхолдер пропущен',
      store2.get('token') is None and str(cfg2.data['token']).startswith('<'))
check('migrate: hash в keyring', store2.get('user_api_hash') == 'a' * 32)
check('migrate: plaintext срезан', cfg2.data['user_api_hash'] is None)
check('migrate: вложенное поле (harness.api_key)',
      store2.get('harness_api_key') == 'sk-123'
      and cfg2.data['harness']['api_key'] is None)
check('migrate: идемпотентно (второй прогон — нечего)',
      cfg2.migrate_secrets() == [])
saved2 = json.loads(p2.read_text(encoding='utf-8'))
check('migrate: в json-файле секретов нет',
      saved2['user_api_hash'] is None
      and saved2['harness']['api_key'] is None)

# 6. secret_status: keyring / placeholder / не задан
check('status: keyring', cfg2.secret_status('user_api_hash') == 'keyring')
check('status: placeholder', cfg2.secret_status('token') == 'placeholder')
check('status: не задан', cfg2.secret_status('websearch_api_key') is None)
check('status: легаси-конфиг', cfg.secret_status('user_phone') == 'config')

# 7. ensure_agent_auth: генерация в keyring, повтор — тот же токен
store3 = secrets_store.MemoryStore()
p3 = TMP / 'cfg3.json'
p3.write_text('{}', encoding='utf-8')
cfg3 = Config(str(p3), secrets=store3)
auth = cfg3.ensure_agent_auth()
check('agent_auth: сгенерирован и в keyring',
      bool(auth) and store3.get('agent_auth') == auth)
check('agent_auth: в json не пишется', cfg3.data['agent_auth'] is None)
check('agent_auth: повторный вызов — тот же', cfg3.ensure_agent_auth() == auth)

# 8. delete_secret / clear_token
cfg3.delete_secret('agent_auth')
check('delete_secret: удалён из keyring', store3.get('agent_auth') is None)
cfg3.set_token('t1')
cfg3.clear_token()
check('clear_token: удалён из keyring', store3.get('token') is None)

# 9. KeyringStore без пакета keyring — понятный SecretError
#    (sys.modules[name]=None → import бросает ImportError)
sys.modules['keyring'] = None
try:
    ks = secrets_store.KeyringStore()
    try:
        ks.get('token')
        check('keyring нет: get — понятная ошибка', False)
    except secrets_store.SecretError as e:
        check('keyring нет: get — ошибка с pip install keyring',
              'pip install keyring' in str(e))
    try:
        ks.set('token', 'x')
        check('keyring нет: set — ошибка', False)
    except secrets_store.SecretError:
        check('keyring нет: set — ошибка', True)
    # purge без keyring — SecretError (uninstall сообщит, не упадёт)
    try:
        ks.purge()
        check('keyring нет: purge — ошибка', False)
    except secrets_store.SecretError:
        check('keyring нет: purge — ошибка', True)
finally:
    sys.modules.pop('keyring', None)

# 10. Config без инъекции (default_store по окружению) + api/ключи
p4 = TMP / 'cfg4.json'
p4.write_text(json.dumps({'token': 'legacy-4'}), encoding='utf-8')
cfg4 = Config(str(p4))
check('Config default: хук окружения работает', cfg4.token == 'legacy-4')
cfg4.set_token('t4')
check('Config default: set_token через default_store',
      secrets_store.default_store().get('token') == 't4')
cfg4.set_user_api(12345, 'h' * 32)
check('user_api_id: int из keyring', cfg4.user_api_id == 12345)
check('user_api_hash: значение', cfg4.user_api_hash == 'h' * 32)
check('user_api: plaintext срезан',
      cfg4.data['user_api_id'] is None
      and cfg4.data['user_api_hash'] is None)
cfg4.set_harness_api_key('hk')
check('harness api_key: keyring', cfg4.harness_api_key == 'hk')
check('harness api_key: plaintext срезан',
      cfg4.data['harness']['api_key'] is None)
cfg4.set_websearch_api_key('ws-key')
check('websearch ключ: keyring', cfg4.harness_websearch_api_key == 'ws-key')
try:
    cfg4.set_secret('bogus', 'x')
    check('set_secret: неизвестное поле — ValueError', False)
except ValueError:
    check('set_secret: неизвестное поле — ValueError', True)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
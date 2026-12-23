# -*- coding: utf-8 -*-
"""Юнит-тесты хранилища секретов (п103 уровень 1 + п106, решения
владельца 2026-12-23/2026-12-24: секреты только через keyring,
сервис tg-harness; в схеме config.json секретных полей нет).

Проверяет: MemoryStore (round-trip/purge); default_store (хук
окружения TG_CLI_SECRETS_MEMORY → MemoryStore, кеш на процесс);
Config — чтение секрета только из keyring (plaintext-поля старых
конфигов игнорируются, env-переменная токена не читается — п106),
сеттеры (чистая запись в keyring, config.json не меняется),
secret_status, ensure_agent_auth, delete_secret, clear_token,
set_user_api (int-преобразование api_id), KeyringStore без пакета
keyring — понятный SecretError. Очистка легаси-полей из config.json —
скрипт migrate_secrets.py (корень репозитория): проверки в
tests/test_migrate_secrets.py.

Запуск: python test_secrets_store.py (cwd не важен)."""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Герметичность: тесты не трогают настоящий keyring ОС
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'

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

# 3. Config: чтение секрета — только keyring; plaintext-поля старых
#    конфигов игнорируются (п106: полей в схеме нет)
p = TMP / 'cfg1.json'
p.write_text(json.dumps({'token': 'plain-token-1',
                         'user_phone': '+79001112233'}),
             encoding='utf-8')
store = secrets_store.MemoryStore()
cfg = Config(str(p), secrets=store)
check('read: plaintext игнорируется (п106)', cfg.token is None)
check('read: user_phone plaintext игнорируется',
      cfg.user_phone is None)
check('read: секретных полей в схеме data нет',
      'token' not in cfg.data and 'user_phone' not in cfg.data)
store.set('token', 'keyring-token')
check('read: token из keyring', cfg.token == 'keyring-token')
check('read: token_source — keyring', cfg.token_source == 'keyring')
store.set('user_phone', '+79005554433')
check('read: user_phone из keyring', cfg.user_phone == '+79005554433')

# 3b. env-переменная токена не читается (п106: удаление ENV_TOKEN)
os.environ['TELEGRAM_BOT_TOKEN'] = 'env-token-1'
try:
    store_empty = secrets_store.MemoryStore()
    cfg_env = Config(str(p), secrets=store_empty)
    check('read: env-токен игнорируется (п106)', cfg_env.token is None)
    check('read: env-токен — token_source None',
          cfg_env.token_source is None)
finally:
    os.environ.pop('TELEGRAM_BOT_TOKEN', None)

# 4. set_token: чистая запись в keyring; config.json не меняется
cfg.set_token('new-token')
check('set_token: значение в keyring', store.get('token') == 'new-token')
check('set_token: чтение из keyring', cfg.token == 'new-token')
check('set_token: token_source — keyring', cfg.token_source == 'keyring')
saved = json.loads(p.read_text(encoding='utf-8'))
check('set_token: config.json не меняется (plaintext-поле легаси)',
      saved.get('token') == 'plain-token-1')

# 6. secret_status: keyring / не задан (п106: статусов config/
#    placeholder больше нет)
p2 = TMP / 'cfg2.json'
p2.write_text(json.dumps({'token': '<Telegram bot API KEY>'}),
              encoding='utf-8')
store2 = secrets_store.MemoryStore()
cfg2 = Config(str(p2), secrets=store2)
store2.set('harness_api_key', 'sk-123')
check('status: keyring', cfg2.secret_status('harness_api_key') == 'keyring')
check('status: плейсхолдер в конфиге — не задан (игнорируется)',
      cfg2.secret_status('token') is None)
check('status: не задан', cfg2.secret_status('websearch_api_key') is None)

# 7. ensure_agent_auth: генерация в keyring, повтор — тот же токен
store3 = secrets_store.MemoryStore()
p3 = TMP / 'cfg3.json'
p3.write_text('{}', encoding='utf-8')
cfg3 = Config(str(p3), secrets=store3)
auth = cfg3.ensure_agent_auth()
check('agent_auth: сгенерирован и в keyring',
      bool(auth) and store3.get('agent_auth') == auth)
check('agent_auth: поля в схеме data нет', 'agent_auth' not in cfg3.data)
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
check('Config default: plaintext игнорируется (п106)', cfg4.token is None)
cfg4.set_token('t4')
check('Config default: set_token через default_store',
      secrets_store.default_store().get('token') == 't4')
check('Config default: чтение — из keyring', cfg4.token == 't4')
cfg4.set_user_api(12345, 'h' * 32)
check('user_api_id: int из keyring', cfg4.user_api_id == 12345)
check('user_api_hash: значение', cfg4.user_api_hash == 'h' * 32)
check('user_api: полей в схеме data нет',
      'user_api_id' not in cfg4.data and 'user_api_hash' not in cfg4.data)
cfg4.set_harness_api_key('hk')
check('harness api_key: keyring', cfg4.harness_api_key == 'hk')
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

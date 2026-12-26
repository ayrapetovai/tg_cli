# -*- coding: utf-8 -*-
"""Юнит-тесты очистки секретов от остатков ввода в терминале (п125).

Баг-репорт установки (Linux, Python 3.14, 2026-12-26): токен бота
вставлен в терминал с маркерами bracketed paste (ESC[200~ … ESC[201~)
— getpass вернул строку с управляющими символами, strip() убрал лишь
края; мусор внутри попал в URL запроса — http.client InvalidURL
«URL can't contain control characters» уронил установщик на login
вместо понятной ошибки.

Проверяет:
  * sanitize_secret: маркеры bracketed paste и CSI-последовательности,
    управляющие символы, пробелы (краевые и внутренние); keep_ws=True
    (облачный пароль 2FA) пробелы сохраняет;
  * TelegramApi: токен чистится в __init__ (URL всегда чистый);
    «пустой после очистки» — понятный отказ;
  * транспорт: InvalidURL → TelegramError (без сети: валидация URL в
    putrequest — до соединения);
  * login: грязный токен в keyring — сохраняется чистая копия
    (самолечение);
  * установщик: токен/api_id/api_hash с остатками вставки → в keyring
    чистые копии.

Запуск: python test_secret_sanitize.py (cwd не важен).
"""
import builtins
import getpass as _getpass_mod
import json
import os
import sys
import tempfile
from pathlib import Path

# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение)
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import installer  # noqa: E402
from tg_cli.api import (TelegramApi, TelegramError,  # noqa: E402
                        sanitize_secret)
from tg_cli.commands import Context, cmd_login  # noqa: E402
from tg_cli.config import Config  # noqa: E402

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


CLEAN = '123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11'
DIRTY = '\x1b[200~' + CLEAN + '\x1b[201~'

# ---- 1. sanitize_secret ----------------------------------------------------

check('sanitize: чистый токен не тронут', sanitize_secret(CLEAN) == CLEAN)
check('sanitize: маркеры bracketed paste убраны',
      sanitize_secret(DIRTY) == CLEAN)
check('sanitize: пробелы (краевые и внутренние) убраны',
      sanitize_secret(' 12 34\n56 ') == '123456')
check('sanitize: управляющие символы убраны',
      sanitize_secret('12\x073\x1b\x7f:ABC') == '123:ABC')
check('sanitize: None/пустая строка → пустая',
      sanitize_secret(None) == '' and sanitize_secret('') == '')
check('sanitize: только пробелы/маркеры → пустая',
      sanitize_secret(' \t\n\x1b[200~ \x1b[201~') == '')
check('sanitize: keep_ws — пробелы сохранены, мусор убран',
      sanitize_secret('\x1b[200~a\x07b c\x1b[201~', keep_ws=True) == 'ab c')
check('sanitize: печатные юникод-символы сохранены',
      sanitize_secret('пароль123') == 'пароль123')

# ---- 2. TelegramApi: токен чистится в __init__ -----------------------------

api = TelegramApi(DIRTY)
check('TelegramApi: токен очищен в __init__', api.token == CLEAN)
check('TelegramApi: URL чистый (без управляющих и пробелов)',
      api.base_url == f'https://api.telegram.org/bot{CLEAN}')
try:
    TelegramApi(' \t\n\x1b[200~ \x1b[201~')
    check('TelegramApi: пустой после очистки — отказ', False)
except TelegramError as e:
    check('TelegramApi: пустой после очистки — отказ',
          'Пустой токен' in str(e))

# ---- 3. Транспорт: InvalidURL → TelegramError (без сети) --------------------

# Валидация URL в http.client.putrequest — до соединения: реальный
# urlopen бросает InvalidURL, не доходя до сокета (проверено на
# Python 3.12 и 3.14)
api2 = TelegramApi('x')
api2.base_url = 'http://127.0.0.1:1/bot\x07x'
try:
    api2.call('getMe')
    check('транспорт: InvalidURL → TelegramError', False)
except TelegramError as e:
    check('транспорт: InvalidURL → TelegramError', 'URL' in str(e))
except Exception:
    check('транспорт: InvalidURL → TelegramError', False)

# ---- 4. login: самолечение грязного токена в keyring ------------------------

TMP = Path(tempfile.gettempdir()) / 'tgcli_secret_sanitize'
if TMP.exists():
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)


class _FakeMeApi:
    def get_me(self):
        return {'id': 1, 'first_name': 'Бот', 'username': 'test_bot'}


class _UI:
    def __init__(self):
        self.msgs = []

    def success(self, t):
        self.msgs.append(str(t))

    def warn(self, t):
        self.msgs.append(str(t))

    def error(self, t):
        self.msgs.append(str(t))

    def print(self, t):
        self.msgs.append(str(t))

    def info(self, t):
        self.msgs.append(str(t))

    def dim(self, t):
        self.msgs.append(str(t))


cfg_path = TMP / 'config.json'
cfg_path.write_text(json.dumps({'owner_id': '42'}), encoding='utf-8')
cfg = Config(str(cfg_path))
cfg.set_token(DIRTY)   # остатки вставки в keyring — сценарий баг-репорта
ctx = Context(cfg)
ctx._api = _FakeMeApi()
ui = _UI()
cmd_login(ctx, [], ui)
check('login: грязный токен в keyring — сохранена чистая копия',
      cfg.token == CLEAN)
check('login: сообщение — уже залогинен',
      any('Уже залогинен' in m for m in ui.msgs))

# ---- 5. Установщик: чистые копии секретов в keyring -------------------------

_orig_input = builtins.input
_orig_getpass = _getpass_mod.getpass

# 5a. Токен бота с остатками вставки
cfg2_path = TMP / 'config_token.json'
cfg2_path.write_text(json.dumps({'owner_id': '42'}), encoding='utf-8')
cfg2 = Config(str(cfg2_path))
_getpass_mod.getpass = lambda prompt='': DIRTY
try:
    saved = installer._setup_bot_token(cfg2)
finally:
    _getpass_mod.getpass = _orig_getpass
check('установщик: токен — остатки вставки очищены',
      saved is True and cfg2.token == CLEAN)

# 5b. api_id (видимый prompt) и api_hash (скрытый) с остатками
cfg3_path = TMP / 'config_userapi.json'
cfg3_path.write_text(json.dumps({'owner_id': '42'}), encoding='utf-8')
cfg3 = Config(str(cfg3_path))
_inputs = iter(['\x1b[200~7777777\x1b[201~'])
builtins.input = lambda prompt='': next(_inputs)
_getpass_mod.getpass = lambda prompt='': (
    '\x1b[200~0123456789abcdef0123456789abcdef\x1b[201~')
try:
    installer._setup_user_api(cfg3)
finally:
    builtins.input = _orig_input
    _getpass_mod.getpass = _orig_getpass
check('установщик: api_id/api_hash — остатки вставки очищены',
      cfg3.user_api_id == 7777777
      and cfg3.user_api_hash == '0123456789abcdef0123456789abcdef')

# ---- сводка -----------------------------------------------------------------

print()
if FAILED:
    print(f'FAIL: {len(FAILED)} из {TOTAL}')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print(f'OK: {TOTAL}/{TOTAL}')

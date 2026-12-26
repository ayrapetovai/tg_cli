# -*- coding: utf-8 -*-
"""Юнит-тесты маскировки секретов в логах/истории (п103 уровень 0,
пункты в/г; решение владельца 2026-12-23) и списка защиты (пункт а).

Проверяет: паттерны mask_secret_line (бот-токен, api_hash 32-hex,
Bearer, key=value); _SecretMaskFilter в записях лога; schedule.json
и models/ в sensitive_targets; маскировку истории REPL (загрузка/
запись; история — в реестре runtime.db, таблица repl_history,
решение владельца 2026-12-25: history.txt упразднён).

Запуск: python test_secret_hygiene.py (cwd не важен)."""
import logging
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import logging_setup, repl, security
from tg_cli.config import Config, mask_secret_line
from tg_cli.runtime_store import RuntimeErrorStore

TMP = Path(tempfile.gettempdir()) / 'tgcli_secret_hygiene'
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


BOT_TOKEN = '123456789:AAHdqTcvCH1vGWJxfSeP5OF8speDs5Hid'
API_HASH = '0123456789abcdef0123456789abcdef'

# 1. mask_secret_line: паттерны
check('mask: бот-токен замаскирован',
      BOT_TOKEN not in mask_secret_line(f'token {BOT_TOKEN} here'))
check('mask: api_hash (32 hex) замаскирован',
      API_HASH not in mask_secret_line(f'hash {API_HASH} tail'))
check('mask: Bearer замаскирован',
      'Bearer [masked]' == mask_secret_line('Bearer ' + API_HASH))
check('mask: key=value — имя сохранено, значение замаскировано',
      mask_secret_line('api_key=supersecret123') == 'api_key=[masked]')
check('mask: вид token=<бот-токен>',
      mask_secret_line('token=' + BOT_TOKEN) == 'token=[masked]')
check('mask: обычный текст не тронут',
      mask_secret_line('обычная команда whoami exit=0')
      == 'обычная команда whoami exit=0')
check('mask: не-строка возвращена как есть', mask_secret_line(42) == 42)
check('mask: пустая строка возвращена как есть', mask_secret_line('') == '')

# 2. _SecretMaskFilter: записи лога (msg и строковые аргументы)
rec = logging.LogRecord('tg_cli', logging.INFO, __file__, 1,
                        f'code: curl -H "Bearer {API_HASH}"', None, None)
logging_setup._SecretMaskFilter().filter(rec)
check('filter: msg — Bearer-токен замаскирован',
      API_HASH not in rec.msg and 'Bearer [masked]' in rec.msg)
rec_args = logging.LogRecord('tg_cli', logging.INFO, __file__, 1,
                             'shell: %s', ('curl ' + BOT_TOKEN,), None)
logging_setup._SecretMaskFilter().filter(rec_args)
check('filter: строковый аргумент замаскирован',
      BOT_TOKEN not in rec_args.args[0])
rec_num = logging.LogRecord('tg_cli', logging.INFO, __file__, 1,
                            'count %d', (5,), None)
logging_setup._SecretMaskFilter().filter(rec_num)
check('filter: не-строковые аргументы не тронуты', rec_num.args == (5,))
# п121: строковые значения extra-полей тоже маскируются
rec_extra = logging.LogRecord('tg_cli', logging.INFO, __file__, 1,
                              'audit', None, None)
rec_extra.event = 'curl ' + BOT_TOKEN   # как в logger.info(…, extra=…)
logging_setup._SecretMaskFilter().filter(rec_extra)
check('filter: строковое extra-поле замаскировано (п121)',
      BOT_TOKEN not in rec_extra.event)

# 3. sensitive_targets: schedule.json + models/ (пункт а)
cfg_dir = TMP / 'cfg_a'
cfg_dir.mkdir()
(cfg_dir / 'config.json').write_text('{}', encoding='utf-8')
(cfg_dir / 'schedule.json').write_text('[]', encoding='utf-8')
(cfg_dir / 'models').mkdir()
cfg = Config(str(cfg_dir / 'config.json'))
targets = security.sensitive_targets(cfg)
names = {Path(str(t)).name for t in targets}
check('targets: schedule.json в списке', 'schedule.json' in names)
check('targets: models в списке', 'models' in names)
check('targets: config.json в списке', 'config.json' in names)

# 4. REPL-история: маскировка (пункт г) — история в реестре
# runtime.db (таблица repl_history; решение владельца 2026-12-25:
# history.txt упразднён)
hst = RuntimeErrorStore(TMP / 'hyg_rt.db')
secret_line = f'login {BOT_TOKEN}'
plain_line = 'whoami'
repl._HISTORY.clear()
repl._HISTORY.extend([secret_line, plain_line])
repl._save_history_list(hst)
saved = hst.history_all()
check('history: секретная строка замаскирована при записи',
      not any(BOT_TOKEN in s for s in saved) and plain_line in saved)
# легаси-запись с токеном в реестре — маскируется при загрузке
hst.history_sync([secret_line, plain_line])
repl._HISTORY.clear()
repl._load_history_into_list(hst)
check('history: легаси-секрет замаскирован при загрузке',
      BOT_TOKEN not in repl._HISTORY and plain_line in repl._HISTORY)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
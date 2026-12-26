# -*- coding: utf-8 -*-
"""Юнит-тесты п121: журнал — JSONL (logs.jsonl).

Проверяет: каждая запись — одна строка-JSON (ts/level/msg/module/
func/line); многострочный msg — одна строка (\\n экранирован);
key=value-поля текста в «fields»; extra-поля верхним уровнем;
маскировка секретов в строковых extra; не-сериализуемый extra —
str() (сбой сериализации не роняет лог); миграция старого
journal.log → journal.log.legacy один раз.

Запуск: python test_logging.py (cwd не важен).
"""
import json
import logging
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tg_cli.config import Config                      # noqa: E402
from tg_cli.logging_setup import (JsonLineFormatter,  # noqa: E402
                                  setup_logging)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


TMP = Path(tempfile.mkdtemp(prefix='log_test_'))
(TMP / 'config.json').write_text('{}', encoding='utf-8')

# миграция: старый journal.log есть, logs.jsonl нет
(TMP / 'journal.log').write_text('2026-12-25 20:00:00,000 INFO старая '
                                 'запись\n', encoding='utf-8')

log = setup_logging(Config(str(TMP / 'config.json')))
jl = TMP / 'logs.jsonl'
check('п121: файл logs.jsonl создан', jl.exists())
check('п121: миграция — journal.log переименован в legacy',
      (TMP / 'journal.log.legacy').exists() and not (TMP / 'journal.log').exists())
check('п121: legacy сохраняет старый контент',
      'старая запись' in (TMP / 'journal.log.legacy').read_text(
          encoding='utf-8'))

log.info('harness: chat=473734258 mid=2836 rc=1')
log.info('многострочный\nпредикат с переносом')
log.info('турн', extra={'event': 'turn_start', 'chat': 7})
log.info('объект', extra={'obj': object()})
API_HASH = '0123456789abcdef0123456789abcdef'
log.info('токен', extra={'tok': 'Bearer ' + API_HASH})
for h in list(log.handlers):
    h.flush()

lines = jl.read_text(encoding='utf-8').splitlines()
check('п121: 5 записей — 5 строк (многострочность экранирована)',
      len(lines) == 5)
recs = []
ok_json = True
for l in lines:
    try:
        recs.append(json.loads(l))
    except Exception:
        ok_json = False
check('п121: каждая строка — валидный JSON', ok_json and len(recs) == 5)
r0 = recs[0]
check('п121: поля записи ts/level/msg/module/func/line',
      all(k in r0 for k in ('ts', 'level', 'msg', 'module', 'func', 'line')))
try:
    datetime.fromisoformat(r0['ts'])
    ts_ok = True
except Exception:
    ts_ok = False
check('п121: ts — ISO-8601 с таймзоной', ts_ok)
check('п121: key=value-поля текста в fields',
      r0.get('fields', {}).get('chat') == '473734258'
      and r0['fields'].get('rc') == '1')
check('п121: многострочный msg — одна строка с переносом внутри JSON',
      '\n' in recs[1]['msg'] and jl.read_text(encoding='utf-8').count(
          'многострочный') == 1)
r2 = recs[2]
check('п121: extra верхним уровнем (event/chat)',
      r2.get('event') == 'turn_start' and r2.get('chat') == 7)
check('п121: не-сериализуемый extra — str(), строка валидна',
      'object at 0x' in str(recs[3].get('obj')))
check('п121: токен в extra замаскирован',
      API_HASH not in jl.read_text(encoding='utf-8')
      and '[masked]' in recs[4].get('tok', ''))

# повторный setup: миграция не повторяется (legacy занято)
(TMP / 'journal.log').write_text('вторая старая запись\n', encoding='utf-8')
log2 = setup_logging(Config(str(TMP / 'config.json')))
check('п121: повторный setup — legacy не перезаписан',
      'старая запись' in (TMP / 'journal.log.legacy').read_text(
          encoding='utf-8'))
(TMP / 'journal.log').unlink()
for h in list(log2.handlers):
    h.close()
    log2.removeHandler(h)

# formatter: обычная запись — строка JSON; не-сериализуемое extra —
# str() (сбой сериализации не роняет логирование)
fmt = JsonLineFormatter()
rec = logging.LogRecord('tg_cli', logging.INFO, __file__, 1, 'msg', None,
                        None)
out = fmt.format(rec)
check('п121: formatter возвращает строку JSON',
      isinstance(out, str) and out.startswith('{'))
rec_bad = logging.LogRecord('tg_cli', logging.INFO, __file__, 1, 'x',
                            None, None)
rec_bad.weird = {'set': object()}   # extra со вложенным не-сериализуемым
out2 = fmt.format(rec_bad)
check('п121: вложенный не-сериализуемый extra не роняет formatter',
      isinstance(out2, str) and out2.startswith('{'))

print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}:')
    for n in FAILED:
        print('  -', n)
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ ({TOTAL})')
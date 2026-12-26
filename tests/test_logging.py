# -*- coding: utf-8 -*-
"""Юнит-тесты п121: журнал — JSONL (logs.jsonl).

Проверяет: миграция СТАРОГО журнала — конвертация journal.log* в
JSONL и запись в НАЧАЛО logs.jsonl (логи непрерывны: ротации в
хронологическом порядке, многострочные записи склеены, ts
сконвертирован в ISO-8601, секреты замаскированы, исходники
удалены после проверки; если logs.jsonl уже есть — пустой или
с существующими записями — старые записи ставятся ПЕРЕД его
содержимым); формат новых записей — каждая строка валидный JSON
(ts/level/msg/module/func/line), многострочный msg экранирован,
key=value-поля в fields, extra верхним уровнем, маскировка
секретов, не-сериализуемый extra — str(); formatter устойчив.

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


BOT_TOKEN = '123456789:AAHdqTcvCH1vGWJxfSeP5OF8speDs5Hid'
API_HASH = '0123456789abcdef0123456789abcdef'

# ---------------------------------------------------------------- блок 1:
# миграция — конвертация старого журнала в НАЧАЛО logs.jsonl
TMP = Path(tempfile.mkdtemp(prefix='log_test_'))
(TMP / 'config.json').write_text('{}', encoding='utf-8')
# ротация (старая): сирота без таймстампа + обычная запись
(TMP / 'journal.log.2').write_text(
    'сирота без таймстампа\n'
    '2026-12-25 19:00:00,000 INFO запись из ротации\n',
    encoding='utf-8')
# текущий journal.log: многострочная запись + key=value + токен
(TMP / 'journal.log').write_text(
    '2026-12-25 20:00:00,000 INFO старая запись\n'
    '  продолжение многострочного\n'
    '2026-12-25 20:00:01,500 WARNING chat=42 msg=ok\n'
    f'2026-12-25 20:00:02,000 ERROR токен {BOT_TOKEN}\n',
    encoding='utf-8')

log = setup_logging(Config(str(TMP / 'config.json')))
jl = TMP / 'logs.jsonl'
check('п121: файл logs.jsonl создан', jl.exists())
log.info('новая запись после миграции')
for h in list(log.handlers):
    h.flush()
lines = jl.read_text(encoding='utf-8').splitlines()
check('п121: 5 конвертированных + 1 новая = 6 строк', len(lines) == 6)
recs = []
ok_json = True
for l in lines:
    try:
        recs.append(json.loads(l))
    except Exception:
        ok_json = False
check('п121: каждая строка — валидный JSON', ok_json and len(recs) == 6)
check('п121: порядок хронологический — ротация (с сиротой) первые',
      recs[0].get('ts') is None and recs[0]['msg'] == 'сирота без таймстампа'
      and recs[1]['msg'] == 'запись из ротации')
check('п121: ts ротации сконвертирован в ISO-8601',
      recs[1]['ts'].startswith('2026-12-25T19:00:00'))
check('п121: многострочная старая запись — одна запись (\\n внутри)',
      recs[2]['msg'] == 'старая запись\n  продолжение многострочного')
check('п121: key=value-поля старой записи в fields',
      recs[3].get('fields', {}).get('chat') == '42')
check('п121: токен в старой записи замаскирован',
      BOT_TOKEN not in recs[4]['msg'] and '[masked]' in recs[4]['msg'])
check('п121: непрерывность — новая запись ПОСЛЕ старых в том же файле',
      recs[5]['msg'] == 'новая запись после миграции')
check('п121: у конвертированных записей нет module, у новой есть',
      'module' not in recs[1] and 'module' in recs[5])
check('п121: источники удалены после проверенной конвертации',
      not (TMP / 'journal.log').exists()
      and not (TMP / 'journal.log.2').exists())
for h in list(log.handlers):
    h.close()
    log.removeHandler(h)

# ---------------------------------------------------------------- блок 2:
# формат НОВЫХ записей (чистый каталог, без старого журнала)
TMP2 = Path(tempfile.mkdtemp(prefix='log_test2_'))
(TMP2 / 'config.json').write_text('{}', encoding='utf-8')
log = setup_logging(Config(str(TMP2 / 'config.json')))
jl2 = TMP2 / 'logs.jsonl'
log.info('harness: chat=473734258 mid=2836 rc=1')
log.info('многострочный\nпредикат с переносом')
log.info('турн', extra={'event': 'turn_start', 'chat': 7})
log.info('объект', extra={'obj': object()})
log.info('токен', extra={'tok': 'Bearer ' + API_HASH})
for h in list(log.handlers):
    h.flush()
lines = jl2.read_text(encoding='utf-8').splitlines()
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
      '\n' in recs[1]['msg'] and jl2.read_text(encoding='utf-8').count(
          'многострочный') == 1)
r2 = recs[2]
check('п121: extra верхним уровнем (event/chat)',
      r2.get('event') == 'turn_start' and r2.get('chat') == 7)
check('п121: не-сериализуемый extra — str(), строка валидна',
      'object at 0x' in str(recs[3].get('obj')))
check('п121: токен в extra замаскирован',
      API_HASH not in jl2.read_text(encoding='utf-8')
      and '[masked]' in recs[4].get('tok', ''))

# ---------------------------------------------------------------- блок 3:
# миграция при уже существующем logs.jsonl: пустой (создан CLI-вызовом
# до демона) и непустой (уже есть новые записи) — старый журнал всё
# равно конвертируется, записи ставятся ПЕРЕД существующим содержимым
# 3a: пустой logs.jsonl + journal.log
TMP3 = Path(tempfile.mkdtemp(prefix='log_test3_'))
(TMP3 / 'config.json').write_text('{}', encoding='utf-8')
(TMP3 / 'logs.jsonl').write_text('', encoding='utf-8')
(TMP3 / 'journal.log').write_text(
    '2026-12-25 21:00:00,000 INFO запись старого журнала\n',
    encoding='utf-8')
log3 = setup_logging(Config(str(TMP3 / 'config.json')))
jl3 = TMP3 / 'logs.jsonl'
recs3 = [json.loads(l) for l in jl3.read_text(encoding='utf-8').splitlines()]
check('п121: пустой logs.jsonl — старый журнал конвертирован',
      len(recs3) == 1 and recs3[0]['msg'] == 'запись старого журнала')
check('п121: источник удалён (3a)', not (TMP3 / 'journal.log').exists())
for h in list(log3.handlers):
    h.close()
    log3.removeHandler(h)

# 3b: непустой logs.jsonl + journal.log — старые записи ставятся
# ПЕРЕД существующим содержимым
TMP4 = Path(tempfile.mkdtemp(prefix='log_test4_'))
(TMP4 / 'config.json').write_text('{}', encoding='utf-8')
(TMP4 / 'logs.jsonl').write_text(
    json.dumps({'ts': '2026-12-26T00:00:00.000+03:00', 'level': 'INFO',
                'msg': 'существующая запись'}, ensure_ascii=False) + '\n',
    encoding='utf-8')
(TMP4 / 'journal.log').write_text(
    '2026-12-25 21:00:00,000 INFO запись старого журнала\n',
    encoding='utf-8')
log4 = setup_logging(Config(str(TMP4 / 'config.json')))
jl4 = TMP4 / 'logs.jsonl'
recs4 = [json.loads(l) for l in jl4.read_text(encoding='utf-8').splitlines()]
check('п121: непустой logs.jsonl — старые записи ставятся ПЕРЕД',
      len(recs4) == 2 and recs4[0]['msg'] == 'запись старого журнала'
      and recs4[1]['msg'] == 'существующая запись')
check('п121: источник удалён (3b)', not (TMP4 / 'journal.log').exists())
for h in list(log4.handlers):
    h.close()
    log4.removeHandler(h)

# ---------------------------------------------------------------- блок 4:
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

# -*- coding: utf-8 -*-
"""Интеграционные тесты Config ↔ JSONC (п122, решения владельца
2026-12-26): однократная миграция config.json → config.jsonc (Д1 —
только путь по умолчанию, без кода обратной совместимости), чтение
JSONC, хирургическая запись с сохранением комментариев (Д3),
автокомментарий нового поля, «файл не тронут без изменений»,
ремонт битого файла, CRLF/BOM, whitelist_add с комментариями.

Запуск: python test_config_jsonc.py (cwd не важен).
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tg_cli.config as config_mod  # noqa: E402
from tg_cli.config import Config  # noqa: E402
from tg_cli import jsonc, secrets_store  # noqa: E402

FAILED = []
TOTAL = 0


def check(name, cond, debug=None):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)
        if debug is not None:
            print(f'       подробно: {debug!r}')


TMP = Path(tempfile.gettempdir()) / 'tgcli_config_jsonc'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

ORIG_DEFAULT = config_mod.DEFAULT_PATH


def patched_default(base):
    """DEFAULT_PATH → base/'config.jsonc' (возвращает путь)."""
    config_mod.DEFAULT_PATH = base / 'config.jsonc'
    return config_mod.DEFAULT_PATH


def new_cfg(path=None):
    return Config(path=path, secrets=secrets_store.MemoryStore())


# 0. Имя пути по умолчанию (Д1)
check('DEFAULT_PATH — config.jsonc',
      ORIG_DEFAULT.name == 'config.jsonc', ORIG_DEFAULT.name)

# 1. Миграция: config.json есть, config.jsonc нет → переименование
d1 = TMP / 'm1'
d1.mkdir()
(d1 / 'config.json').write_text('{"backend": "user"}\n',
                                encoding='utf-8')
dp = patched_default(d1)
cfg = new_cfg(None)
check('миграция: .jsonc создан', dp.is_file())
check('миграция: .json переименован (не остался)',
      not (d1 / 'config.json').exists())
check('миграция: содержимое сохранено',
      cfg.data['backend'] == 'user', cfg.data['backend'])
check('миграция: файл — байт-в-байт старый',
      dp.read_text(encoding='utf-8') == '{"backend": "user"}\n')

# 2. Оба файла: .jsonc приоритетнее, .json не тронут
d2 = TMP / 'm2'
d2.mkdir()
(d2 / 'config.jsonc').write_text('{"backend": "bot"}\n',
                                 encoding='utf-8')
(d2 / 'config.json').write_text('{"backend": "user"}\n',
                                encoding='utf-8')
patched_default(d2)
cfg = new_cfg(None)
check('оба файла: .jsonc приоритетнее', cfg.data['backend'] == 'bot')
check('оба файла: .json не тронут',
      (d2 / 'config.json').read_text(encoding='utf-8')
      == '{"backend": "user"}\n')

# 3. Кастомный путь: миграции нет (даже если рядом есть .json)
d3 = TMP / 'm3'
d3.mkdir()
custom = d3 / 'config.json'
custom.write_text('{"backend": "user"}', encoding='utf-8')
patched_default(d3)
cfg = new_cfg(custom)
check('кастомный путь: .json не тронут', custom.is_file())
check('кастомный путь: .jsonc не создан',
      not (d3 / 'config.jsonc').exists())
check('кастомный путь: данные прочитаны', cfg.data['backend'] == 'user')

# 4. Чтение JSONC: комментарии терпятся, значения читаются
d4 = TMP / 'read'
d4.mkdir()
p4 = d4 / 'config.jsonc'
p4.write_text('{\n  // бэкенд\n  "backend": "user",\n'
              '  "msg_colors": false // цвет выкл\n}\n',
              encoding='utf-8')
cfg = new_cfg(p4)
check('чтение JSONC: значения', cfg.data['backend'] == 'user'
      and cfg.data['msg_colors'] is False)

# 5. save: хирургия — комментарий сохранён, значение заменено.
#    ВНИМАНИЕ: self.data всегда содержит полную схему (дефолты __init__)
#    → отсутствующие в файле ключи добавляются с автокомментарием
#    (прежнее поведение save(): json.dump полной схемы сохранено)
cfg.data['backend'] = 'bot'
cfg.save()
out = p4.read_text(encoding='utf-8')
check('save: значение заменено', cfg.data['backend'] == 'bot'
      and '"backend": "bot"' in out, out[:200])
check('save: комментарий строки сохранён', '// бэкенд' in out, out[:200])
check('save: inline-комментарий сохранён', '// цвет выкл' in out,
      out[:200])
check('save: исходные члены на месте (запятая после последнего — '
      'для достройки схемы)',
      out.startswith('{\n  // бэкенд\n  "backend": "bot",\n'
                     '  "msg_colors": false, // цвет выкл\n'), out[:200])
check('save: достроенные ключи — с автокомментарием',
      '"agent_port": 8765' in out and 'добавлено' in out, out[:300])

# 6. save: новое поле — автокомментарий «добавлено <дата>»
cfg.data['brand_new'] = 42
cfg.save()
out = p4.read_text(encoding='utf-8')
check('save: новое поле — автокомментарий',
      'добавлено' in out and '"brand_new": 42' in out, out)
check('save: новое поле — данные валидны',
      jsonc.loads(out)['brand_new'] == 42, out)
check('save: старые комментарии живы', '// бэкенд' in out, out)

# 7. save без изменений — файл не тронут (байт-в-байт)
before = p4.read_bytes()
cfg.save()
check('save: без изменений — файл не тронут',
      p4.read_bytes() == before)

# 8. save: битый файл — полная перезапись (ремонт)
d8 = TMP / 'broken'
d8.mkdir()
p8 = d8 / 'config.jsonc'
p8.write_text('{мусор', encoding='utf-8')
cfg = new_cfg(p8)   # load терпим → дефолты
check('битый файл: load не упал (дефолты)',
      cfg.data['backend'] == 'bot')
cfg.data['backend'] = 'user'
cfg.save()
out8 = p8.read_text(encoding='utf-8')
check('битый файл: save — ремонт (валидный JSON)',
      json.loads(out8)['backend'] == 'user', out8)

# 9. save: файла нет — создание (json.dump, без комментариев)
d9 = TMP / 'fresh'
d9.mkdir()
p9 = d9 / 'config.jsonc'
cfg = new_cfg(p9)
cfg.save()
check('нет файла: создан валидный JSON',
      json.loads(p9.read_text(encoding='utf-8'))['backend'] == 'bot')

# 10. CRLF: сохранение переводов строк при правке
d10 = TMP / 'crlf'
d10.mkdir()
p10 = d10 / 'config.jsonc'
p10.write_text('{\r\n  // заметка\r\n  "backend": "bot",\r\n'
               '  "msg_colors": true\r\n}\r\n', encoding='utf-8')
cfg = new_cfg(p10)
cfg.data['backend'] = 'user'
cfg.save()
out10 = p10.read_bytes()
txt10 = out10.decode('utf-8')
check('CRLF: правка — CRLF сохранён',
      b'\r\n' in out10 and '// заметка' in txt10
      and '"backend": "user"' in txt10, out10)
check('CRLF: результат валиден',
      jsonc.loads(txt10)['backend'] == 'user')

# 11. BOM: чтение терпимо
d11 = TMP / 'bom'
d11.mkdir()
p11 = d11 / 'config.jsonc'
p11.write_text('\ufeff{"backend": "user"}', encoding='utf-8')
cfg = new_cfg(p11)
check('BOM: чтение терпимо', cfg.data['backend'] == 'user')

# 12. «несколько полей в строке»: чтение работает, save — полная
#     перезапись (fallback; корректность важнее комментариев)
d12 = TMP / 'shared'
d12.mkdir()
p12 = d12 / 'config.jsonc'
p12.write_text('{"backend": "bot", "msg_colors": true}',
               encoding='utf-8')
cfg = new_cfg(p12)
check('shared-line: чтение работает', cfg.data['backend'] == 'bot')
cfg.data['backend'] = 'user'
cfg.save()
out12 = p12.read_text(encoding='utf-8')
check('shared-line: save — fallback (валидный JSON, значение)',
      json.loads(out12)['backend'] == 'user', out12)

# 13. whitelist_add: список заменён, комментарии сохранены
d13 = TMP / 'wl'
d13.mkdir()
p13 = d13 / 'config.jsonc'
p13.write_text('{\n  // белый список агент-сессии\n'
               '  "agent_allow": ["1"],\n  "backend": "bot"\n}\n',
               encoding='utf-8')
cfg = new_cfg(p13)
ok, allow = cfg.whitelist_add('42')
out13 = p13.read_text(encoding='utf-8')
check('whitelist_add: ok + состав', ok is True and allow == ['1', '42'],
      (ok, allow))
check('whitelist_add: комментарий сохранён', '// белый список' in out13,
      out13)
check('whitelist_add: данные валидны',
      jsonc.loads(out13)['agent_allow'] == ['1', '42'], out13)
ok2, _ = cfg.whitelist_add('42')
check('whitelist_add: дубль — no-op', ok2 is False)

# 14. вложенная секция harness: замена значения — комментарий внутри
#     секции сохранён
d14 = TMP / 'harness'
d14.mkdir()
p14 = d14 / 'config.jsonc'
p14.write_text('{\n  "backend": "bot",\n  "harness": {\n'
               '    // включение харнеса\n    "enabled": false,\n'
               '    "model": "m"\n  }\n}\n', encoding='utf-8')
cfg = new_cfg(p14)
cfg.data['harness']['enabled'] = True
cfg.save()
out14 = p14.read_text(encoding='utf-8')
check('harness: вложенная замена — данные',
      jsonc.loads(out14)['harness']['enabled'] is True, out14)
check('harness: комментарий внутри секции сохранён',
      '// включение харнеса' in out14 and '// белый' not in out14, out14)

# 15. ключ вне схемы: load игнорирует, save вычищает (как и до п122)
d15 = TMP / 'legacy'
d15.mkdir()
p15 = d15 / 'config.jsonc'
p15.write_text('{"backend": "bot", "files": {"a": 1}}\n',
               encoding='utf-8')
cfg = new_cfg(p15)
check('вне схемы: load игнорирует неизвестный ключ',
      'files' not in cfg.data)
cfg.save()
out15 = p15.read_text(encoding='utf-8')
check('вне схемы: save вычистил ключ', 'files' not in jsonc.loads(out15),
      out15)

# 16. удаление ключа из data — хирургия с комментариями
d16 = TMP / 'del'
d16.mkdir()
p16 = d16 / 'config.jsonc'
p16.write_text('{\n  // бэкенд\n  "backend": "bot",\n'
               '  "tts_voice": null\n}\n', encoding='utf-8')
cfg = new_cfg(p16)
del cfg.data['tts_voice']
cfg.save()
out16 = p16.read_text(encoding='utf-8')
check('удаление: ключ ушёл, комментарий бэкенда цел',
      'tts_voice' not in jsonc.loads(out16) and '// бэкенд' in out16,
      out16)

config_mod.DEFAULT_PATH = ORIG_DEFAULT

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ПРОШЛИ ({TOTAL})')

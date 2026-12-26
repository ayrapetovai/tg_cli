# -*- coding: utf-8 -*-
"""Юнит-тесты JSONC-модуля (п122, решения владельца 2026-12-26):
чтение (комментарии // и /* */, trailing commas, ошибки с номером
строки), round-trip байт-в-байт, хирургическая запись с сохранением
комментариев (set/delete/add), автокомментарий новых полей,
CRLF/LF, отказ точечной правки для «несколько полей в строке».

Запуск: python test_jsonc.py (cwd не важен).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.jsonc import Document, JsoncError, loads, sync_text  # noqa: E402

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


def raises(fn, *a, **kw):
    """JsoncError — True; иначе False (с текстом)."""
    try:
        fn(*a, **kw)
    except JsoncError:
        return True
    except Exception as e:                      # noqa: BLE001
        print(f'       не JsoncError: {e!r}')
        return False
    return False


# 1. Чтение: обычный JSON (обратная совместимость) и комментарии
plain = '{"a": 1, "b": [1, 2], "c": {"d": null}}'
check('чтение: обычный JSON', loads(plain) == {'a': 1, 'b': [1, 2],
                                              'c': {'d': None}})

BASE = '''{
  // ключ записки
  "alpha": 1,
  "beta": {
    // вложенная заметка
    "gamma": "x" // inline
  },
  "delta": [1, 2] // массив
}
'''
base_data = {'alpha': 1, 'beta': {'gamma': 'x'}, 'delta': [1, 2]}
check('чтение: комментарии // (строка, inline, после запятой)',
      loads(BASE) == base_data, loads(BASE))

block = '''{
  /* множественный
     комментарий */
  "a": 1 /* хвост */,
  "b": 2
}
'''
check('чтение: /* */ однострочный и многострочный',
      loads(block) == {'a': 1, 'b': 2})

strings = ('{ // коммент\n"a": "// не коммент \\"//\\\"", '
           '"b": 2 // реальный\n}')
check('чтение: // внутри строк не вырезается; экранированные кавычки',
      loads(strings) == {'a': '// не коммент "//"', 'b': 2},
      loads(strings))

trail_obj = '{"a": 1, "b": 2,}'
trail_arr = '{"a": [1, 2,]}'
check('чтение: trailing comma (объект/массив) — терпится',
      loads(trail_obj) == {'a': 1, 'b': 2}
      and loads(trail_arr) == {'a': [1, 2]})

# 2. Ошибки: JsoncError с номером строки
check('ошибка: незакрытая строка',
      raises(Document.parse, '{"a": "x}'))
check('ошибка: незакрытый /* */',
      raises(Document.parse, '{"a": 1 /* x}'))
check('ошибка: пропущена запятая между членами',
      raises(Document.parse, '{"a": 1 "b": 2}'))
check('ошибка: мусор после объекта',
      raises(Document.parse, '{"a": 1} x'))
check('ошибка: верхний уровень не объект',
      raises(Document.parse, '[1, 2]'))
check('ошибка: недопустимый литерал',
      raises(Document.parse, '{"a": tru}'))
check('ошибка: ключ не строка',
      raises(Document.parse, '{a: 1}'))
try:
    Document.parse('{\n"a": 1,\n"b": x\n}')
except JsoncError as e:
    check('ошибка: номер строки (строка 3)', e.line == 3, e.line)
else:
    check('ошибка: номер строки (строка 3)', False, 'не бросило')

# 3. Round-trip: без правок — байт-в-байт
check('round-trip: без правок — байт-в-байт (комментарии)',
      Document.parse(BASE).dumps() == BASE)
crlf = '{\r\n  // заметка\r\n  "a": 1\r\n}\r\n'
check('round-trip: CRLF — байт-в-байт',
      Document.parse(crlf).dumps() == crlf)
check('round-trip: data после parse',
      Document.parse(BASE).data == base_data)

# 4. set: замена значения с сохранением комментариев соседей
doc = Document.parse(BASE)
doc.set(['alpha'], 2)
out = doc.dumps()
check('set: значение заменено', doc.data['alpha'] == 2)
check('set: комментарий соседа сохранён', '// ключ записки' in out, out)
check('set: inline-комментарий соседнего члена сохранён',
      '// inline' in out and '// массив' in out, out)
check('set: остальной текст байт-в-байт',
      out == BASE.replace('"alpha": 1', '"alpha": 2'), out)

doc = Document.parse(BASE)
doc.set(['beta', 'gamma'], 'y')
out = doc.dumps()
check('set: вложенное значение заменено',
      doc.data['beta']['gamma'] == 'y' and '"gamma": "y"' in out, out)
check('set: вложенный комментарий сохранён',
      '// вложенная заметка' in out, out)

# dict→dict — рекурсивно (комментарии соседей внутри сохраняются)
doc = Document.parse(BASE)
doc.set(['beta'], {'gamma': 'z', 'extra': 1})
out = doc.dumps()
check('set: dict→dict рекурсивно — данные',
      doc.data['beta'] == {'gamma': 'z', 'extra': 1}, out)
check('set: dict→dict — комментарий внутри сохранён',
      '// вложенная заметка' in out, out)

# dict→скаляр — замена всего значения (внутренние комментарии уходят)
doc = Document.parse(BASE)
doc.set(['beta'], 5)
out = doc.dumps()
check('set: dict→скаляр — данные', doc.data['beta'] == 5, out)
check('set: dict→скаляр — результат валиден',
      loads(out) == {'alpha': 1, 'beta': 5, 'delta': [1, 2]}, out)

# список — замена целиком
doc = Document.parse(BASE)
doc.set(['delta'], [9])
out = doc.dumps()
check('set: список заменён целиком',
      doc.data['delta'] == [9] and loads(out) ==
      {'alpha': 1, 'beta': {'gamma': 'x'}, 'delta': [9]}, out)

# 5. delete: удаление с комментариями и балансировкой запятых
doc = Document.parse(BASE)
doc.delete(['beta'])
out = doc.dumps()
check('delete: средний член — данные',
      loads(out) == {'alpha': 1, 'delta': [1, 2]}, out)
check('delete: комментарий члена удалён вместе с ним',
      '// вложенная заметка' not in out and '// массив' in out, out)

doc = Document.parse(BASE)
doc.delete(['delta'])
out = doc.dumps()
check('delete: последний член — trailing comma у предыдущего снята',
      loads(out) == {'alpha': 1, 'beta': {'gamma': 'x'}}, out)
check('delete: последний член — текст валиден (без ",\\n}")',
      '"gamma": "x" // inline\n  }\n}' in out, out)

doc = Document.parse(BASE)
doc.delete(['alpha'])
out = doc.dumps()
check('delete: первый член — его записка удалена',
      loads(out) == {'beta': {'gamma': 'x'}, 'delta': [1, 2]}
      and '// ключ записки' not in out, out)

doc = Document.parse(BASE)
doc.delete(['beta', 'gamma'])
out = doc.dumps()
check('delete: вложенный единственный член — объект стал пустым',
      loads(out) == {'alpha': 1, 'beta': {}, 'delta': [1, 2]}, out)

doc = Document.parse(BASE)
check('delete: несуществующее поле — False',
      doc.delete(['нет']) is False)
check('delete: пустой путь — False', doc.delete([]) is False)

# 6. add: добавление с автокомментарием и запятой
doc = Document.parse(BASE)
doc.add([], 'new', 5, comment='заметка')
out = doc.dumps()
check('add: данные', doc.data['new'] == 5 and loads(out)['new'] == 5, out)
check('add: автокомментарий над полем',
      '// заметка\n  "new": 5' in out, out)
check('add: запятая после последнего члена',
      '"delta": [1, 2], // массив' in out, out)
check('add: валидность', loads(out) == dict(base_data, new=5), out)

doc = Document.parse('{}')
doc.add([], 'k', 1, comment='c')
out = doc.dumps()
check('add: пустой объект — разбор и данные',
      loads(out) == {'k': 1}, out)
check('add: пустой объект — отступы',
      out == '{\n  // c\n  "k": 1\n}', out)

doc = Document.parse(BASE)
doc.add(['beta'], 'inner', [1], comment=None)
out = doc.dumps()
check('add: вложенный, без комментария',
      loads(out)['beta']['inner'] == [1] and '// заметка' not in out, out)

# 7. sync_text: дифф (Config.save) — добавление/удаление/замена
doc_data = dict(base_data)
new_text, added, removed = sync_text(BASE, doc_data)
check('sync: без изменений — байт-в-байт, пути пусты',
      new_text == BASE and added == [] and removed == [], (added, removed))

desired = {'alpha': 9, 'beta': {'gamma': 'x'}, 'delta': [1, 2],
           'new_key': True}
new_text, added, removed = sync_text(BASE, desired)
check('sync: замена + добавление — данные',
      loads(new_text) == desired, new_text)
check('sync: добавленный ключ — автокомментарий «добавлено <дата>»,',
      added == [['new_key']] and 'добавлено' in new_text
      and 'new_key' in new_text, (added, new_text))
check('sync: неизменённые части байт-в-байт',
      '// ключ записки' in new_text and '// вложенная заметка' in new_text
      and '"alpha": 9' in new_text and '"gamma": "x" // inline' in new_text,
      new_text)

desired2 = {'alpha': 1, 'beta': {'gamma': 'z'}, 'delta': [1, 2]}
new_text, added, removed = sync_text(BASE, desired2)
check('sync: вложенная замена — рекурсивно, комментарий сохранён',
      loads(new_text) == desired2 and '// вложенная заметка' in new_text
      and '"gamma": "z"' in new_text, new_text)

desired3 = {'alpha': 1, 'delta': [1, 2]}
new_text, added, removed = sync_text(BASE, desired3)
check('sync: удаление ключа — путь в removed, текст валиден',
      removed == [['beta']] and loads(new_text) == desired3, new_text)

# несколько добавлений за раз — запятые между ними
desired4 = dict(base_data, k1=1, k2=2)
new_text, added, removed = sync_text(BASE, desired4)
check('sync: несколько добавлений — запятые и валидность',
      loads(new_text) == desired4
      and '"k1": 1,\n  // добавлено' in new_text, new_text)

# 8. CRLF: вставки с CRLF
doc = Document.parse(crlf)
doc.add([], 'b', 2, comment='новая')
out = doc.dumps()
check('CRLF: вставка с \\r\\n',
      loads(out) == {'a': 1, 'b': 2} and '\r\n  // новая\r\n' in out, out)
check('CRLF: без правок — байт-в-байт',
      Document.parse(crlf).dumps() == crlf)

# 9. «несколько полей в строке»: чтение работает, правка — отказ
one_line = '{"a": 1, "b": 2}'
doc = Document.parse(one_line)
check('shared-line: чтение работает', doc.data == {'a': 1, 'b': 2})
check('shared-line: set — JsoncError', raises(doc.set, ['a'], 2))
check('shared-line: add — JsoncError',
      raises(doc.add, [], 'c', 3))
check('shared-line: delete — JsoncError', raises(doc.delete, ['a']))
check('shared-line: dumps без правок — байт-в-байт',
      doc.dumps() == one_line)

# 10. data-представление обновляется правками
doc = Document.parse(BASE)
doc.delete(['alpha'])
doc.add([], 'z', None)
doc.set(['delta'], [])
check('data: представление синхронно с правками',
      doc.data == {'beta': {'gamma': 'x'}, 'delta': [], 'z': None},
      doc.data)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ПРОШЛИ ({TOTAL})')
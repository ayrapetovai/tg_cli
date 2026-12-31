# -*- coding: utf-8 -*-
"""Юнит-тесты msvcrt-редактора строки ввода (регресс п151).

Баг (регресс п151, aff88d5 — R0915-рефакторинг): после выноса
вложенных функций в модульные + класс состояния _move_to стал
принимать (r, row, col) — объект состояния ПЕРВЫМ аргументом, но
места вызова не обновили: _move_to(*_visual(r, X)) раскрывался
в _move_to(row, col) — терялся первый аргумент r. Путь msvcrt
включается только на живой Windows-консоли (readline is None +
os.name == 'nt' + stdin/stdout tty) и тестами не покрыт —
TypeError «missing 1 required positional argument: 'col'» прошёл
регрессию незамеченным и ронял REPL на старте.

Фикс: во ВСЕХ четырёх местах вызова _move_to(r, *_visual(r, X))
(строки _erase_area/_redraw/_extended_key).

Тесты — чистый Python (ANSI-коды + состояние), telethon/msvcrt не
нужны: _visual/_move_to/_erase_area/_redraw вызываются с подменным
stdout и _EditRender/_EditBuffer. Ключевая проверка — вызовы не
бросают TypeError и дают верное состояние/вывод; структурный страж
— в editor.py не осталось вызова _move_to(*_visual( (без r).

Запуск: python test_editor.py (cwd не важен).
"""
import inspect
import io
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tg_cli.editor as editor_mod  # noqa: E402
from tg_cli.editor import (_EditBuffer, _EditRender,  # noqa: E402
                           _erase_area, _move_to, _redraw, _visual)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


def capture(fn, *args, **kw):
    """Вызвать fn с перенаправленным stdout; вернуть (вывод, результат).

    Функции editor.py пишут в sys.stdout в момент вызова — подмена
    ловит ANSI-коды курсора.
    """
    buf = io.StringIO()
    with redirect_stdout(buf):
        res = fn(*args, **kw)
    return buf.getvalue(), res


# ---- 1. _visual: (row, col) с учётом отложенного переноса -------------------

r = _EditRender(10)
check('_visual: 0 → (0,0)', _visual(r, 0) == (0, 0))
check('_visual: 5 → (0,5)', _visual(r, 5) == (0, 5))
check('_visual: 10 → отложенный перенос (0,9)', _visual(r, 10) == (0, 9))
check('_visual: 12 → (1,2)', _visual(r, 12) == (1, 2))
check('_visual: 20 → отложенный перенос (1,9)', _visual(r, 20) == (1, 9))

# ---- 2. _move_to: сигнатура (r, row, col) — сердце регресса -----------------

# Старый баговый вызов _move_to(*_visual(r, X)) = _move_to(row, col) терял r.
# Прямой вызов с полной сигнатурой должен работать и двигать курсор.
r = _EditRender(80)
out, _ = capture(_move_to, r, 0, 5)
check('_move_to: (r,0,5) — без TypeError', True)
check('_move_to: курсор обновлён в (0,5)', (r.cur_row, r.cur_col) == (0, 5))
check('_move_to: код возврата каретки + колонка', '\r' in out and '\x1b[5C' in out)

out, _ = capture(_move_to, r, 2, 3)   # вниз на 2 строки, колонка 3
check('_move_to: вниз — код \\x1b[2B', '\x1b[2B' in out)
check('_move_to: курсор в (2,3)', (r.cur_row, r.cur_col) == (2, 3))

out, _ = capture(_move_to, r, 0, 1)   # вверх на 2, колонка 1
check('_move_to: вверх — код \\x1b[2A', '\x1b[2A' in out)
check('_move_to: курсор в (0,1)', (r.cur_row, r.cur_col) == (0, 1))

out, _ = capture(_move_to, r, 0, 1)   # уже на месте — тишина
check('_move_to: на месте — без кодов', out == '')

# ---- 3. _erase_area: внутренний _move_to(r, *_visual(...)) — регресс --------

r = _EditRender(80)
r.shown = 'prompt text'
r.shown_len = len(r.shown)
r.area_rows = 2
out, _ = capture(_erase_area, r)      # багающий вызов уронил бы TypeError
check('_erase_area: без TypeError (регресс п151)', True)
check('_erase_area: стёрт конец + подъём на area_rows-1', '\x1b[J' in out)
check('_erase_area: состояние сброшено',
      r.shown == '' and r.shown_len == 0 and r.cur_row == 0
      and r.cur_col == 0 and r.area_rows == 1)

# ---- 4. _redraw: два внутренних _move_to (точка отличия + позиция) ----------

# 4a. первая отрисовка (shown пуст — p=0, _move_to в (0,0) — no-op)
prompt = 'tg> '
b = _EditBuffer([])
b.buf = list('hello')
b.pos = 5
r = _EditRender(80)
r.shown = ''
r.shown_len = 0
out, _ = capture(_redraw, prompt, b, r)
check('_redraw: первая отрисовка — без TypeError (регресс п151)', True)
check('_redraw: буфер нарисован', r.shown == prompt + 'hello')
check('_redraw: shown_len верен', r.shown_len == len(prompt + 'hello'))
check('_redraw: курсор в точку pos',
      (r.cur_row, r.cur_col) == _visual(r, len(prompt) + b.pos))

# 4b. перерисовка хвоста (общий префикс сохранён — p>0, _move_to двигается)
prompt = 'tg> '
b = _EditBuffer([])
b.buf = list('hello world')
b.pos = 11
r = _EditRender(80)
r.shown = 'tg> hello'                 # старый экран: 'tg> hello'
r.shown_len = len(r.shown)
r.cur_row, r.cur_col = _visual(r, r.shown_len)
out, _ = capture(_redraw, prompt, b, r)
check('_redraw: перерисовка хвоста — без TypeError (регресс п151)', True)
check('_redraw: хвост дописан поверх', 'world' in out)
check('_redraw: экран обновлён', r.shown == 'tg> hello world')
check('_redraw: курсор в конец', (r.cur_row, r.cur_col) == _visual(r, len(r.shown)))

# ---- 5. структурный страж: ни одного багающего вызова _move_to --------------

src = inspect.getsource(editor_mod)
buggy = len(re.findall(r'_move_to\(\*_visual\(', src))          # без render — баг
fixed = len(re.findall(r'_move_to\(render, \*_visual\(', src))  # с render — фикс
check('структура: нет вызова _move_to(*_visual( (потеря аргумента)', buggy == 0)
check('структура: 4 места вызова _move_to(render, *_visual( (фикс на месте)', fixed == 4)

# ---- 6. _EditBuffer: initial — предзаполнение буфера (п187.2) ----------------

# Режим набора аргументов (read_line_seeded): строка предзаполнена
# текстом редактируемого сообщения, курсор в конце — правки доступны.

b = _EditBuffer(None, 'abc')
check('_EditBuffer: initial — буфер предзаполнен', b.buf == ['a', 'b', 'c'])
check('_EditBuffer: initial — курсор в конце', b.pos == 3)
check('_EditBuffer: initial — истории нет (решение 4)', b.hi == 0)

b = _EditBuffer(['x', 'y'], 'z')
check('_EditBuffer: initial + история — буфер initial, hi сохранён',
      b.buf == ['z'] and b.pos == 1 and b.hi == 2)

b = _EditBuffer([])
check('_EditBuffer: без initial — пустой буфер (совместимость)',
      b.buf == [] and b.pos == 0)

b = _EditBuffer(None, '')
check('_EditBuffer: initial пустой — буфер пуст', b.buf == [] and b.pos == 0)

# ---- итог --------------------------------------------------------------------

print(f'\nвсего проверок: {TOTAL}, провалов: {len(FAILED)}')
if FAILED:
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
sys.exit(0)
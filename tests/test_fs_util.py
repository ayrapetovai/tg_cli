# -*- coding: utf-8 -*-
"""Тест fs_util.dir_size: рекурсивный размер каталога (п199 — слияние
дублей _dir_size из installer_uninstall.py — os.walk — и tg_cli/voice.py
— Path.rglob; идиомы эквивалентны).

Проверяет: сумму по вложенному дереву, пустой каталог → 0,
несуществующий путь → 0, str/Path-аргументы эквивалентны,
эквивалентность старой os.walk-идиоме на том же дереве. Symlink-
кейсы не покрываем (на Windows создание ссылок требует привилегий;
обе старые идиомы symlinks не обходили — поведение не менялось).

Запуск: python test_fs_util.py (cwd не важен).
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.fs_util import dir_size  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix='fs_util_test_'))

# 1. Вложенное дерево: a/b.txt (10) + a/c/d.txt (20) + e.txt (5) = 35
root = tmp / 'tree'
(root / 'a' / 'c').mkdir(parents=True)
(root / 'a' / 'b.txt').write_bytes(b'x' * 10)
(root / 'a' / 'c' / 'd.txt').write_bytes(b'y' * 20)
(root / 'e.txt').write_bytes(b'z' * 5)
got = dir_size(root)
assert got == 35, f'дерево: ожидалось 35, получено {got}'
print(f'1. OK: вложенное дерево — 35 байт (получено {got})')

# 2. Пустой каталог → 0
empty = tmp / 'empty'
empty.mkdir()
assert dir_size(empty) == 0, 'пустой каталог должен давать 0'
print('2. OK: пустой каталог — 0')

# 3. Несуществующий путь → 0 (основание uninstall-вызова: os.walk на
# отсутствующем пути молча даёт пусто; rglob в 3.12 — так же [])
assert dir_size(tmp / 'no_such') == 0, 'отсутствующий путь должен давать 0'
print('3. OK: несуществующий путь — 0')

# 4. str-аргумент эквивалентен Path (installer звал с Path, voice — тоже)
assert dir_size(str(root)) == got, 'str и Path должны давать один результат'
print('4. OK: str-аргумент эквивалентен Path')


# 5. Эквивалентность старой os.walk-идиоме installer на том же дереве
def _old_walk(path):
    total = 0
    for r, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += (Path(r) / f).stat().st_size
            except OSError:
                pass
    return total


assert dir_size(root) == _old_walk(root), 'расхождение с os.walk-идиомой'
print('5. OK: эквивалентность os.walk-идиоме')

print('FS_UTIL OK')

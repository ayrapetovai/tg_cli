# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 11 харнеса: поисковые инструменты glob/grep.

Проверяет: glob (шаблон по относительному пути и имени, hidden по
умолчанию false и true, лимит с пометкой усечения, .git игнорируется,
доступ по всей системе, пустой шаблон, отсутствующий путь, корень-
файл); grep (регулярка, литерал, регистр, include-фильтр, лимит,
битая регулярка — ошибка без падения, бинарные файлы пропускаются,
формат «файл:строка:содержимое», окно длинной строки); ранний отсев
и ленивое чтение (п55.5: остановка обхода при лимите, пометка
«showing first N», бинарный хвост исключает файл целиком, реальные
номера строк CRLF); кросс-дисковый поиск (п86: Windows ValueError
при разных дисках — абсолютный путь в результате); схемы glob/grep
доходят до модели; диспетч демона.

Запуск: python test_harness_search.py (cwd не важен).
"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, harness_tools
from tg_cli.config import Config
from tg_cli.harness_tools import ToolError, execute
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_search_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)

# Дерево поиска
(TMP / 'sub').mkdir(parents=True)
(TMP / 'a.py').write_text('print("hello")\nprint("HELLO")\n', encoding='utf-8')
(TMP / 'b.txt').write_text('hello world\n', encoding='utf-8')
(TMP / 'sub' / 'c.py').write_text('x = 1\n', encoding='utf-8')
(TMP / '.hidden.py').write_text('h = 1\n', encoding='utf-8')
(TMP / '.git').mkdir()
(TMP / '.git' / 'config').write_text('gitdir\n', encoding='utf-8')

# Соседний каталог вне workdir — доступ по всей системе (confinement
# снят решением владельца 2026-12-18)
SIB = TMP.parent / 'tgcli_search_wide'
if SIB.exists():
    shutil.rmtree(SIB, ignore_errors=True)
for _ in range(20):
    if not SIB.exists():
        break
    time.sleep(0.1)
SIB.mkdir(parents=True, exist_ok=True)
(SIB / 's.txt').write_text('hello sibling\n', encoding='utf-8')

FAILED = []
TOTAL = 0
WD = str(TMP)


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# 1. glob: шаблон, hidden, лимит, .git
r = execute('glob', {'pattern': '*.py'}, WD)
check('glob: шаблон по имени — a.py и sub/c.py, скрытые нет',
      'a.py' in r and 'sub/c.py' in r and '.hidden.py' not in r)
r = execute('glob', {'pattern': '*.py', 'hidden': True}, WD)
check('glob: hidden=true — точечные файлы видны',
      '.hidden.py' in r)
r = execute('glob', {'pattern': 'sub/*.py'}, WD)
check('glob: шаблон по относительному пути',
      r.startswith('sub/c.py'))
r = execute('glob', {'pattern': '*.py', 'limit': 1}, WD)
check('glob: лимит — пометка усечения (ранний отсев, п55.5)',
      r.count('\n') == 1 and 'truncated: showing first 1' in r)
r = execute('glob', {'pattern': '*'}, WD)
check('glob: .git игнорируется', '.git' not in r)
try:
    execute('glob', {'pattern': ''}, WD)
    check('glob: пустой шаблон — ошибка', False)
except ToolError:
    check('glob: пустой шаблон — ошибка', True)
try:
    execute('glob', {'pattern': '*', 'path': 'net.txt'}, WD)
    check('glob: отсутствующий путь — ошибка', False)
except ToolError as e:
    check('glob: отсутствующий путь — ошибка', 'File not found' in str(e))
r = execute('glob', {'pattern': '*.txt', 'path': str(SIB)}, WD)
check('glob: абсолютный путь вне workdir — разрешён', 's.txt' in r)
r = execute('glob', {'pattern': '*.txt', 'path': '../tgcli_search_wide'}, WD)
check('glob: «..»-путь вне workdir — разрешён', 's.txt' in r)
r = execute('glob', {'pattern': '*.py', 'path': 'sub'}, WD)
check('glob: корень поиска — подкаталог', r.startswith('sub/c.py'))
r = execute('glob', {'pattern': 'zzz'}, WD)
check('glob: пустой результат — пометка', 'no files matched' in r)

# 2. grep: регулярка, литерал, регистр, include, лимит, битая регулярка
r = execute('grep', {'pattern': 'hello'}, WD)
check('grep: формат «файл:строка:содержимое»',
      'a.py:1:print("hello")' in r and 'b.txt:1:hello world' in r)
r = execute('grep', {'pattern': 'hello', 'caseSensitive': False}, WD)
check('grep: caseSensitive=false — ловит HELLO',
      'a.py:2:print("HELLO")' in r)
r = execute('grep', {'pattern': 'print("hello")', 'literal': True}, WD)
check('grep: literal — спецсимволы регулярки дословно',
      'a.py:1:print("hello")' in r and len(r.splitlines()) == 1)
try:
    execute('grep', {'pattern': '['}, WD)
    check('grep: битая регулярка — ошибка, не падение', False)
except ToolError as e:
    check('grep: битая регулярка — ошибка, не падение',
          'регулярн' in str(e))
r = execute('grep', {'pattern': 'hello', 'include': '*.py'}, WD)
check('grep: include-фильтр — только .py',
      'a.py:' in r and 'b.txt' not in r)
r = execute('grep', {'pattern': 'hello', 'limit': 1}, WD)
check('grep: лимит — пометка усечения (ранний отсев, п55.5); '
      'осталось первое совпадение обхода',
      r.startswith('a.py:1:print("hello")')
      and 'truncated: showing first 1' in r)
r = execute('grep', {'pattern': 'зозор'}, WD)
check('grep: нет совпадений — пометка', r == '(no matches)')
(TMP / 'bin.dat').write_bytes(bytes([0, 1, 2, 255, 254]))
r = execute('grep', {'pattern': 'hello'}, WD)
check('grep: бинарный файл пропущен без падения',
      'bin.dat' not in r and 'a.py:' in r)
r = execute('grep', {'pattern': 'hello', 'path': str(SIB)}, WD)
check('grep: абсолютный путь вне workdir — разрешён',
      's.txt:1:hello sibling' in r)

# 3. grep: окно длинной строки
# Фиксация ширины окна (находка мутационного ревью 2026-12-22:
# значение 300 не закреплялось литералом — мутация константы
# выживала; граница длины ниже — литеральная, не тавтология)
check('grep: ширина окна превью зафиксирована (300)',
      harness_tools.GREP_LINE_WIDTH == 300)
long_line = 'x' * 400 + 'needle' + 'y' * 400
(TMP / 'long.txt').write_text(long_line + '\n', encoding='utf-8')
r = execute('grep', {'pattern': 'needle', 'path': 'long.txt'}, WD)
line = r.splitlines()[0]
check('grep: длинная строка — окно с многоточием',
      '...' in line and 'needle' in line
      and len(line) <= 320)  # 300 (окно) + запас на «файл:строка:»
                             # и многоточия (литерал — без тавтологии)

# 3b. Кросс-дисковый поиск (п86, инцидент 2026-12-21): Windows
# ntpath.relpath при разных дисках бросает ValueError («path is on
# mount 'D:', start on mount 'C:'») — grep/glob поиска репозитория
# на D: при workdir на C: падали ошибкой инструмента. Фикс: _rel_path
# — при невозможности относительного пути результат абсолютный.
# POSIX: у relpath нет концепции «mount» — поведение не изменилось.
import os as _os3b
import string as _string3b

r = harness_tools._rel_path(_os3b.path.join(str(WD), 'a.py'), str(WD))
check('п86: один диск — относительный путь, слэши', r == 'a.py')
if sys.platform == 'win32':
    r = harness_tools._rel_path('D:\\Code\\x\\y.txt', 'C:\\work')
    check('п86: кросс-диск (Windows) — абсолютный путь, слэши',
          r == 'D:/Code/x/y.txt')
else:
    r = harness_tools._rel_path('/mnt/d/x/y.txt', '/home/work')
    check('п86: POSIX — относительный путь (концепции mount нет)',
          r == '../../mnt/d/x/y.txt')

# Интеграция: фикстура на втором диске машины, workdir (WD) — на
# другом. Однодисковая машина/недоступный диск — проверка пропускается.
_wd_drive = _os3b.path.splitdrive(str(WD))[0].upper()
_other = next((f'{c}:' for c in _string3b.ascii_uppercase
               if _os3b.path.exists(f'{c}:\\')
               and f'{c}:'.upper() != _wd_drive), None)
if _other:
    try:
        fix_dir = Path(tempfile.mkdtemp(prefix='tgcli_xdrive_',
                                        dir=f'{_other}\\'))
    except OSError:
        fix_dir = None
    if fix_dir is not None:
        try:
            (fix_dir / 'x.txt').write_text('needle here\n',
                                           encoding='utf-8')
            r = execute('grep', {'pattern': 'needle',
                                 'path': str(fix_dir)}, WD)
            check('п86: grep кросс-диск — совпадение найдено '
                  '(раньше ValueError)',
                  f'{_other}/' in r and 'x.txt:1:needle here' in r)
            r = execute('glob', {'pattern': '*.txt',
                                 'path': str(fix_dir)}, WD)
            check('п86: glob кросс-диск — путь найден '
                  '(раньше ValueError)',
                  f'{_other}/' in r and r.endswith('x.txt'))
        finally:
            shutil.rmtree(fix_dir, ignore_errors=True)
    else:
        check('п86: второй диск недоступен для записи — интеграция '
              'пропущена', True)
else:
    check('п86: второго диска на машине нет — интеграция пропущена',
          True)

# 3a. Таймаут обхода (PROPOSALS.md п31): SEARCH_TIMEOUT — дедлайн
# time.monotonic в цикле os.walk; по исчерпании ToolError (ошибка
# инструмента — строка для модели, воркер не падает). os.walk
# подменяем бесконечным генератором каталогов, SEARCH_TIMEOUT
# сжимаем до 0.2 с — проверка должна сработать быстро.
real_walk = __import__('os').walk


class _InfiniteWalk:
    """os.walk-заглушка: каталогов бесконечно много."""

    def __init__(self, *args, **kwargs):
        self.n = 0

    def __iter__(self):
        while True:
            self.n += 1
            if self.n > 10 ** 7:
                raise AssertionError('обход не прервался таймаутом')
            yield ('x', ['dir'], ['f%d' % self.n])


import os as _os
_os.walk = _InfiniteWalk
_saved_timeout = harness_tools.SEARCH_TIMEOUT
harness_tools.SEARCH_TIMEOUT = 0.2
try:
    t0 = time.monotonic()
    # паттерн без совпадений: ранний отсев по лимиту (п55.5) не
    # срабатывает — дедлайн должен прервать бесконечный обход
    execute('glob', {'pattern': 'zzz_never'}, WD)
    check('таймаут: glob прерван по дедлайну', False)
except ToolError as e:
    check('таймаут: glob прерван по дедлайну',
          'таймаут' in str(e) and time.monotonic() - t0 < 2.0)
try:
    execute('grep', {'pattern': 'x'}, WD)
    check('таймаут: grep прерван по дедлайну', False)
except ToolError as e:
    check('таймаут: grep прерван по дедлайну', 'таймаут' in str(e))
finally:
    _os.walk = real_walk
    harness_tools.SEARCH_TIMEOUT = _saved_timeout

# Таймаут не мешает обычному поиску на реальном дереве (регрессия):
r = execute('glob', {'pattern': '*.py'}, WD)
check('таймаут: обычный поиск после проверки не сломан',
      'a.py' in r and 'sub/c.py' in r)
check('таймаут: SEARCH_TIMEOUT — 30 с (как SEARCH_TIMEOUT_MS у '
      'opencode)', harness_tools.SEARCH_TIMEOUT == 30.0)

# 3c. Ранний отсев и ленивое чтение (п55.5, 2026-12-22; приём
# opencode ToolSearch.bounded / Stream.take(limit+1)): при
# достижении лимита обход ПРЕКРАЩАЕТСЯ — общее число при усечении
# неизвестно, пометка «showing first N»; grep читает файлы
# построчно (_iter_text_lines), дедлайн проверяется на каждом
# файле.
BIG = TMP.parent / 'tgcli_search_big'
if BIG.exists():
    shutil.rmtree(BIG, ignore_errors=True)
BIG.mkdir(parents=True)
for _i in range(300):
    (BIG / ('f%03d.py' % _i)).write_text('x = %d\n' % _i,
                                         encoding='utf-8')
_walk_seen = {'n': 0}
_real_wf = harness_tools._walk_files


def _counting_walk(*a, **kw):
    for p in _real_wf(*a, **kw):
        _walk_seen['n'] += 1
        yield p


harness_tools._walk_files = _counting_walk
try:
    r = execute('glob', {'pattern': '*.py', 'limit': 10}, str(BIG))
    check('п55.5: glob ранний отсев — 10 путей + пометка '
          '«showing first»',
          len(r.splitlines()) == 11 and 'showing first 10' in r)
    check('п55.5: glob ранний отсев — обход остановлен при лимите '
          '(не все 300 файлов)', _walk_seen['n'] <= 20)
    _walk_seen['n'] = 0
    r = execute('grep', {'pattern': 'x = ', 'limit': 5}, str(BIG))
    check('п55.5: grep ранний отсев — 5 строк + пометка',
          len(r.splitlines()) == 6 and 'showing first 5' in r
          and 'f000.py:1:' in r)
    check('п55.5: grep ранний отсев — обход остановлен при лимите',
          _walk_seen['n'] <= 20)
finally:
    harness_tools._walk_files = _real_wf
shutil.rmtree(BIG, ignore_errors=True)

# Ленивое чтение: бинарный хвост — файл пропускается ЦЕЛИКОМ
# (частичные совпадения не фиксируются; поведение как раньше)
_bad = TMP / 'badtail.txt'
_bad.write_bytes('needle line\n'.encode('utf-8') + b'\xff\xfe')
r = execute('grep', {'pattern': 'needle', 'path': str(_bad)}, WD)
check('п55.5: grep — файл с бинарным хвостом пропускается целиком',
      r == '(no matches)')

# Ленивое чтение: реальные номера строк в CRLF-файле
_crlf = TMP / 'crlf.txt'
_crlf.write_bytes(b'one\r\ntwo\r\nneedle\r\n')
r = execute('grep', {'pattern': 'needle', 'path': str(_crlf)}, WD)
check('п55.5: grep — CRLF: нумерация строк реальная (3)',
      r.startswith('crlf.txt:3:needle'))

# 4. Демон: схемы и диспетч
ADMIN_ID = '777'


class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


p = TMP / 'cfg.json'
p.write_text(json.dumps({'token': 'x', 'admin_user_id': ADMIN_ID,
                         'harness': {'enabled': True, 'model': 'm',
                                     'workdir': WD}},
                        ensure_ascii=False), encoding='utf-8')
cfg = Config(p)
d = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                       {ADMIN_ID}, 'allow')
names = {s['function']['name'] for s in agentd.HARNESS_TOOL_SCHEMAS}
check('демон: схемы glob/grep в наборе',
      {'glob', 'grep'} <= names)
r = d._harness_tool('glob', {'pattern': '*.py'})
check('диспетч: glob через _harness_tool', 'a.py' in r)
r = d._harness_tool('grep', {'pattern': 'hello'})
check('диспетч: grep через _harness_tool', 'a.py:1:' in r)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

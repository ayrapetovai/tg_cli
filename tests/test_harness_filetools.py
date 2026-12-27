# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 10 харнеса: файловые инструменты read/write/edit.

Проверяет: read (номера строк, пагинация offset/limit, потолки 2000
строк / 50 KB, листинг каталога, отсутствующий файл, limit=0,
бинарный файл); write (создание/перезапись Created/Wrote, родительские
каталоги, CRLF дословно); edit (успех, нарушение уникальности,
replaceAll, промах, одинаковые строки, адаптация CRLF); доступ по
всей системе («..» и абсолютные пути вне workdir разрешены —
confinement снят решением владельца 2026-12-18); схемы
доходят до модели; вызов из цикла демона; ошибка инструмента не
роняет цикл; переименование edit → edit_message (алиас на оп edit).

Запуск: python test_harness_filetools.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, harness_tools
from tg_cli.config import Config
from tg_cli.harness_tools import ExecOpts, ToolError, execute
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_filetools_unit'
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


WD = str(TMP)   # workdir для юнит-вызовов
ADMIN_ID = '777'
CHAT = '100'

# 1. read: файл — номера строк, пагинация, потолки
(TMP / 'lines.txt').write_text('one\ntwo\nthree\nfour\nfive',
                               encoding='utf-8')
r = execute('read', {'path': 'lines.txt'}, WD)
check('read: номера строк «<line>: <content>»',
      r.startswith('1: one\n2: two'))
r = execute('read', {'path': 'lines.txt', 'offset': 3, 'limit': 2}, WD)
check('read: offset/limit — страница и пометка усечения',
      r.startswith('3: three\n4: four') and 'truncated' in r)
r = execute('read', {'path': 'lines.txt', 'offset': 99}, WD)
check('read: offset вне диапазона — честное сообщение',
      'out of range' in r)

(TMP / 'big.txt').write_text(
    '\n'.join(f'stroka {i}' for i in range(1, 2501)), encoding='utf-8')
r = execute('read', {'path': 'big.txt'}, WD)
lines = r.splitlines()
check('read: потолок 2000 строк',
      lines[0] == '1: stroka 1' and len(lines) == 2001
      and '2000 of 2500' in lines[-1])

(TMP / 'fat.txt').write_text(
    '\n'.join('x' * 1000 for _ in range(80)), encoding='utf-8')
r = execute('read', {'path': 'fat.txt'}, WD)
check('read: потолок 50 KB за вызов',
      len(r.encode('utf-8')) <= harness_tools.MAX_READ_BYTES + 200
      and 'truncated' in r)

# 2. read: каталог
d = TMP / 'dir'
(d / 'sub').mkdir(parents=True)
(d / 'a.txt').write_text('x', encoding='utf-8')
(d / 'b.txt').write_text('y', encoding='utf-8')
r = execute('read', {'path': 'dir'}, WD)
check('read: листинг каталога (подкаталог с «/»)',
      'a.txt' in r and 'b.txt' in r and 'sub/' in r)

# 3. read: ошибки
try:
    execute('read', {'path': 'net.txt'}, WD)
    check('read: отсутствующий файл — ошибка', False)
except ToolError as e:
    check('read: отсутствующий файл — ошибка', 'File not found' in str(e))
try:
    execute('read', {'path': 'lines.txt', 'limit': 0}, WD)
    check('read: limit=0 — ошибка', False)
except ToolError:
    check('read: limit=0 — ошибка', True)
(TMP / 'bin.dat').write_bytes(bytes([0, 1, 2, 255, 254]))
try:
    execute('read', {'path': 'bin.dat'}, WD)
    check('read: бинарный файл — ошибка', False)
except ToolError as e:
    check('read: бинарный файл — ошибка', 'бинарный' in str(e))

# 4. write: создание/перезапись/родители/CRLF
r = execute('write', {'path': 'new.txt', 'content': 'hello'}, WD)
check('write: создание — Created', r.startswith('Created')
      and (TMP / 'new.txt').read_text(encoding='utf-8') == 'hello')
r = execute('write', {'path': 'new.txt', 'content': 'hello2'}, WD)
check('write: перезапись — Wrote', r.startswith('Wrote'))
execute('write', {'path': 'deep/a/b/c.txt', 'content': 'z'}, WD)
check('write: родительские каталоги автоматически',
      (TMP / 'deep/a/b/c.txt').read_text(encoding='utf-8') == 'z')
execute('write', {'path': 'crlf.txt', 'content': 'a\r\nb'}, WD)
check('write: CRLF сохраняется дословно',
      (TMP / 'crlf.txt').read_bytes() == b'a\r\nb')

# 5. edit: успех/уникальность/replaceAll/промах/одинаковые строки
e = TMP / 'edit.txt'
e.write_text('alpha\nbeta\ngamma', encoding='utf-8')
r = execute('edit', {'path': 'edit.txt', 'oldString': 'beta',
                     'newString': 'BETA'}, WD)
check('edit: успешная замена', 'Edited' in r
      and e.read_text(encoding='utf-8') == 'alpha\nBETA\ngamma')
e.write_text('x\nx\nx', encoding='utf-8')
try:
    execute('edit', {'path': 'edit.txt', 'oldString': 'x',
                     'newString': 'y'}, WD)
    check('edit: нарушение уникальности — ошибка', False)
except ToolError as ex:
    check('edit: нарушение уникальности — ошибка', '3' in str(ex))
r = execute('edit', {'path': 'edit.txt', 'oldString': 'x',
                     'newString': 'y', 'replaceAll': True}, WD)
check('edit: replaceAll заменяет все (+счётчик в результате)',
      e.read_text(encoding='utf-8') == 'y\ny\ny'
      and '3 replacements' in r)
try:
    execute('edit', {'path': 'edit.txt', 'oldString': 'zzz',
                     'newString': 'q'}, WD)
    check('edit: промах — ошибка', False)
except ToolError:
    check('edit: промах — ошибка', True)
try:
    execute('edit', {'path': 'edit.txt', 'oldString': 'y',
                     'newString': 'y'}, WD)
    check('edit: одинаковые строки — ошибка', False)
except ToolError:
    check('edit: одинаковые строки — ошибка', True)

# 5a. Diff в результате edit (PROPOSALS.md п33): модель видит, что
# изменилось, без лишнего read. Формат unified diff (как git diff):
# заголовок ---/+++, блоки @@ с номерами строк; контекст — конфиг
# harness.edit_diff_context (дефолт 3); выключен — только «Edited».
d = TMP / 'diff.txt'
d.write_text('one\ntwo\nthree\nfour\nfive\nsix\nseven\n', encoding='utf-8')
r = execute('edit', {'path': 'diff.txt', 'oldString': 'three',
                     'newString': 'THREE'}, WD)
check('edit: diff — заголовок и блоки @@',
      r.startswith('Edited') and '--- before' in r
      and '+++ after' in r and '@@' in r)
check('edit: diff — удалённая и добавленная строки',
      '-three' in r and '+THREE' in r)
check('edit: diff — контекст вокруг изменения (дефолт 3)',
      ' one' in r and ' two' in r and ' four' in r and ' six' in r)
# контекст настраивается
r = execute('edit', {'path': 'diff.txt', 'oldString': 'THREE',
                     'newString': '3'}, WD, opts=ExecOpts(diff_context=1))
check('edit: diff_context=1 — один рядок контекста с каждой стороны',
      ' two' in r and ' four' in r and ' five' not in r)
# выключение
r = execute('edit', {'path': 'diff.txt', 'oldString': '3',
                     'newString': 'three'}, WD, opts=ExecOpts(diff_enabled=False))
check('edit: diff_enabled=False — только «Edited»',
      r.startswith('Edited') and '@@' not in r)
# replaceAll со счётчиком и diff
d.write_text('x\nx\nx\n', encoding='utf-8')
r = execute('edit', {'path': 'diff.txt', 'oldString': 'x',
                     'newString': 'y', 'replaceAll': True}, WD)
check('edit: replaceAll — счётчик и diff',
      '3 replacements' in r and '+y' in r and '@@' in r)
# длинный diff — усечение (контекст 150 → ~300 строк diff > 200)
big = TMP / 'bigdiff.txt'
big.write_text('\n'.join(f'line {i}' for i in range(500)) + '\n',
               encoding='utf-8')
r = execute('edit', {'path': 'bigdiff.txt', 'oldString': 'line 250',
                     'newString': 'CHANGED'}, WD, opts=ExecOpts(diff_context=150))
check('edit: большой diff — усечение с пометкой',
      'truncated' in r and 'read the file' in r)

# 6. edit: адаптация CRLF (файл CRLF, аргументы с LF)
c = TMP / 'crlf_edit.txt'
c.write_bytes(b'one\r\ntwo\r\nthree')
execute('edit', {'path': 'crlf_edit.txt', 'oldString': 'two',
                 'newString': '2'}, WD)
check('edit: CRLF-файл с LF-аргументами', c.read_bytes() == b'one\r\n2\r\nthree')
c.write_bytes(b'a\r\nb\r\n')
execute('edit', {'path': 'crlf_edit.txt', 'oldString': 'a\nb',
                 'newString': 'ab'}, WD)
check('edit: многострочный oldString адаптирован к CRLF',
      c.read_bytes() == b'ab\r\n')
# 6a. Дыра CRLF-адаптации (ревью п33, решение владельца
#     2026-12-18): при точном совпадении oldString без переводов
#     строк newString вставляется как есть — для CRLF-файла
#     многострочная вставка должна быть CRLF
h = TMP / 'crlf_hole.txt'
h.write_bytes(b'one\r\ntwo\r\nthree\r\n')
execute('edit', {'path': 'crlf_hole.txt', 'oldString': 'two',
                 'newString': 'TWO\nTWO2\nTWO3'}, WD)
check('edit: CRLF-файл, многострочная вставка при точном '
      'совпадении — CRLF',
      h.read_bytes() == b'one\r\nTWO\r\nTWO2\r\nTWO3\r\nthree\r\n')

# 7. Доступ по всей системе (confinement снят решением владельца
#    2026-12-18: «..», абсолютные пути вне workdir — разрешены)
WIDE = Path(tempfile.gettempdir()) / 'tgcli_wide_unit'
if WIDE.exists():
    shutil.rmtree(WIDE, ignore_errors=True)
for _ in range(20):
    if not WIDE.exists():
        break
    time.sleep(0.1)
(WIDE / 'inside').mkdir(parents=True, exist_ok=True)
(WIDE / 'outside').mkdir(parents=True, exist_ok=True)
WD_W = str(WIDE / 'inside')
r = execute('read', {'path': '..'}, WD_W)
check('wide: «..» — родительский каталог виден', 'outside' in r)
r = execute('write', {'path': str(WIDE / 'outside' / 'abs.txt'),
                      'content': 'z'}, WD_W)
check('wide: абсолютный путь вне workdir — разрешён',
      (WIDE / 'outside' / 'abs.txt').read_text(encoding='utf-8') == 'z')
r = execute('write', {'path': '../outside/rel.txt', 'content': 'y'}, WD_W)
check('wide: относительная трассировка через «..» — разрешена',
      (WIDE / 'outside' / 'rel.txt').read_text(encoding='utf-8') == 'y')
# п77: системный файл по платформе (win.ini — Windows, /etc/hostname —
# Linux/POSIX)
sys_file = (r'C:\Windows\win.ini' if sys.platform == 'win32'
            else '/etc/hostname')
r = execute('read', {'path': sys_file}, WD_W)
check('wide: системный файл — читается', r.startswith('1: '))

# 7a. Усечение длинных строк в read (PROPOSALS.md п32, конфиг
# harness.read_line_limit — потолок длины строки; 0 — без усечения).
# Хвост отбрасывается с пометкой «...(truncated)»; бюджет байтов
# считается по усечённым строкам; листинг каталога — те же потолки.
LONG_FILE = TMP / 'long_line.txt'
LONG_FILE.write_text('short\n' + 'x' * 5000 + '\nend\n', encoding='utf-8')
r = execute('read', {'path': 'long_line.txt'}, WD,
            opts=ExecOpts(read_line_limit=harness_tools.MAX_LINE_LENGTH))
check('read: короткая строка не тронута', r.startswith('1: short'))
long_shown = [ln for ln in r.splitlines() if ln.startswith('2: ')][0]
check('read: длинная строка усечена до MAX_LINE_LENGTH с пометкой',
      long_shown == '2: ' + 'x' * harness_tools.MAX_LINE_LENGTH
      + '...(truncated)')
check('read: строка после длинной читается',
      any(ln.startswith('3: end') for ln in r.splitlines()))
# лимит — настройка: execute(read_line_limit=N)
r = execute('read', {'path': 'long_line.txt'}, WD, opts=ExecOpts(read_line_limit=100))
check('read: read_line_limit=100 — усечение до 100 символов',
      '2: ' + 'x' * 100 + '...(truncated)' in r)
# 0 — строки целиком (обратная совместимость)
r = execute('read', {'path': 'long_line.txt'}, WD, opts=ExecOpts(read_line_limit=0))
check('read: read_line_limit=0 — строка целиком',
      ('2: ' + 'x' * 5000) in r and 'truncated)' not in r.split('3: ')[0])
# по умолчанию (без аргумента) — 0: строка целиком
r = execute('read', {'path': 'long_line.txt'}, WD)
check('read: по умолчанию без усечения (0)',
      ('2: ' + 'x' * 5000) in r)
# конфиг: дефолт 2000; 0 выключает; мусор — дефолт
p_cfg = TMP / 'cfg_readlimit.json'
p_cfg.write_text(json.dumps({'token': 'x', 'owner_id': ADMIN_ID,
                             'harness': {'enabled': True, 'model': 'm'}}),
                 encoding='utf-8')
check('конфиг: read_line_limit дефолт 2000',
      Config(p_cfg).harness_read_line_limit == 2000)
p_cfg.write_text(json.dumps({'token': 'x', 'owner_id': ADMIN_ID,
                             'harness': {'enabled': True, 'model': 'm',
                                         'read_line_limit': 0}}),
                 encoding='utf-8')
check('конфиг: read_line_limit=0 — выключено',
      Config(p_cfg).harness_read_line_limit == 0)
p_cfg.write_text(json.dumps({'token': 'x', 'owner_id': ADMIN_ID,
                             'harness': {'enabled': True, 'model': 'm',
                                         'read_line_limit': 'мусор'}}),
                 encoding='utf-8')
check('конфиг: read_line_limit мусор — дефолт',
      Config(p_cfg).harness_read_line_limit == 2000)
# каталог: имена файлов — через тот же потолок (_clip_line; на Windows
# имя файла >255 символов не создать — проверка юнит-вызовом)
check('read: листинг каталога — усечение имён (_clip_line)',
      harness_tools._clip_line('n' * 3000 + '.txt', 50)
      == 'n' * 50 + '...(truncated)')

# 8. Демон: схемы доходят до модели; вызов из цикла; ошибки живучи
class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        return True


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({'messages': [dict(m) for m in messages],
                           'tools': tools})
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def txt(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def tool(name, arguments):
    return {'text': None,
            'tool_calls': [{'id': 'c1', 'name': name,
                            'arguments': arguments}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def make_daemon():
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID,
                'harness': {'enabled': True, 'model': 'm',
                            'workdir': WD}}
    p = TMP / 'cfg.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI()
    ctx = SimpleNamespace(config=cfg, api=api)
    return agentd.AgentDaemon(ctx, {ADMIN_ID}, 'allow'), api


def upd(uid, text='привет'):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': 777, 'first_name': 'Юзер'}, 'text': text}}


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


d, api = make_daemon()
llm = FakeLLM([txt('ок')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(1)])
check('демон: обработка дошла', wait_for(lambda: api.sent))
names = {s['function']['name'] for s in llm.calls[0]['tools']}
check('демон: схемы содержат файловые инструменты и edit_message',
      {'read', 'write', 'edit', 'edit_message'} <= names)

(TMP / 'for_read.txt').write_text('секретная строка', encoding='utf-8')
d, api = make_daemon()
llm = FakeLLM([tool('read', {'path': 'for_read.txt'}), txt('прочитал')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(2)])
check('демон: вызов read — ответ дошёл',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'прочитал')
hist = d._core.harness.sessions.get(CHAT).history
check('демон: содержимое файла в tool-сообщении',
      any('секретная строка' in str(m.get('content'))
          for m in hist if m['role'] == 'tool'))

d, api = make_daemon()
llm = FakeLLM([tool('read', {'path': 'net.txt'}), txt('ошибся')])
d._core.harness._llm.client = llm
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(3)])
check('демон: ошибка инструмента — цикл дожил до ответа',
      wait_for(lambda: len(api.sent) == 1) and api.sent[0][1] == 'ошибся')
hist = d._core.harness.sessions.get(CHAT).history
check('демон: строка ошибки у модели',
      any('File not found' in str(m.get('content'))
          for m in hist if m['role'] == 'tool'))

# 9. Переименование: edit_message диспетчит в оп edit; «edit» —
#    теперь файловый инструмент
d, api = make_daemon()
d.op_edit = lambda req: {'edited': req.get('text')}
r = d._harness_tool('edit_message', {'chat': 100, 'mid': 5,
                                     'text': 'правка'})
check('алиас: edit_message диспетчит в оп edit',
      r == {'edited': 'правка'})
try:
    d._harness_tool('edit', {'chat': 100, 'mid': 5, 'text': 'x'})
    check('переименование: edit — теперь файловый инструмент', False)
except ToolError as ex:
    check('переименование: edit — теперь файловый инструмент',
          'path' in str(ex))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

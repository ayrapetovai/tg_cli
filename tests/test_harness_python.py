# -*- coding: utf-8 -*-
"""Юнит-тесты п74: тул python — прямое исполнение Python-кода без
файла на диске (тикет из чата с ботом, 2026-12-21).

Проверяет: вывод и код возврата (формат как у shell, 2A), объединение
stderr, необработанное исключение, валидацию аргументов, лимит размера
кода 256 KB (7B), суррогаты, синтаксический пречек compile() до
спавна (п76), таймаут (честная ошибка + убийство дерева процессов +
grace), stdin внутри скрипта пуст — EOF (1A),
интерпретатор sys.executable (3A), окружение TGCLI_CHAT_ID/
PYTHONIOENCODING, кириллицу в выводе, workdir (резолв + доступ по всей
системе), импорт локального модуля из cwd и отсутствие __pycache__
(-B, 6A), усечение большого вывода (переиспользование _shell_preview),
аудит в journal.log (старт до результата; число символов, sha256,
превью ≤500 символов — 4A; полного кода в логе нет), схему и диспетч
демона.

Запуск: python test_harness_python.py (cwd не важен).
"""
import json
import logging
import os
import shutil
import subprocess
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
from tg_cli.harness_tools import ExecOpts, ToolError, execute
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_python_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
# На Windows rmtree асинхронна: каталог может ещё «существовать»
for _ in range(20):
    if not TMP.exists():
        break
    time.sleep(0.1)
(TMP / 'zzwork').mkdir(parents=True, exist_ok=True)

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


# 1. Вывод и код возврата (2A: формат как у shell)
r = execute('python', {'code': "print('hello')"}, WD)
check('python: вывод и код возврата 0',
      r.startswith('exit code: 0') and 'hello' in r)
r = execute('python', {'code': 'raise SystemExit(3)'}, WD)
check('python: ненулевой код возврата виден модели',
      r.startswith('exit code: 3'))
r = execute('python', {'code':
                     'import sys; sys.stderr.write("err\\n")'}, WD)
check('python: stderr объединён с stdout', 'err' in r)
r = execute('python', {'code': 'raise ValueError("boom")'}, WD)
check('python: необработанное исключение — rc 1 + traceback',
      r.startswith('exit code: 1') and 'Traceback' in r
      and 'boom' in r)

# 2. Валидация аргументов
try:
    execute('python', {'code': ''}, WD)
    check('python: пустой код — ошибка', False)
except ToolError as e:
    check('python: пустой код — ошибка', 'код не задан' in str(e))
try:
    execute('python', {'code': 42}, WD)
    check('python: код не строка — ошибка', False)
except ToolError:
    check('python: код не строка — ошибка', True)
r = execute('python', {'code': '   \n  '}, WD)
check('python: код из пробелов — no-op, код возврата 0',
      r.startswith('exit code: 0'))

# 3. Лимит размера (7B) и суррогаты
try:
    execute('python', {'code': '#' * (256 * 1024 + 1)}, WD)
    check('python: размер свыше 256 KB — ошибка', False)
except ToolError as e:
    check('python: размер свыше 256 KB — ошибка',
          'превышает лимит' in str(e))
try:
    execute('python', {'code': chr(0xD800)}, WD)
    check('python: одиночный суррогат — ошибка', False)
except ToolError as e:
    check('python: одиночный суррогат — ошибка', 'кодировка' in str(e))

# 3b. Синтаксический пречек: compile() до спавна (п76, v1.48.128)
try:
    execute('python', {'code': 'def f(:\n    pass\n'}, WD)
    check('python: синтаксическая ошибка — ошибка с номером строки',
          False)
except ToolError as e:
    check('python: синтаксическая ошибка — ошибка с номером строки',
          'синтаксическая ошибка' in str(e) and 'строке 1' in str(e))
_bomb = {'called': False}
_orig_popen = subprocess.Popen


def _bomb_popen(*args, **kwargs):
    _bomb['called'] = True
    return _orig_popen(*args, **kwargs)


subprocess.Popen = _bomb_popen
try:
    try:
        execute('python', {'code': 'x === 1\n'}, WD)
    except ToolError:
        pass
finally:
    subprocess.Popen = _orig_popen
check('python: синтаксическая ошибка — процесс не спавнится',
      not _bomb['called'])

# 4. Таймаут (убийство + grace, как у shell)
t0 = time.time()
try:
    execute('python', {'code': 'import time; time.sleep(60)',
                     'timeout': 1}, WD)
    check('python: таймаут — честная ошибка', False)
except ToolError as e:
    check('python: таймаут — честная ошибка',
          'не завершился' in str(e) and time.time() - t0 < 25)
r = execute('python', {'code': 'print("ok")', 'timeout': 999999}, WD)
check('python: таймаут сверх потолка — срезан, скрипт жив',
      'exit code: 0' in r and 'ok' in r)
# Валидация аргумента, а не болевой таймаут выполнения (мутационное
# ревью 2026-12-22: ранний вариант ловил любой ToolError): сообщение
# валидации + Popen-бонба (процесс не спавнится; паттерн как выше)
_bomb0 = {'called': False}
_orig_popen0 = subprocess.Popen


def _bomb_popen0(*args, **kwargs):
    _bomb0['called'] = True
    return _orig_popen0(*args, **kwargs)


subprocess.Popen = _bomb_popen0
try:
    execute('python', {'code': 'print(1)', 'timeout': 0}, WD)
    check('python: нулевой таймаут — ошибка', False)
except ToolError as e:
    check('python: нулевой таймаут — сообщение валидации',
          'положительным' in str(e))
finally:
    subprocess.Popen = _orig_popen0
check('python: нулевой таймаут — процесс не спавнился',
      not _bomb0['called'])

# 5. stdin внутри скрипта пуст (1A)
r = execute('python', {'code':
                     'import sys; print(repr(sys.stdin.read()))'}, WD)
check('python: stdin внутри скрипта пуст (EOF)', "''" in r)

# 6. Интерпретатор (3A) и окружение
r = execute('python', {'code': 'import sys; print(sys.executable)'}, WD)
check('python: интерпретатор — sys.executable (питон демона)',
      sys.executable in r)
r = execute('python', {'code':
                     'import os; print(os.environ.get('
                     '"TGCLI_CHAT_ID"))'}, WD, opts=ExecOpts(chat_id='42'))
check('python: TGCLI_CHAT_ID в окружении', '42' in r)
r = execute('python', {'code':
                     'import os; print(os.environ.get('
                     '"PYTHONIOENCODING"))'}, WD)
check('python: PYTHONIOENCODING=utf-8 в окружении', 'utf-8' in r)

# 7. Кириллица в выводе
r = execute('python', {'code': "print('Привет мир')"}, WD)
check('python: кириллица в выводе — читаемо', 'Привет мир' in r)

# 8. workdir (резолв + доступ по всей системе, как у shell)
r = execute('python', {'code': 'import os; print(os.getcwd())',
                     'workdir': 'zzwork'}, WD)
check('python: workdir — скрипт видит подкаталог', 'zzwork' in r)
WIDE = TMP.parent / 'tgcli_python_wide'
WIDE.mkdir(parents=True, exist_ok=True)
r = execute('python', {'code': 'import os; print(os.getcwd())',
                     'workdir': str(WIDE)}, WD)
check('python: абсолютный workdir вне — разрешён',
      'tgcli_python_wide' in r)

# 9. -B: импорт локального модуля из cwd работает, __pycache__ нет
moddir = TMP / 'modpkg'
moddir.mkdir(exist_ok=True)
(moddir / 'mymod.py').write_text('VALUE = 42\n', encoding='utf-8')
r = execute('python', {'code':
                     'import sys\n'
                     f'sys.path.insert(0, r"{moddir}")\n'
                     'import mymod\n'
                     'print(mymod.VALUE)'}, WD)
check('python: импорт локального модуля из workdir — работает',
      'exit code: 0' in r and '42' in r)
check('python: -B — __pycache__ рядом с модулем не создан',
      not (moddir / '__pycache__').exists())

# 10. Большой вывод — усечение (переиспользование _shell_preview)
r = execute('python', {'code':
                     'for i in range(3000): print(f"line {i}")'}, WD)
check('python: большой вывод — превью и пометка с путём файла',
      'truncated: showing 500 of 3000 lines' in r
      and 'full output saved to' in r)

# 11. Аудит в журнале tg_cli (4A): старт до результата; число
# символов, sha256, превью; полного кода в логе нет
records = []


class Capture(logging.Handler):
    def emit(self, record):
        records.append(record.getMessage())


log = logging.getLogger('tg_cli')
log.setLevel(logging.INFO)   # в демоне уровень ставит setup_logging
h = Capture()
log.addHandler(h)
audit_code = "print('audit-me')"
try:
    execute('python', {'code': audit_code}, WD, opts=ExecOpts(chat_id='7'))
    long_code = ('print(1)\n' * 2000) + '# TAIL_MARKER_XYZ\n'
    execute('python', {'code': long_code}, WD, opts=ExecOpts(chat_id='8'))
finally:
    log.removeHandler(h)
start_idx = next((i for i, m in enumerate(records)
                  if 'harness python: старт' in m and 'чат=7' in m),
                 None)
res_idx = next((i for i, m in enumerate(records)
                if 'harness python:' in m and 'rc=0' in m
                and 'чат=7' in m), None)
check('python: аудит — лог СТАРТА до результата (порядок)',
      start_idx is not None and res_idx is not None
      and start_idx < res_idx)
check('python: аудит — число символов, sha256, начало кода',
      start_idx is not None
      and f'код={len(audit_code)} симв.' in records[start_idx]
      and 'sha256=' in records[start_idx]
      and 'audit-me' in records[start_idx])
start8 = next((m for m in records
               if 'harness python: старт' in m and 'чат=8' in m), None)
check('python: аудит — превью ≤500 симв., полного кода в логе нет',
      start8 is not None and len(start8) < 1200
      and not any('TAIL_MARKER_XYZ' in m for m in records))

# 12. Таймаут с потомком — убивается ДЕРЕВО (как у shell, инцидент
#     2026-12-18: демон-внук держал stdout-трубку — воркер висел
#     вечно)
if sys.platform == 'win32':
    def _pid_alive(pid):
        p = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH'],
                           capture_output=True, text=True)
        return str(pid) in (p.stdout or '')

    def _wait_dead(pid, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not _pid_alive(pid):
                return True
            time.sleep(0.2)
        return not _pid_alive(pid)

    pidfile = TMP / 'python_tree_pid.txt'
    tree_code = (
        'import os, subprocess, sys, time\n'
        'child = subprocess.Popen([sys.executable, "-c", '
        '"import time; time.sleep(300)"])\n'
        f'with open(r"{pidfile}", "w") as f:\n'
        '    f.write(str(os.getpid()) + " " + str(child.pid))\n'
        'time.sleep(120)\n')
    try:
        execute('python', {'code': tree_code, 'timeout': 3}, WD)
        check('python: таймаут с потомком — ошибка', False)
        check('python: таймаут — дерево убито (родитель+потомок)',
              False)
    except ToolError as e:
        check('python: таймаут с потомком — ошибка',
              'не завершился' in str(e))
        if pidfile.exists():
            parent_pid, child_pid = pidfile.read_text().split()
            check('python: таймаут — дерево убито (родитель+потомок)',
                  _wait_dead(int(child_pid))
                  and _wait_dead(int(parent_pid)))
        else:
            check('python: таймаут — дерево убито (родитель+потомок)',
                  False)

# 13. Демон: схема и диспетч
ADMIN_ID = '777'


class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


p = TMP / 'cfg.json'
p.write_text(json.dumps({'token': 'x', 'owner_id': ADMIN_ID,
                         'harness': {'enabled': True, 'model': 'm',
                                     'workdir': WD}},
                        ensure_ascii=False), encoding='utf-8')
cfg = Config(p)
d = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                       {ADMIN_ID}, 'allow')
check('harness_tools: python в TOOL_NAMES',
      'python' in harness_tools.TOOL_NAMES)
check('agentd: python в HARNESS_TOOL_NAMES',
      'python' in agentd.HARNESS_TOOL_NAMES)
schema = next(s for s in agentd.HARNESS_TOOL_SCHEMAS
              if s['function']['name'] == 'python')
check('схема python: required=code, свойства code/workdir/timeout',
      schema['function']['parameters']['required'] == ['code']
      and set(schema['function']['parameters']['properties'])
      == {'code', 'workdir', 'timeout'})
d._turn_ctx._harness_chat = '99'
r = d._harness_tool('python', {'code':
                             'import os; print(os.environ.get('
                             '"TGCLI_CHAT_ID"))'})
check('диспетч: python через _harness_tool (чат из контекста)',
      'exit code: 0' in r and '99' in r)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
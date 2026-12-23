# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 12 харнеса: инструмент shell.

Проверяет: вывод и код возврата, объединение stderr, таймаут
(остановка + честная ошибка), усечение большого вывода (весь в
временный файл + превью), рабочий каталог (аргумент; доступ по всей
системе — confinement снят 2026-12-18),
окружение TGCLI_CHAT_ID и PYTHONIOENCODING=utf-8 у детей, посрочный
декод вывода (п44: cp866/cp1251/utf-8/смешанный — читаемый), пустая
команда/битый таймаут, override
шелла (harness.shell), аудит в client.log (в т.ч. лог СТАРТА команды
— фикс 2026-12-18), схемы доходят до модели, диспетч демона,
свойство конфига harness_shell, убийство ДЕРЕВА процессов по
таймауту (фикс инцидента 2026-12-18: демон-внук держал
stdout-трубку — воркер висел вечно).

Запуск: python test_harness_shell.py (cwd не важен).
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
from tg_cli.harness_tools import ToolError, execute
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_shell_unit'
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


# 1. Вывод и код возврата
r = execute('shell', {'command': 'echo hello'}, WD)
check('shell: вывод и код возврата 0',
      r.startswith('exit code: 0') and 'hello' in r)
r = execute('shell', {'command': 'exit 3'}, WD)
check('shell: ненулевой код возврата виден модели',
      r.startswith('exit code: 3'))
r = execute('shell', {'command': 'echo err 1>&2'}, WD)
check('shell: stderr объединён с stdout', 'err' in r)

# 2. Таймаут (п77: «медленная» команда по платформе — ping специфичен
# для cmd)
if sys.platform == 'win32':
    slow_cmd = 'ping -n 5 127.0.0.1 >nul'
else:
    slow_cmd = 'sleep 30'
try:
    execute('shell', {'command': slow_cmd, 'timeout': 1}, WD)
    check('shell: таймаут — честная ошибка', False)
except ToolError as e:
    check('shell: таймаут — честная ошибка', 'не завершилась' in str(e))

# 3. Усечение большого вывода (п77: генератор строк по платформе —
# for /l специфичен для cmd)
if sys.platform == 'win32':
    many_cmd = 'for /l %i in (1,1,3000) do @echo line %i'
else:
    many_cmd = ('i=1; while [ $i -le 3000 ]; do echo "line $i"; '
                'i=$((i + 1)); done')
r = execute('shell', {'command': many_cmd}, WD)
lines = r.splitlines()
check('shell: усечение — превью и пометка с путём файла',
      'truncated: showing 500 of 3000 lines' in r
      and 'full output saved to' in r)
path_part = r.split('full output saved to ')[-1].rstrip(']')
check('shell: полный вывод в файле',
      os.path.exists(path_part.strip())
      and len(open(path_part.strip(), encoding='utf-8')
              .read().splitlines()) == 3000)
check('shell: превью ограничено 500 строками', len(lines) == 502)

# 4. Рабочий каталог: любые пути по всей системе (confinement снят
#    решением владельца 2026-12-18). п77: команда «показать текущий
#    каталог» по платформе — cd в cmd печатает каталог, POSIX-sh молчит
#    (печатает pwd)
dir_cmd = 'cd' if sys.platform == 'win32' else 'pwd'
r = execute('shell', {'command': dir_cmd, 'workdir': 'zzwork'}, WD)
check('shell: workdir — команда видит подкаталог', 'zzwork' in r)
r = execute('shell', {'command': dir_cmd, 'workdir': '..'}, WD)
check('shell: workdir «..» вне каталога — команда выполняется',
      'exit code: 0' in r)
WIDE = TMP.parent / 'tgcli_shell_wide'
WIDE.mkdir(parents=True, exist_ok=True)
r = execute('shell', {'command': dir_cmd, 'workdir': str(WIDE)}, WD)
check('shell: абсолютный workdir вне — разрешён',
      'tgcli_shell_wide' in r)

# 5. Окружение TGCLI_CHAT_ID (п77: подстановка переменной по платформе —
# %VAR% у cmd, $VAR у POSIX-sh)
env_cmd = ('echo %TGCLI_CHAT_ID%' if sys.platform == 'win32'
           else 'echo $TGCLI_CHAT_ID')
r = execute('shell', {'command': env_cmd}, WD, chat_id='42')
check('shell: TGCLI_CHAT_ID в окружении', '42' in r)

# 6. Ошибочные аргументы
try:
    execute('shell', {'command': ''}, WD)
    check('shell: пустая команда — ошибка', False)
except ToolError:
    check('shell: пустая команда — ошибка', True)
try:
    execute('shell', {'command': 'echo ok', 'timeout': 'abc'}, WD)
    check('shell: битый таймаут — ошибка', False)
except ToolError:
    check('shell: битый таймаут — ошибка', True)
# Нулевой таймаут — валидация аргумента, а не болевой таймаут
# выполнения (мутационное ревью 2026-12-22: ранний вариант ловил
# любой ToolError и не различал валидацию и выполнение): сообщение
# валидации + Popen-бонба (процесс не спавнится; паттерн как в
# code-тестах)
_bomb0 = {'called': False}
_orig_popen0 = subprocess.Popen


def _bomb_popen0(*args, **kwargs):
    _bomb0['called'] = True
    return _orig_popen0(*args, **kwargs)


subprocess.Popen = _bomb_popen0
try:
    execute('shell', {'command': 'echo ok', 'timeout': 0}, WD)
    check('shell: нулевой таймаут — ошибка', False)
except ToolError as e:
    check('shell: нулевой таймаут — сообщение валидации',
          'положительным' in str(e))
finally:
    subprocess.Popen = _orig_popen0
check('shell: нулевой таймаут — процесс не спавнился',
      not _bomb0['called'])
r = execute('shell', {'command': 'echo ok', 'timeout': 999999}, WD)
check('shell: таймаут сверх потолка — срезан, команда жива',
      'exit code: 0' in r)

# 7. Override шелла (harness.shell)
ps = shutil.which('powershell') or shutil.which('pwsh')
if ps:
    r = execute('shell', {'command': 'Write-Output ok-ps'}, WD,
                shell_exe=ps)
    check('shell: override шелла (powershell -c)', 'ok-ps' in r)
else:
    check('shell: override шелла (powershell недоступен — пропуск)',
          True)

# 8. Аудит в журнал tg_cli
records = []


class Capture(logging.Handler):
    def emit(self, record):
        records.append(record.getMessage())


log = logging.getLogger('tg_cli')
log.setLevel(logging.INFO)   # в демоне уровень ставит setup_logging
h = Capture()
log.addHandler(h)
try:
    execute('shell', {'command': 'echo audit-me'}, WD, chat_id='7')
finally:
    log.removeHandler(h)
check('shell: аудит — запись в журнале (команда, код)',
      any('harness shell' in m and 'echo audit-me' in m and 'код=0' in m
          for m in records))
# Лог СТАРТА — до исполнения: висящая команда видна в диагностике
# (фикс 2026-12-18: результат логируется только по завершении —
# воркер, зависший на serve, не оставлял следов в логе)
start_idx = next((i for i, m in enumerate(records)
                  if 'harness shell: старт' in m
                  and 'echo audit-me' in m), None)
res_idx = next((i for i, m in enumerate(records)
                if 'echo audit-me' in m and 'код=0' in m), None)
check('shell: лог старта до результата (порядок)',
      start_idx is not None and res_idx is not None
      and start_idx < res_idx)
check('shell: лог старта — чат/команда/таймаут',
      start_idx is not None
      and 'чат=7' in records[start_idx]
      and 'таймаут=120s' in records[start_idx])

# 9. Конфиг: harness_shell
p = TMP / 'cfg_shell.json'
p.write_text(json.dumps({'token': 'x',
                         'harness': {'shell': '  pwsh  '}},
                        ensure_ascii=False), encoding='utf-8')
c = Config(p)
check('config: harness_shell читается и тримится', c.harness_shell == 'pwsh')
p.write_text(json.dumps({'token': 'x'}), encoding='utf-8')
check('config: harness_shell по умолчанию None',
      Config(p).harness_shell is None)

# 10. Демон: схема и диспетч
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
check('демон: схема shell в наборе', 'shell' in names)
d._harness_chat = '99'
r = d._harness_tool('shell', {'command': env_cmd})
check('диспетч: shell через _harness_tool (chat из контекста)',
      'exit code: 0' in r and '99' in r)

# 11. Убийство ДЕРЕВА процессов по таймауту (фикс инцидента
#     2026-12-18: демон-внук, переживший убитый cmd.exe, держал
#     stdout-трубку — subprocess.run висел вечно, воркер харнеса
#     вставал). Основной слой — taskkill /T /F (обходит связи
#     родитель-потомок во время убийства; членство в job через
#     cmd.exe не наследуется — эмпирика 2026-12-18); job-объект —
#     дополнительный слой (прямые цепи).
if sys.platform == 'win32':
    def _pid_alive(pid):
        r = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH'],
                           capture_output=True, text=True)
        return str(pid) in (r.stdout or '')

    def _wait_dead(pid, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not _pid_alive(pid):
                return True
            time.sleep(0.2)
        return not _pid_alive(pid)

    # a) родитель + потомок (дерево живо на момент убийства):
    #    taskkill /T /F убивает всё дерево — и родителя, и потомка
    spawner = TMP / 'spawner_parent.py'
    pidfile = TMP / 'spawner_pids.txt'
    spawner.write_text(
        'import os, subprocess, sys, time\n'
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(300)'])\n"
        'with open(sys.argv[1], "w") as f:\n'
        '    f.write(f"{os.getpid()} {child.pid}")\n'
        'time.sleep(120)\n', encoding='utf-8')
    try:
        execute('shell', {'command': f'python "{spawner}" "{pidfile}"',
                          'timeout': 2}, WD)   # п60: 3→2 с (спавнер
        # пишет pidfile за ~0.5 с; под параллельным прогоном запас есть)
        check('shell: таймаут с потомком — ошибка', False)
    except ToolError as e:
        parent_pid, child_pid = pidfile.read_text().split()
        check('shell: таймаут с потомком — ошибка',
              'не завершилась' in str(e))
        check('shell: таймаут — потомок убит (дерево)',
              _wait_dead(int(child_pid)))
        check('shell: таймаут — родитель убит',
              _wait_dead(int(parent_pid)))

    # b) осиротевший держатель трубки: родитель вышел сразу, потомок
    #    держит stdout — старый subprocess.run висел здесь вечно.
    #    Теперь воркер гарантированно возвращает управление в срок
    #    (таймаут + grace на сбор вывода); сам осиротевший процесс
    #    может выжить (после смерти родителя дерево через cmd.exe не
    #    догоняется — задокументированное ограничение; воркер от него
    #    не зависит)
    spawner2 = TMP / 'spawner_orphan.py'
    pidfile2 = TMP / 'spawner_orphan_pid.txt'
    spawner2.write_text(
        'import subprocess, sys\n'
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(300)'])\n"
        'with open(sys.argv[1], "w") as f:\n'
        '    f.write(str(child.pid))\n', encoding='utf-8')
    t0 = time.time()
    try:
        execute('shell', {'command': f'python "{spawner2}" "{pidfile2}"',
                          'timeout': 2}, WD)   # п60: 3→2 с (см. выше)
        check('shell: осиротевший держатель — ошибка, не зависание', False)
    except ToolError as e:
        check('shell: осиротевший держатель — ошибка, не зависание',
              'не завершилась' in str(e) and time.time() - t0 < 25)
        # приберём за тестом осиротевший процесс (мог выжить)
        orphan_pid = int(pidfile2.read_text())
        if _pid_alive(orphan_pid):
            subprocess.run(['taskkill', '/PID', str(orphan_pid), '/F'],
                           capture_output=True, timeout=10)

# 12. Кодировки вывода (п44, фикс 2026-12-18): Windows-команды отдают
#     вывод в OEM (cp866 — встроенные команды cmd, PowerShell) и ANSI
#     (cp1251 — standalone-exe, Python-дети) — обе single-byte, декод
#     «удачный», но кракозябры. Фикс: PYTHONIOENCODING=utf-8 в окружении
#     детей + посрочный декод utf-8 strict → CP по правдоподобию.
#     Юнит — на синтетических байтах; живые пробы — через execute.
dec = harness_tools._decode_shell_output
check('п44: utf-8 — без изменений',
      dec('Привет\nмир'.encode('utf-8')) == 'Привет\nмир')
check('п44: ascii — без изменений',
      dec(b'exit code: 0\r\n') == 'exit code: 0\r\n')
check('п44: пустой вывод — пустая строка', dec(b'') == '')
if sys.platform == 'win32':
    check('п44: строка cp866 (cmd builtin/PS) — читаемая',
          dec('Привет мир'.encode('cp866')) == 'Привет мир')
    check('п44: строка cp1251 (exe) — читаемая',
          dec('Текущая кодовая страница: 866'.encode('cp1251'))
          == 'Текущая кодовая страница: 866')
    # Вес рамок решающий (мутационное ревью 2026-12-22): заглавные
    # А-Я (cp1251 0xC0-0xDF) декодируются в cp866 ТОЛЬКО рамками
    # U+2500-25FF — при обнулении веса рамок неверная CP выходит в
    # ничью с верной и побеждает порядком кандидатов (OEM первым)
    frames = 'АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ'
    fb = frames.encode('cp1251')
    check('п44: неверная CP — только рамки; верная побеждает по весу',
          all(0x2500 <= ord(c) <= 0x25FF
              for c in fb.decode('cp866'))
          and dec(fb) == frames)
    check('п44: смешанный буфер — каждая строка в своей CP',
          dec(b'echo line\r\n' + 'Привет мир'.encode('cp866') + b'\r\n'
              + 'мир'.encode('utf-8') + b'\r\n'
              + 'Текущая кодовая страница'.encode('cp1251') + b'\r\n'
              + b'ascii only\r\n')
          == 'echo line\r\nПривет мир\r\nмир'
             '\r\nТекущая кодовая страница\r\nascii only\r\n')
    check('п44: бинарный мусор — без краша',
          isinstance(dec(bytes(range(256))), str))
    # живые пробы (машина: русская Windows, cp866/cp1251)
    r = execute('shell', {'command': 'echo Привет мир'}, WD)
    check('п44: echo кириллица — читаемо (builtin, OEM CP)',
          'Привет мир' in r)
    # п60: под параллельным прогоном консоль ребёнка иногда приходит
    # с CP 65001 (гонка аллокации консолей под нагрузкой; замерено:
    # соседние дети того же воркера видят 866), а chcp при CP 65001
    # печатает по-английски ('Active code page') — проба краснела.
    # Принудительно ставим OEM-страницу перед пробой: вывод
    # детерминированно русский cp866 — смысл пробы (декод ANSI-CP
    # читаем) сохранён и укреплён
    r = execute('shell', {'command': 'chcp 866 >nul & chcp'}, WD)
    check('п44: chcp — название страницы читаемо (exe, ANSI CP)',
          'страница' in r)
    r = execute('shell', {'command':
                          'python -c "import sys; '
                          'print(sys.stdout.encoding)"'}, WD)
    check('п44: stdout python-ребёнка — utf-8 (PYTHONIOENCODING)',
          'utf-8' in r.lower())
    r = execute('shell', {'command':
                          'python -c "print(\'Привет\')"'}, WD)
    check('п44: print кириллицы у python-ребёнка — читаемо',
          'Привет' in r)
    r = execute('shell', {'command':
                          'echo Привет & python -c "print(\'мир\')"'},
              WD)
    check('п44: смешанная команда — обе строки читаемы',
          'Привет' in r and 'мир' in r)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 12 харнеса: шелл-тул платформы (п113, п114).

С п113 (решение владельца 2026-12-24): имя тула = имя шелла
платформы (Windows — powershell, macOS — zsh, Linux — bash);
запуск через argv ([шелл, флаги, команда]) — строка команды не
проходит промежуточный парсинг обёртки; старое имя 'shell' —
совместимый алиас; оверрайд harness.shell убран.

С п114 (решение владельца 2026-12-25): выбор Windows-шелла на
старте демона ОДИН раз — pwsh (PowerShell 7+) при наличии, иначе
powershell.exe 5.1; результат кешируется (новый pwsh — только
после перезапуска демона).

Проверяет: вывод и код возврата, объединение stderr, таймаут
(остановка + честная ошибка), усечение большого вывода (весь в
временный файл + превью), рабочий каталог (аргумент; доступ по всей
системе — confinement снят 2026-12-18),
окружение TGCLI_CHAT_ID, PYTHONIOENCODING=utf-8 и NO_COLOR=1 (п160:
pwsh не рисует ANSI в pipe) у детей, маппинг
имён платформ (win32/darwin/linux), argv-запуск и UTF-8-префикс
PS (прецедент п44), п114-выбор (нет pwsh → powershell.exe; pwsh
в PATH / в известном пути → pwsh; кеширование — один раз),
удаление ключа конфига harness.shell, аудит
в journal.log (в т.ч. лог СТАРТА команды — фикс 2026-12-18), схемы
доходят до модели (платформенное имя, без алиаса), диспетч демона
(имя + алиас), выбор шелла на старте демона (п114), убийство ДЕРЕВА
процессов по таймауту (фикс инцидента 2026-12-18), посрочный декод
вывода (п44: cp866/cp1251/utf-8/смешанный — читаемый).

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
from tg_cli.config import Config, HARNESS_DEFAULTS
from tg_cli.harness_tools import ExecOpts, ToolError, execute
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

# п113: тул платформы + команды по платформе (PS-синтаксис vs POSIX)
SHELL_TOOL = harness_tools.shell_tool_name()
IS_WIN = sys.platform == 'win32'
if IS_WIN:
    slow_cmd = 'Start-Sleep -Seconds 30'
    many_cmd = '1..3000 | ForEach-Object { "line $_" }'
    dir_cmd = 'Get-Location'
    env_cmd = 'echo $env:TGCLI_CHAT_ID'
    err_cmd = "[Console]::Error.WriteLine('err')"
else:
    slow_cmd = 'sleep 30'
    many_cmd = ('i=1; while [ $i -le 3000 ]; do echo "line $i"; '
                'i=$((i + 1)); done')
    dir_cmd = 'pwd'
    env_cmd = 'echo $TGCLI_CHAT_ID'
    err_cmd = 'echo err >&2'


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# 1. Вывод и код возврата
r = execute(SHELL_TOOL, {'command': 'echo hello'}, WD)
check('shell: вывод и код возврата 0',
      r.startswith('exit code: 0') and 'hello' in r)
r = execute(SHELL_TOOL, {'command': 'exit 3'}, WD)
check('shell: ненулевой код возврата виден модели',
      r.startswith('exit code: 3'))
r = execute(SHELL_TOOL, {'command': err_cmd}, WD)
check('shell: stderr объединён с stdout', 'err' in r)

# 2. Таймаут (п77: «медленная» команда по платформе; PS — Start-Sleep)
try:
    execute(SHELL_TOOL, {'command': slow_cmd, 'timeout': 1}, WD)
    check('shell: таймаут — честная ошибка', False)
except ToolError as e:
    check('shell: таймаут — честная ошибка', 'не завершилась' in str(e))

# 3. Усечение большого вывода (п77: генератор строк по платформе;
#    PS — 1..3000 | ForEach-Object)
r = execute(SHELL_TOOL, {'command': many_cmd}, WD)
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
#    каталог» по платформе (PS — Get-Location, POSIX — pwd)
r = execute(SHELL_TOOL, {'command': dir_cmd, 'workdir': 'zzwork'}, WD)
check('shell: workdir — команда видит подкаталог', 'zzwork' in r)
r = execute(SHELL_TOOL, {'command': dir_cmd, 'workdir': '..'}, WD)
check('shell: workdir «..» вне каталога — команда выполняется',
      'exit code: 0' in r)
WIDE = TMP.parent / 'tgcli_shell_wide'
WIDE.mkdir(parents=True, exist_ok=True)
r = execute(SHELL_TOOL, {'command': dir_cmd, 'workdir': str(WIDE)}, WD)
check('shell: абсолютный workdir вне — разрешён',
      'tgcli_shell_wide' in r)

# 5. Окружение TGCLI_CHAT_ID (п77: подстановка переменной по платформе
#    — PS $env:ИМЯ, POSIX $VAR)
r = execute(SHELL_TOOL, {'command': env_cmd}, WD, opts=ExecOpts(chat_id='42'))
check('shell: TGCLI_CHAT_ID в окружении', '42' in r)

# 5b. п160: NO_COLOR=1 у детей (общий _run_env shell/python): юнит —
#     словарь функции; E2E — ребёнок видит переменную; Windows —
#     команда, рисующая цвета (таблица/warning pwsh), не оставляет
#     ANSI-кодов в результате (диагностика 2026-12-28: ~15
#     последовательностей на вывод netstat — токен-налог модели)
_env160 = harness_tools._run_env('42')
check('п160: _run_env — NO_COLOR=1 (наряду с TGCLI_CHAT_ID/'
      'PYTHONIOENCODING)',
      _env160.get('NO_COLOR') == '1'
      and _env160.get('TGCLI_CHAT_ID') == '42'
      and _env160.get('PYTHONIOENCODING') == 'utf-8')
if IS_WIN:
    r = execute(SHELL_TOOL, {'command': 'echo $env:NO_COLOR'}, WD)
    check('п160: ребёнок видит NO_COLOR=1 (E2E)',
          r.strip().endswith('1'))
    r = execute(SHELL_TOOL,
                {'command': "Write-Warning 'cvet'; Get-Process "
                            '| Select-Object -First 1 '
                            '| Format-Table -AutoSize'}, WD)
    check('п160: рисующая цвета команда — без ANSI-кодов в результате',
          'exit code: 0' in r and 'ProcessName' in r
          and '\x1b' not in r)
else:
    r = execute(SHELL_TOOL, {'command': 'echo $NO_COLOR'}, WD)
    check('п160: ребёнок видит NO_COLOR=1 (E2E)',
          r.strip().endswith('1'))

# 6. Ошибочные аргументы
try:
    execute(SHELL_TOOL, {'command': ''}, WD)
    check('shell: пустая команда — ошибка', False)
except ToolError:
    check('shell: пустая команда — ошибка', True)
try:
    execute(SHELL_TOOL, {'command': 'echo ok', 'timeout': 'abc'}, WD)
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
    execute(SHELL_TOOL, {'command': 'echo ok', 'timeout': 0}, WD)
    check('shell: нулевой таймаут — ошибка', False)
except ToolError as e:
    check('shell: нулевой таймаут — сообщение валидации',
          'положительным' in str(e))
finally:
    subprocess.Popen = _orig_popen0
check('shell: нулевой таймаут — процесс не спавнился',
      not _bomb0['called'])
r = execute(SHELL_TOOL, {'command': 'echo ok', 'timeout': 999999}, WD)
check('shell: таймаут сверх потолка — срезан, команда жива',
      'exit code: 0' in r)

# 7. п113: шелл-тул платформы — маппинг имён, argv-запуск, UTF-8
#    префикс PS, алиас в TOOL_NAMES
_orig_platform = sys.platform
try:
    sys.platform = 'win32'
    check('п113: win32 → powershell',
          harness_tools.shell_tool_name() == 'powershell')
    sys.platform = 'darwin'
    check('п113: darwin → zsh', harness_tools.shell_tool_name() == 'zsh')
    exe_d, flags_d, prefix_d = harness_tools._shell_spawn()
    check('п113: darwin spawn — zsh, флаги -c, без префикса',
          exe_d.endswith('zsh') and flags_d == ['-c'] and prefix_d == '')
    sys.platform = 'linux'
    check('п113: linux → bash', harness_tools.shell_tool_name() == 'bash')
    exe_l, flags_l, prefix_l = harness_tools._shell_spawn()
    check('п113: linux spawn — bash, флаги -c, без префикса',
          exe_l.endswith('bash') and flags_l == ['-c'] and prefix_l == '')
finally:
    sys.platform = _orig_platform

if IS_WIN:
    # п114: ожидаемый exe — pwsh (PATH или известные пути), если есть,
    # иначе powershell.exe 5.1; расчёт независимый от кода (сверка)
    _exp_pwsh = shutil.which('pwsh')
    if not _exp_pwsh:
        _exp_pwsh = next((p for p in harness_tools._PS_KNOWN_PATHS
                          if os.path.exists(p)), None)
    _exp_exe = _exp_pwsh or 'powershell.exe'
    exe, flags, prefix = harness_tools._shell_spawn()
    check('п113/п114: windows spawn — выбранный шелл (pwsh/powershell.exe)'
          ' + флаги PS',
          exe == _exp_exe and flags == ['-NoProfile', '-Command'])
    check('п113: windows spawn — UTF-8-префикс (прецедент п44)',
          '[Console]::OutputEncoding=[Text.Encoding]::UTF8' in prefix
          and '$OutputEncoding=[Text.Encoding]::UTF8' in prefix)

# 7b. п114: выбор PowerShell на старте демона — pwsh (7+), если есть,
#     иначе powershell.exe 5.1; выбор ОДИН раз (кеш по платформе)
if IS_WIN:
    _orig_which = shutil.which
    _orig_exists = os.path.exists
    try:
        # (а) pwsh нигде нет → powershell.exe 5.1
        harness_tools._SHELL_SPAWN_CACHE.clear()
        shutil.which = (lambda name: None if name == 'pwsh'
                        else _orig_which(name))
        os.path.exists = (lambda p: False if 'pwsh' in str(p)
                          else _orig_exists(p))
        exe_a, flags_a, _ = harness_tools._shell_spawn()
        check('п114: нет pwsh ни в PATH, ни в известных путях →'
              ' powershell.exe',
              exe_a == 'powershell.exe'
              and flags_a == ['-NoProfile', '-Command'])
        # (б) кеширование: повторный выбор не делает (один раз)
        _which_calls = []

        def _which_count(name):
            _which_calls.append(name)
            return ('C:\\fake7\\pwsh.exe' if name == 'pwsh'
                    else _orig_which(name))

        shutil.which = _which_count
        exe_b = harness_tools._shell_spawn()[0]
        check('п114: выбор один раз — кеш (pwsh не переспрашивается)',
              exe_b == exe_a and 'pwsh' not in _which_calls)
        # (в) pwsh в PATH → pwsh, флаги и UTF-8-префикс PS
        harness_tools._SHELL_SPAWN_CACHE.clear()
        shutil.which = (lambda name: 'C:\\fake7\\pwsh.exe'
                        if name == 'pwsh' else None)
        exe_c, flags_c, prefix_c = harness_tools._shell_spawn()
        check('п114: pwsh в PATH → pwsh + флаги и UTF-8-префикс PS',
              exe_c == 'C:\\fake7\\pwsh.exe'
              and flags_c == ['-NoProfile', '-Command']
              and '[Console]::OutputEncoding' in prefix_c)
        # (г) pwsh не в PATH, но есть в известных путях → известный путь
        harness_tools._SHELL_SPAWN_CACHE.clear()
        shutil.which = lambda name: None
        _known = harness_tools._PS_KNOWN_PATHS[0]
        os.path.exists = (lambda p: True if str(p) == _known
                          else _orig_exists(p))
        exe_d = harness_tools._shell_spawn()[0]
        check('п114: pwsh нет в PATH, есть в Program Files → он',
              exe_d == _known)
    finally:
        shutil.which = _orig_which
        os.path.exists = _orig_exists
        harness_tools._SHELL_SPAWN_CACHE.clear()

# argv-запуск: рекордер Popen (захват args/kwargs) поверх реального
# запуска безобидной команды
_cap = {}


def _cap_popen(args, **kwargs):
    _cap['args'] = args
    _cap['kwargs'] = kwargs
    return _orig_popen0(args, **kwargs)


subprocess.Popen = _cap_popen
try:
    r = execute(SHELL_TOOL,
                {'command': 'Write-Output cap-ok' if IS_WIN
                 else 'echo cap-ok'}, WD)
finally:
    subprocess.Popen = _orig_popen0
_args = _cap.get('args') or []
check('п113: запуск — Popen argv-списком, не строкой',
      isinstance(_cap.get('args'), list))
check('п113: argv — exe первый элемент',
      len(_args) >= 3
      and (IS_WIN and _args[0] == _exp_exe
           or str(_args[0]).endswith(('zsh', 'bash'))))
if IS_WIN:
    check('п113: argv — флаги -NoProfile -Command',
          _args[1:3] == ['-NoProfile', '-Command'])
    check('п113: argv — команда с UTF-8-префиксом',
          str(_args[-1]).startswith(
              '[Console]::OutputEncoding=[Text.Encoding]::UTF8')
          and str(_args[-1]).endswith('Write-Output cap-ok'))
check('п113: argv — команда последний аргумент',
      bool(_args) and 'cap-ok' in str(_args[-1]))
check('п113: shell=True не используется',
      not _cap.get('kwargs', {}).get('shell'))
check('п113: результат argv-запуска обычный',
      'exit code: 0' in r and 'cap-ok' in r)
check('п113: TOOL_NAMES — платформенное имя + алиас shell',
      SHELL_TOOL in harness_tools.TOOL_NAMES
      and 'shell' in harness_tools.TOOL_NAMES)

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
    execute(SHELL_TOOL, {'command': 'echo audit-me'}, WD, opts=ExecOpts(chat_id='7'))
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

# 9. Конфиг: оверрайд harness.shell убран (п113)
check('config: свойство harness_shell удалено',
      not hasattr(Config, 'harness_shell'))
check('config: HARNESS_DEFAULTS — ключ shell удалён',
      'shell' not in HARNESS_DEFAULTS)
p = TMP / 'cfg_shell.json'
p.write_text(json.dumps({'token': 'x',
                         'harness': {'enabled': True, 'model': 'm'}},
                        ensure_ascii=False), encoding='utf-8')
c = Config(p)
check('config: harness-секция без shell — Config живой',
      c.harness.get('enabled') is True)

# 10. Демон: схема и диспетч (платформенное имя; 'shell' — только
#     алиас диспетча, в схемах его нет)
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
names = {s['function']['name'] for s in agentd.HARNESS_TOOL_SCHEMAS}
check('демон: схема — платформенное имя в наборе', SHELL_TOOL in names)
check('демон: схема — алиаса shell нет', 'shell' not in names)
check('демон: HARNESS_TOOL_NAMES — имя платформы + алиас shell',
      SHELL_TOOL in agentd.HARNESS_TOOL_NAMES
      and 'shell' in agentd.HARNESS_TOOL_NAMES)
d._turn_ctx._harness_chat = '99'
r = d._harness_tool(SHELL_TOOL, {'command': env_cmd})
check('диспетч: платформенный тул через _harness_tool (chat из контекста)',
      'exit code: 0' in r and '99' in r)
r = d._harness_tool('shell',
                    {'command': 'Write-Output alias-ok' if IS_WIN
                     else 'echo alias-ok'})
check('диспетч: алиас shell через _harness_tool',
      'exit code: 0' in r and 'alias-ok' in r)
if IS_WIN:
    sch = next(s for s in agentd.HARNESS_TOOL_SCHEMAS
               if s['function']['name'] == SHELL_TOOL)
    check('схема: описание — PowerShell и cmd /c',
          'PowerShell' in sch['function']['description']
          and 'cmd /c' in sch['function']['description'])
    # п114: выбор шелла на старте демона — один раз (кеш),
    # _prime_harness_shell возвращает exe выбранного шелла
    _exp_prime = harness_tools.prime_shell()[0]
    check('п114: демон — выбор шелла на старте возвращает exe',
          d._prime_harness_shell() == _exp_prime)

# 11. Убийство ДЕРЕВА процессов по таймауту (фикс инцидента
#     2026-12-18: демон-внук, переживший убитый шелл, держал
#     stdout-трубку — subprocess.run висел вечно, воркер харнеса
#     вставал). Основной слой — taskkill /T /F (обходит связи
#     родитель-потомок во время убийства); job-объект —
#     дополнительный слой (прямые цепи).
if IS_WIN:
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

    def _read_pidfile(path, deadline=3.0):
        """Pidfile после таймаута: дерево уже убито — состояние файла
        финально, короткий опрос только на задержки ФС. None — spawner
        был убит до записи (гонка под нагрузкой), pid неизвестен."""
        end = time.time() + deadline
        while True:
            try:
                text = path.read_text().strip()
            except OSError:
                text = ''
            if text:
                return text
            if time.time() >= end:
                return None
            time.sleep(0.1)

    # a) родитель + потомок (дерево живо на момент убийства):
    #    taskkill /T /F убивает всё дерево — и родителя, и потомка.
    #    Таймаут 4 с: старт powershell.exe + python добавляет ~1 с
    #    к прежнему 2 с (спавнер пишет pidfile сразу за стартом).
    #    Гонка под параллельной нагрузкой (инцидент 2026-12-25):
    #    цепочка шелл→python стартует не мгновенно, и при тяжёлой
    #    нагрузке таймаут может сработать РАНЬШЕ записи pidfile —
    #    spawner убивается деревом до записи, и проверять убийство
    #    нечем. До 3 попыток (pidfile не записался — повторяем);
    #    после всех — честный FAIL с диагностикой, не тихий пропуск.
    spawner = TMP / 'spawner_parent.py'
    pidfile = TMP / 'spawner_pids.txt'
    spawner.write_text(
        'import os, subprocess, sys, time\n'
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(300)'])\n"
        'with open(sys.argv[1], "w") as f:\n'
        '    f.write(f"{os.getpid()} {child.pid}")\n'
        'time.sleep(120)\n', encoding='utf-8')
    err = None
    pids = None
    for _ in range(3):
        pidfile.unlink(missing_ok=True)   # старое между попытками не читать
        err = None
        try:
            execute(SHELL_TOOL, {'command': f'python "{spawner}" "{pidfile}"',
                                 'timeout': 4}, WD)
        except ToolError as e:
            err = e
        pids = _read_pidfile(pidfile)
        if err is not None and pids and len(pids.split()) == 2:
            break
    check('shell: таймаут с потомком — ошибка',
          err is not None and 'не завершилась' in str(err))
    parts = pids.split() if pids else []
    check('shell: таймаут — потомок убит (дерево)',
          len(parts) == 2 and _wait_dead(int(parts[1])))
    check('shell: таймаут — родитель убит',
          len(parts) == 2 and _wait_dead(int(parts[0])))

    # b) осиротевший держатель трубки: родитель вышел сразу, потомок
    #    держит stdout — старый subprocess.run висел здесь вечно.
    #    Теперь воркер гарантированно возвращает управление в срок
    #    (таймаут + grace на сбор вывода); сам осиротевший процесс
    #    может выжить (после смерти родителя дерево не догоняется —
    #    задокументированное ограничение; воркер от него не зависит)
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
        execute(SHELL_TOOL, {'command': f'python "{spawner2}" "{pidfile2}"',
                             'timeout': 4}, WD)
        check('shell: осиротевший держатель — ошибка, не зависание', False)
    except ToolError as e:
        check('shell: осиротевший держатель — ошибка, не зависание',
              'не завершилась' in str(e) and time.time() - t0 < 25)
        # приберём за тестом осиротевший процесс (мог выжить). Та же
        # гонка под нагрузкой: spawner мог быть убит ДО записи
        # pidfile — уборка best-effort; незнакомый осиротевший
        # потомок доживёт свои 300 с сам (воркер от него не зависит)
        pids2 = _read_pidfile(pidfile2)
        if pids2:
            orphan_pid = int(pids2)
            if _pid_alive(orphan_pid):
                subprocess.run(['taskkill', '/PID', str(orphan_pid), '/F'],
                               capture_output=True, timeout=10)

# 12. Кодировки вывода (п44, фикс 2026-12-18): PS 5.1 в pipe пишет
#     OEM — дляstdout принудительный UTF-8-префикс (_shell_spawn),
#     OEM-байты от детей (cmd /c, chcp) покрывает посрочный декод
#     utf-8 strict → CP по правдоподобию. Юнит — на синтетических
#     байтах; живые пробы — через execute.
dec = harness_tools._decode_shell_output
check('п44: utf-8 — без изменений',
      dec('Привет\nмир'.encode('utf-8')) == 'Привет\nмир')
check('п44: ascii — без изменений',
      dec(b'exit code: 0\r\n') == 'exit code: 0\r\n')
check('п44: пустой вывод — пустая строка', dec(b'') == '')
if IS_WIN:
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
    # (PS echo с двумя словами печатает две строки — берём одну
    # строку в кавычках, смысл пробы: кириллица UTF-8-префикса
    # читаема)
    r = execute(SHELL_TOOL, {'command': "echo 'Привет мир'"}, WD)
    check('п44: echo кириллица — читаемо (UTF-8-префикс PS)',
          'Привет мир' in r)
    # OEM-байты: cmd-дети пишут в консоли свою CP — форсируем 866
    # перед chcp (иначе под нагрузкой консоль ребёнка иногда
    # приходит с CP 65001 и chcp печатает по-английски): вывод
    # детерминированно русский cp866 — смысл пробы (декод ANSI-CP
    # читаем) сохранён
    r = execute(SHELL_TOOL,
                {'command': 'cmd /c "chcp 866 >nul & chcp"'}, WD)
    check('п44: chcp через cmd /c — название страницы читаемо (OEM)',
          'страница' in r)
    r = execute(SHELL_TOOL,
                {'command': 'python -c "import sys; '
                            'print(sys.stdout.encoding)"'}, WD)
    check('п44: stdout python-ребёнка — utf-8 (PYTHONIOENCODING)',
          'utf-8' in r.lower())
    r = execute(SHELL_TOOL,
                {'command': 'python -c "print(\'Привет\')"'}, WD)
    check('п44: print кириллицы у python-ребёнка — читаемо',
          'Привет' in r)
    r = execute(SHELL_TOOL,
                {'command': 'echo Привет; python -c "print(\'мир\')"'},
                WD)
    check('п44: смешанная команда (;) — обе строки читаемы',
          'Привет' in r and 'мир' in r)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
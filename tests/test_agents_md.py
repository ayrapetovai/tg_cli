# -*- coding: utf-8 -*-
"""Юнит-тесты инструкций AGENTS.md (2026-12-21, вариант А по образцу opencode).

Матрица:
  * collect_instructions: пусто (нет источников) — ''; глобальный файл —
    рендер «Instructions from: <путь>\\n<контент>»; отсутствующий файл —
    молча пусто (норма); пустой файл — блок с пустым контентом (как у
    opencode);
  * граница workdir (вариант A п81, 2026-12-25): AGENTS.md самой рабочей
    директории; предки не читаются (обход вверх не идёт); отсутствие —
    INFO-лог с объяснением границы (log_missing=False — без лога: путь
    оценки контекста, решение владельца 2026-12-25);
  * порядок и дедупликация: глобальный файл первым; глобальный == файл
    workdir — один раз;
  * потолок размера: файл больше max_bytes пропускается, ровно max_bytes —
    входит (граница); дефолт — 512 КБ (opencode SessionInstructions.MAX_BYTES);
  * доп. источники: явный путь, glob-шаблон (сортировка), отсутствующий
    путь и пустые/нестроковые записи — молча пропускаются;
  * конфиг: дефолты (True/None/[]), agents_md=False, обрезка пробелов,
    extra — список с фильтрацией, мусор (не список) — пусто;
  * интеграция Harness: админ-ход — блок после системного промпта и до
    блока Current chat; user-ход — промпт без инжекта; agents_md=False —
    без инжекта; Session.workdir приоритетнее дефолта harness.workdir;
    context_usage НЕ ищет AGENTS.md (поиск — только на активном ходе,
    решение владельца 2026-12-25).

Запуск: python test_agents_md.py (cwd не важен).
"""
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tg_cli import harness as harness_mod
from tg_cli.config import HARNESS_DEFAULTS, Config
from tg_cli.harness import (AGENTS_MD_MAX_BYTES, AGENTS_MD_NAME, Harness, SYSTEM_PROMPT_ADMIN,
                            SYSTEM_PROMPT_USER, collect_instructions, HandleOpts, InstrOpts)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


def write_file(path, content):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding='utf-8')
    return str(p)


def render(files):
    """Эталонный рендер opencode: блоки через пустую строку."""
    return '\n\n'.join('Instructions from: %s\n%s' % (p, c)
                       for p, c in files)


TMP = Path(tempfile.gettempdir()) / 'tgcli_agents_md_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

# 1. Базовый сборщик
empty = collect_instructions()
check('пусто: нет источников — пустая строка', empty == '')

g = write_file(TMP / 'g' / AGENTS_MD_NAME, 'глобальные правила')
check('глобальный файл: рендер «Instructions from: <путь>\\n<контент>»',
      collect_instructions(global_path=g)
      == 'Instructions from: %s\n%s' % (g, 'глобальные правила'))
check('глобальный файл отсутствует — молча пусто',
      collect_instructions(global_path=str(TMP / 'нет' / AGENTS_MD_NAME)) == '')

e = write_file(TMP / 'e' / AGENTS_MD_NAME, '')
check('пустой файл: блок с пустым контентом (как у opencode)',
      collect_instructions(global_path=e)
      == 'Instructions from: %s\n' % e)

# 2. Граница workdir (вариант A п81): читается только сама директория,
#    предки — нет; отсутствие — INFO-лог с объяснением, почему обход
#    не пошёл выше
class _LogCap(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


root = str(TMP / 'walk')
f_root = write_file(os.path.join(root, AGENTS_MD_NAME), 'корень дерева')
f_sub = write_file(os.path.join(root, 'sub', AGENTS_MD_NAME), 'поддерево')
deep = os.path.join(root, 'sub', 'deep')
os.makedirs(deep, exist_ok=True)
missing = str(TMP / 'нетТакой')
cap = _LogCap()
# юнит-тест: setup_logging не вызывался — уровень логгера NOTSET (эффект
# WARNING), INFO отсёкся бы до хендлера; живой демон получает INFO в setup
_old_level = harness_mod._log.level
harness_mod._log.setLevel(logging.INFO)
harness_mod._log.addHandler(cap)
try:
    out_found = collect_instructions(workdir=os.path.join(root, 'sub'))
    n_found = len(cap.records)
    out_deep = collect_instructions(workdir=deep)
    out_missing = collect_instructions(workdir=missing)
finally:
    harness_mod._log.removeHandler(cap)
    harness_mod._log.setLevel(_old_level)
check('граница: AGENTS.md самой workdir — инжектится',
      out_found == render([(f_sub, 'поддерево')]))
check('граница: файл родительской директории — не читается (обход не вверх)',
      'корень дерева' not in out_found)
check('лог: файл найден — записей нет', n_found == 0)
check('граница: директория без файла (deep, несуществующая) — пусто, не падает',
      out_deep == '' and out_missing == '')
msgs = [r.getMessage() for r in cap.records[n_found:]]
check('лог: отсутствие — по одной INFO-записи на вызов с объяснением границы',
      len(msgs) == 2
      and all('AGENTS.md не найден в пределах рабочей директории' in m
              for m in msgs))
check('лог: запись отсутствия содержит путь workdir',
      any(os.path.abspath(deep) in m for m in msgs)
      and any(missing in m for m in msgs))
# log_missing=False (решение владельца 2026-12-25, вариант б): путь
# оценки контекста (agent status) границу не логирует — сбор тот же
cap_q = _LogCap()
harness_mod._log.setLevel(logging.INFO)
harness_mod._log.addHandler(cap_q)
try:
    out_q = collect_instructions(workdir=missing, log_missing=False)
    out_q2 = collect_instructions(workdir=deep, log_missing=False)
finally:
    harness_mod._log.removeHandler(cap_q)
    harness_mod._log.setLevel(_old_level)
check('лог: log_missing=False — записей нет, сбор не меняется',
      out_q == '' and out_q2 == '' and not cap_q.records)

# 2b. Кэш чтения (решение владельца 2026-12-25): перечитывание файла
#     только при изменении (штамп (mtime, size)); одинаковые mtime+size
#     — кэш-хит (ограничение: разрешение временных меток ФС)
c_dir = str(TMP / 'cache')
c_path = write_file(TMP / 'cache' / AGENTS_MD_NAME, 'версия А')
out_a = collect_instructions(workdir=c_dir)
check('кэш: первое чтение — контент на месте', 'версия А' in out_a)
write_file(TMP / 'cache' / AGENTS_MD_NAME, 'версия БББББ')   # размер иной
out_b = collect_instructions(workdir=c_dir)
check('кэш: изменение файла (размер) — перечитан',
      'версия БББББ' in out_b and 'версия А' not in out_b)
# Детерминизм: фиксируем штамп кэша и пишем файл ТОГО ЖЕ размера
# (mtime-тик ФС может не успеть измениться — но мы ставим его явно)
_st = os.stat(c_path)
write_file(TMP / 'cache' / AGENTS_MD_NAME, 'версия ЖЖЖЖЖ')   # размер тот же
os.utime(c_path, (_st.st_mtime, _st.st_mtime))               # mtime кэша
out_c = collect_instructions(workdir=c_dir)
check('кэш: тот же mtime+размер — кэш-хит (контент не перечитан)',
      'версия БББББ' in out_c and 'версия ЖЖЖЖЖ' not in out_c)
os.utime(c_path, (_st.st_mtime + 5, _st.st_mtime + 5))
out_d = collect_instructions(workdir=c_dir)
check('кэш: изменение mtime — перечитан', 'версия ЖЖЖЖЖ' in out_d)
check('граница: workdir=None — только глобальный/доп.',
      collect_instructions(workdir=None, global_path=g)
      == render([(g, 'глобальные правила')]))

# 3. Порядок и дедупликация: глобальный первым; глобальный == файл workdir —
#    один раз
out = collect_instructions(workdir=os.path.join(root, 'sub'),
                           global_path=f_root)
check('порядок: глобальный файл первым, workdir вторым',
      out.index('Instructions from: %s' % f_root)
      < out.index('Instructions from: %s' % f_sub))
out = collect_instructions(workdir=os.path.join(root, 'sub'),
                           global_path=f_sub)
check('дедупликация: глобальный совпадает с файлом workdir — один раз',
      out.count('Instructions from: %s' % f_sub) == 1)

# 4. Потолок размера: граница включительно
big = write_file(TMP / 'big' / AGENTS_MD_NAME, 'x' * 11)
small = write_file(TMP / 'small' / AGENTS_MD_NAME, 'y' * 10)
out = collect_instructions(global_path=big, max_bytes=10)
check('потолок: файл больше max_bytes — пропущен', out == '')
out = collect_instructions(global_path=small, max_bytes=10)
check('граница: ровно max_bytes — входит',
      out == 'Instructions from: %s\n%s' % (small, 'y' * 10))
check('дефолтный потолок — 512 КБ (opencode MAX_BYTES)',
      AGENTS_MD_MAX_BYTES == 512 * 1024)

# 5. Доп. источники
d1 = write_file(TMP / 'extra' / 'a.md', 'первый')
d2 = write_file(TMP / 'extra' / 'b.md', 'второй')
out = collect_instructions(extra=[str(TMP / 'extra' / '*.md')])
check('glob-шаблон: файлы в сортировке',
      out == render([(d1, 'первый'), (d2, 'второй')]))
out = collect_instructions(extra=[str(TMP / 'extra' / 'a.md'),
                                  str(TMP / 'extra' / 'нет.md'),
                                  '', '   ', None, 42])
check('доп.: явный путь + мусор/пропуски — только существующий',
      out == render([(d1, 'первый')]))
out = collect_instructions(global_path=d1,
                           extra=[str(TMP / 'extra' / 'a.md')])
check('доп.: дедупликация с глобальным — один раз',
      out.count('Instructions from: %s' % d1) == 1)

# 6. Конфиг: дефолты и свойства
check('HARNESS_DEFAULTS: ключи agents_md* на месте',
      HARNESS_DEFAULTS.get('agents_md') is True
      and HARNESS_DEFAULTS.get('agents_md_global') is None
      and HARNESS_DEFAULTS.get('agents_md_extra') == [])


def cfg_with(data):
    """Config с файлом: data — содержимое."""
    p = TMP / ('cfg_%d.json' % abs(hash(json.dumps(data, sort_keys=True,
                                                   default=str))))
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Config(p)


c = cfg_with({'harness': {'enabled': True, 'model': 'm'}})
check('дефолты: agents_md=True, global=None, extra=[]',
      c.harness_agents_md is True
      and c.harness_agents_md_global is None
      and c.harness_agents_md_extra == [])
c = cfg_with({'harness': {'agents_md': False,
                          'agents_md_global': '  P \\ ',
                          'agents_md_extra': [' p1 ', '', '  ', 7]}})
check('agents_md=False — выключено', c.harness_agents_md is False)
check('agents_md_global: пробелы — строка', c.harness_agents_md_global == 'P \\')
check('agents_md_global: пусто — None',
      cfg_with({'harness': {'agents_md_global': '   '}})
      .harness_agents_md_global is None)
check('agents_md_extra: обрезка и фильтрация мусора',
      c.harness_agents_md_extra == ['p1', '7'])
check('agents_md_extra: не список — пусто',
      cfg_with({'harness': {'agents_md_extra': 'строка'}})
      .harness_agents_md_extra == [])

# 7. Интеграция Harness (FakeLLM — сценарные ответы)
def text_resp(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 0, 'completion_tokens': 0,
                      'total_tokens': 0}}


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({'messages': [dict(m) for m in messages],
                           'tools': tools})
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return item


wd = str(TMP / 'harness_wd')
f_wd = write_file(os.path.join(wd, AGENTS_MD_NAME), 'правила воркдира')
f_glob = write_file(TMP / 'harness_g' / AGENTS_MD_NAME, 'глобальное правило')

llm = FakeLLM([text_resp('ок')])
h = Harness(llm, instr=InstrOpts(agents_md_global=f_glob, workdir=wd))
h.handle(1, 'привет', opts=HandleOpts(is_admin=True))
sys_msg = llm.calls[0]['messages'][0]['content']
check('админ-ход: блок инструкций в системном промпте',
      'Instructions from: %s' % f_wd in sys_msg)
check('админ-ход: порядок — глобальный до проектного',
      sys_msg.index('Instructions from: %s' % f_glob)
      < sys_msg.index('Instructions from: %s' % f_wd))
check('админ-ход: блок после системного промпта',
      sys_msg.startswith(SYSTEM_PROMPT_ADMIN))
check('админ-ход: блок до рантайм-контекста чата',
      sys_msg.index('Instructions from:') < sys_msg.index('# Current chat'))

llm = FakeLLM([text_resp('ок')])
h_user = Harness(llm, instr=InstrOpts(agents_md_global=f_glob, workdir=wd))
h_user.handle(2, 'привет')   # не-админ
check('user-ход: промпт без инжекта (SYSTEM_PROMPT_USER дословно)',
      llm.calls[0]['messages'][0]['content'] == SYSTEM_PROMPT_USER)

llm = FakeLLM([text_resp('ок')])
h2 = Harness(llm, instr=InstrOpts(agents_md=False, agents_md_global=f_glob, workdir=wd))
h2.handle(3, 'привет', opts=HandleOpts(is_admin=True))
check('agents_md=False: инжекта нет',
      'Instructions from:' not in
      llm.calls[0]['messages'][0]['content'])

# Session.workdir приоритетнее дефолта harness.workdir
other = str(TMP / 'harness_other')
f_other = write_file(os.path.join(other, AGENTS_MD_NAME), 'правила другой сессии')
llm = FakeLLM([text_resp('ок')])
h3 = Harness(llm, instr=InstrOpts(workdir=wd))
h3.sessions.get(4).workdir = other
h3.handle(4, 'привет', opts=HandleOpts(is_admin=True))
sys_msg = llm.calls[0]['messages'][0]['content']
check('Session.workdir: приоритет над дефолтом harness.workdir',
      ('Instructions from: %s' % f_other in sys_msg)
      and ('Instructions from: %s' % f_wd not in sys_msg))

# context_usage: оценка НЕ ищет AGENTS.md (решение владельца
# 2026-12-25: поиск — только на активном ходе) — оценка от инструкций
# не зависит
empty_wd = str(TMP / 'ctx_empty')
os.makedirs(empty_wd, exist_ok=True)
big = write_file(TMP / 'ctx_big' / AGENTS_MD_NAME, 'x' * 5000)
llm_a = FakeLLM([text_resp('ок')])
h_a = Harness(llm_a, instr=InstrOpts(agents_md_global=big, workdir=empty_wd))
h_a.handle(11, 'привет', opts=HandleOpts(is_admin=True))
llm_b = FakeLLM([text_resp('ок')])
h_b = Harness(llm_b, instr=InstrOpts(workdir=empty_wd))
h_b.handle(11, 'привет', opts=HandleOpts(is_admin=True))
u_a = h_a.context_usage(11)
u_b = h_b.context_usage(11)
check('context_usage: оценка не ищет AGENTS.md (не зависит от инструкций)',
      u_a is not None and u_b is not None and u_a['est'] == u_b['est'])

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

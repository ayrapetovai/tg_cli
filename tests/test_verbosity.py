# -*- coding: utf-8 -*-
"""Юнит-тесты п118/п118.1: ЖИВАЯ сводка активности хода (verbose).

Решения владельца 2026-12-25: демон БЕЗ участия LLM ведёт в чат
сообщение-сводку активности хода — ОТДЕЛЬНОЕ сообщение, которое
РАСТЁТ по мере отработки тулзов (первая строка — send, следующие
дописываются правкой того же сообщения; «дописываем в предыдущее
сообщение, если оно есть»). Строки — текст-наррация модели рядом с
вызовами либо фразы категорий тулзов; рендер — markdown-политика
ответа. п118.1-уточнение 2026-12-25: каждая строка сводки начинается
со стрелки «→ » — маркер границ (наррации многострочные, без маркера
границы не читаются). п118.1-уточнение 2 2026-12-25: статистика
вызовов инструментов на каждом шаге — суффикс состава тулзов в
скобках; соседний повтор — счётчик ×N вместо тихого дедупа. Гейты: harness.verbosity (dialog/verbose/verbatim;
дефолт dialog); только ходы админа (user-роли всегда dialog); тулзов не
было — сводки нет; системные ответы не сводятся. п118.1 — живой
вывод на границах итераций (callback on_activity харнеса), а не
дописывание в конец ответа (как было в п118 v1). п118.2 (решение
владельца 2026-12-25, вариант 1): доставка посреди хода — отчёт
модели (send/send_media/forward) закрывает сводку, следующая
строка начинает НОВОЕ сообщение под отчётом (только новые строки;
старая сводка — запись ранних шагов).

Запуск: python test_verbosity.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli import secrets_store
from tg_cli.agentd_harness import (_TURN_SUMMARY_ARROW,
                                   _TURN_SUMMARY_LINE_CAP,
                                   _TURN_SUMMARY_TOTAL_CAP,
                                   _turn_summary_line)
from tg_cli.api import TelegramError
from tg_cli.config import Config
from tg_cli.harness import Harness, LLMError, HandleHooks, HandleOpts, RunOpts
from tg_cli.harness_proc import shell_tool_name

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_verbosity'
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


_cfg_n = [0]


def _cfg_path(section):
    """Файл конфига в своём подкаталоге: runtime.db секций не
    пересекается (прецедент test_harness_send_retry)."""
    _cfg_n[0] += 1
    dd = TMP / f'cfg{_cfg_n[0]}'
    dd.mkdir(parents=True, exist_ok=True)
    p = dd / 'cfg.json'
    p.write_text(json.dumps({'token': 'x', 'harness': section},
                            ensure_ascii=False), encoding='utf-8')
    return p


def make_cfg(section):
    return Config(_cfg_path(section))


def make_daemon(api, section):
    ctx = SimpleNamespace(config=Config(_cfg_path(section)), api=api)
    return agentd.AgentDaemon(ctx, None, 'open')


# ---- A. Конфиг: harness.verbosity ----------------------------------

check('конфиг: ключа нет — dialog (дефолт)',
      make_cfg({'enabled': True, 'model': 'm'}).harness_verbosity
      == 'dialog')
check('конфиг: verbose принимается',
      make_cfg({'verbosity': 'verbose'}).harness_verbosity == 'verbose')
check('конфиг: регистр и пробелы не важны',
      make_cfg({'verbosity': ' VERBOSE '}).harness_verbosity == 'verbose')
check('конфиг: verbatim принимается (зарезервирован)',
      make_cfg({'verbosity': 'verbatim'}).harness_verbosity == 'verbatim')
check('конфиг: мусор — dialog',
      all(make_cfg({'verbosity': v}).harness_verbosity == 'dialog'
          for v in (123, '', 'x', None, ['verbose'], True)))

# ---- B. Харнес: сбор активности + живой callback -------------------


class FakeLLM:
    """Сценарный клиент: ответы по порядку, последний — повторяется."""

    def __init__(self, resps):
        self.resps = list(resps)
        self.calls = 0

    def complete(self, messages, tools=None):
        i = min(self.calls, len(self.resps) - 1)
        self.calls += 1
        return self.resps[i]


def _resp(text, calls=None, total=10):
    return {'text': text, 'tool_calls': calls or [],
            'usage': {'prompt_tokens': total // 2,
                      'completion_tokens': total - total // 2,
                      'total_tokens': total}}


_TOOLS = [{'type': 'function',
           'function': {'name': 'read', 'description': 'чтение',
                        'parameters': {}}}]

seen = []
h = Harness(FakeLLM([ _resp('изучаю файлы', [{'id': '1', 'name': 'read', 'arguments': '{}'}]), _resp('готово'), ]),
            run=RunOpts(executor=lambda name, args: 'ok', tool_schemas=_TOOLS, max_iters=5))
r = h.handle(10,
             'посмотри',
             opts=HandleOpts(is_admin=True),
             hooks=HandleHooks(on_activity=lambda act: seen.append(act)))
check('харнес: callback на итерацию с тулзами (текст + имена)',
      seen == [{'text': 'изучаю файлы', 'tools': ['read']}])
check('харнес: ответ и счётчик итераций как обычно',
      r['text'] == 'готово' and r['iterations'] == 1)
check('харнес: активность собрана как раньше (ключ результата)',
      r['activity'] == [{'text': 'изучаю файлы', 'tools': ['read']}])

seen2 = []
h2 = Harness(FakeLLM([_resp('простой ответ')]))
r2 = h2.handle(11,
               'привет',
               opts=HandleOpts(is_admin=True),
               hooks=HandleHooks(on_activity=lambda a: seen2.append(a)))
check('харнес: тулзов не было — callback не вызван, активность пуста',
      seen2 == [] and r2['activity'] == [])


def _bad_hook(act):
    raise RuntimeError('сбой хука')


h3 = Harness(FakeLLM([ _resp('ok', [{'id': '1', 'name': 'read', 'arguments': '{}'}]), _resp('готово'), ]),
             run=RunOpts(executor=lambda name, args: 'ok', tool_schemas=_TOOLS, max_iters=5))
r3 = h3.handle(12, 'посмотри', opts=HandleOpts(is_admin=True), hooks=HandleHooks(on_activity=_bad_hook))
check('харнес: провал callback хода не роняет (ответ цел)',
      r3['text'] == 'готово' and r3['iterations'] == 1)

# ---- C. Строки сводки (чистые функции) -----------------------------

check('строка: текст модели приоритетнее категорий',
      _turn_summary_line({'text': 'читаю конфиг', 'tools': ['read']})
      == 'читаю конфиг (read)')
check('строка: текст усечён до потолка',
      (lambda t: t.startswith('x' * _TURN_SUMMARY_LINE_CAP)
       and t.endswith('…'))(
           _turn_summary_line({'text': 'x' * 900, 'tools': []})))
check('строка: категории тулзов без дублей',
      _turn_summary_line({'text': None,
                          'tools': ['read', 'glob', 'grep']})
      == 'изучаю файлы (read, glob, grep)')
check('строка: шелл — имя платформы и алиас; python — код',
      _turn_summary_line({'tools': [shell_tool_name()]})
      == f'выполняю команды ({shell_tool_name()})'
      and _turn_summary_line({'tools': ['shell']})
      == 'выполняю команды (shell)'
      and _turn_summary_line({'tools': ['python']})
      == 'выполняю код (python)')
check('строка: несколько категорий — в порядке тулзов',
      _turn_summary_line({'tools': ['write', 'shell']})
      == 'правлю файлы, выполняю команды (write, shell)')
check('строка: доставочные тулзы — не рабочая активность',
      _turn_summary_line({'tools': ['send', 'forward', 'send_media']})
      == '')
check('строка: неизвестный тул — по имени',
      _turn_summary_line({'tools': ['custom']})
      == 'использую custom (custom)')
check('строка: состав тулзов — повторы ×N в порядке первого '
      'вхождения',
      _turn_summary_line({'text': None,
                          'tools': ['read', 'glob', 'read']})
      == 'изучаю файлы (read ×2, glob)')
check('строка: доставочные тулзы вне состава (при наррации)',
      _turn_summary_line({'text': 'шлю отчёт',
                          'tools': ['send', 'read']})
      == 'шлю отчёт (read)')

# ---- D. Демон: живой хук сводки (_live_summary_hook) ---------------


class SumAPI:
    """send_message — успех (message_id последовательные);
    edit_message_text — записи; edit_fails — TelegramError."""

    def __init__(self, edit_fails=False):
        self.sent = []
        self.edited = []
        self.edit_fails = edit_fails
        self.n = 0

    def send_message(self, chat, text, **kw):
        self.n += 1
        self.sent.append((chat, text, kw))
        return {'message_id': 100 + self.n, 'date': 1}

    def edit_message_text(self, chat, message_id, text, **kw):
        if self.edit_fails:
            raise TelegramError('Bad Request: message to edit not found')
        self.edited.append((chat, message_id, text, kw))
        return True

    def send_chat_action(self, chat):
        return True


_SEC = {'enabled': True, 'model': 'm'}

api = SumAPI()
d = make_daemon(api, _SEC)
hook = d._live_summary_hook('100')
hook({'text': 'изучаю файлы', 'tools': ['read']})
check('живая: первая строка — сообщение создано (send), чат верен, '
      'стрелка в начале',
      len(api.sent) == 1 and api.sent[0][0] == '100'
      and api.sent[0][1] == _TURN_SUMMARY_ARROW + 'изучаю файлы (read)'
      and not api.edited)
hook({'text': None, 'tools': ['write']})
check('живая: вторая строка — выросла правкой (полный блок, стрелка '
      'в каждой строке)',
      len(api.edited) == 1 and api.edited[0][1] == 101
      and api.edited[0][2] == (_TURN_SUMMARY_ARROW
                               + 'изучаю файлы (read)\n'
                               + _TURN_SUMMARY_ARROW
                               + 'правлю файлы (write)'))
check('живая: рендер как у ответа (parse_mode=HTML)',
      api.edited[0][3].get('parse_mode') == 'HTML')
hook({'text': None, 'tools': ['write']})
check('живая: соседний повтор — счётчик ×2 правкой (не тихий '
      'пропуск)',
      len(api.edited) == 2
      and api.edited[1][2] == (_TURN_SUMMARY_ARROW
                               + 'изучаю файлы (read)\n'
                               + _TURN_SUMMARY_ARROW
                               + 'правлю файлы (write) ×2'))
hook({'text': None, 'tools': ['write']})
check('живая: ещё повтор — счётчик ×3',
      len(api.edited) == 3
      and api.edited[2][2].endswith('правлю файлы (write) ×3'))

api_ar = SumAPI()
d_ar = make_daemon(api_ar, _SEC)
hook_ar = d_ar._live_summary_hook('100')
hook_ar({'text': 'строка\nвнутри', 'tools': ['read']})
check('живая: стрелка только в начало строки-отчёта (внутренний '
      'перенос наррации — без маркера)',
      api_ar.sent[0][1]
      == _TURN_SUMMARY_ARROW + 'строка\nвнутри (read)')

api_d = SumAPI()
d_d = make_daemon(api_d, _SEC)
hook_d = d_d._live_summary_hook('100')
hook_d({'text': None, 'tools': ['send', 'forward']})
check('живая: только доставочные тулзы — сообщение не создано',
      not api_d.sent and not api_d.edited)


api_e = SumAPI(edit_fails=True)
d_e = make_daemon(api_e, _SEC)
hook_e = d_e._live_summary_hook('100')
hook_e({'text': 'а', 'tools': ['read']})
check('живая: создание удалось (send при edit_fails)',
      len(api_e.sent) == 1)
hook_e({'text': 'б', 'tools': ['write']})
check('живая: провал правки — рост прекращён, ход не упал',
      not api_e.edited)


class FailSendAPI(SumAPI):
    def send_message(self, chat, text, **kw):
        self.n += 1
        raise TelegramError('сетевой сбой')


api_s = FailSendAPI()
d_s = make_daemon(api_s, _SEC)
hook_s = d_s._live_summary_hook('100')
hook_s({'text': 'а', 'tools': ['read']})
hook_s({'text': 'б', 'tools': ['write']})
check('живая: провал создания — одна попытка, рост прекращён',
      api_s.n == 1 and not api_s.edited)

api_c = SumAPI()
d_c = make_daemon(api_c, _SEC)
hook_c = d_c._live_summary_hook('100')
big = 'x' * 400   # строка 401 символ (ниже потолка строки 500)
for i in range(10):
    hook_c({'text': f'{big}{i}', 'tools': ['read']})
# сумма легла в потолок (_TURN_SUMMARY_TOTAL_CAP): 7 строк встало
# (1 send + 6 правок), остальные отброшены
check('живая: потолок суммы — сообщение не растёт сверх',
      len(api_c.sent) == 1 and len(api_c.edited) == 6)

# ---- D2. п118.2: сводка переоткрывается после доставки ---------------

api_r = SumAPI()
d_r = make_daemon(api_r, _SEC)
hook_r = d_r._live_summary_hook('100')
hook_r({'text': 'изучаю файлы', 'tools': ['read']})   # сводка #101
hook_r({'text': None, 'tools': ['send']})             # отчёт — вклад пуст
check('п118.2: доставочный act — сводка не правится',
      not api_r.edited)
hook_r({'text': 'правлю файлы', 'tools': ['write']})  # НОВОЕ сообщение
check('п118.2: строка после отчёта — новое сообщение '
      '(не правка старого)',
      len(api_r.sent) == 2 and api_r.sent[1][1]
      == _TURN_SUMMARY_ARROW + 'правлю файлы (write)')
hook_r({'text': None, 'tools': ['read']})
check('п118.2: следующие строки — правка новой сводки '
      '(только новые строки)',
      len(api_r.edited) == 1 and api_r.edited[0][1] == 102
      and api_r.edited[0][2] == (_TURN_SUMMARY_ARROW
                                 + 'правлю файлы (write)\n'
                                 + _TURN_SUMMARY_ARROW
                                 + 'изучаю файлы (read)'))

# наррация рядом с доставкой: строка в текущую сводку, затем закрытие
api_n = SumAPI()
d_n = make_daemon(api_n, _SEC)
hook_n = d_n._live_summary_hook('100')
hook_n({'text': 'а', 'tools': ['read']})              # #101
hook_n({'text': 'шлю отчёт', 'tools': ['send']})      # правка #101 + закрытие
check('п118.2: наррация рядом с доставкой — дописана в текущую '
      'сводку',
      len(api_n.sent) == 1 and len(api_n.edited) == 1
      and api_n.edited[0][1] == 101
      and api_n.edited[0][2].endswith('шлю отчёт'))
hook_n({'text': 'б', 'tools': ['write']})             # НОВОЕ сообщение
check('п118.2: после отчёта — новое сообщение с новой строкой',
      len(api_n.sent) == 2 and api_n.sent[1][1]
      == _TURN_SUMMARY_ARROW + 'б (write)')

# несколько доставок (в одном act и подряд) — одно переоткрытие
api_m = SumAPI()
d_m = make_daemon(api_m, _SEC)
hook_m = d_m._live_summary_hook('100')
hook_m({'text': 'а', 'tools': ['read']})
hook_m({'text': None, 'tools': ['send', 'forward']})  # две доставки
hook_m({'text': None, 'tools': ['send']})             # и ещё одна
hook_m({'text': 'б', 'tools': ['write']})
check('п118.2: несколько доставок — переоткрытие одно, новое '
      'сообщение с новыми строками',
      len(api_m.sent) == 2 and not api_m.edited
      and api_m.sent[1][1] == _TURN_SUMMARY_ARROW + 'б (write)')

# тулзы вне доставочных сводку не закрывают (регресс)
api_g = SumAPI()
d_g = make_daemon(api_g, _SEC)
hook_g = d_g._live_summary_hook('100')
hook_g({'text': 'а', 'tools': ['read']})
hook_g({'text': None, 'tools': ['edit_message']})     # «управляю сообщениями»
hook_g({'text': None, 'tools': ['read']})
check('п118.2: управленческие тулзы сводку не закрывают '
      '(рост продолжается в том же сообщении)',
      len(api_g.sent) == 1 and len(api_g.edited) == 2
      and api_g.edited[1][1] == 101)

# ---- E. End-to-end: _harness_answer с живой сводкой ----------------


class FakeHarness:
    """handle: записывает on_activity; при exc — бросает; иначе
    зовёт callback на каждый act из acts (имитация границ итераций)."""

    def __init__(self, r=None, exc=None, acts=None):
        self.r = r
        self.exc = exc
        self.acts = acts or []
        self.got = 'unset'

    def handle(self, *a, **kw):
        # п155: on_activity — в холдере hooks (HandleHooks); демон
        # передаёт hooks всегда (on_activity может быть None)
        hooks = kw.get('hooks')
        self.got = hooks.on_activity if hooks is not None else 'MISSING'
        if self.exc is not None:
            raise self.exc
        if callable(self.got):
            for act in self.acts:
                self.got(act)
        return self.r


def _result(sent=False):
    return {'text': 'готово', 'iterations': 2,
            'usage': {'prompt_tokens': 5, 'completion_tokens': 5,
                      'total_tokens': 10, 'cached_tokens': 0},
            'limited': False, 'sent': sent}


MSG = {'text': 'сделай', 'message_id': 5, 'admin': True}

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
fh = FakeHarness(r=_result(), acts=[{'text': 'работаю', 'tools': ['read']}])
d._core.harness = fh
d._harness_answer('100', dict(MSG))
check('e2e verbose: callback передан харнесу', callable(fh.got))
check('e2e verbose: живая сводка создана + ответ доставлен отдельно',
      len(api.sent) == 2
      and api.sent[0][1] == _TURN_SUMMARY_ARROW + 'работаю (read)'
      and api.sent[1][1] == 'готово' and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm'})   # dialog — дефолт
fh = FakeHarness(r=_result(), acts=[{'text': 'работаю', 'tools': ['read']}])
d._core.harness = fh
d._harness_answer('100', dict(MSG))
check('e2e dialog: callback не передан, сводки нет',
      fh.got is None and len(api.sent) == 1
      and api.sent[0][1] == 'готово' and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
fh = FakeHarness(r=_result(), acts=[{'text': 'работаю', 'tools': ['read']}])
d._core.harness = fh
msg_user = {'text': 'привет', 'message_id': 6}    # admin нет
d._harness_answer('100', msg_user)
check('e2e user-роль: verbose не действует — callback не передан',
      fh.got is None and len(api.sent) == 1 and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
fh = FakeHarness(r=_result(sent=True),
                 acts=[{'text': 'работаю', 'tools': ['read']}])
d._core.harness = fh
d._harness_answer('100', dict(MSG))
check('e2e итог через тул: ответ не пересылают, живая сводка на месте',
      len(api.sent) == 1
      and api.sent[0][1] == _TURN_SUMMARY_ARROW + 'работаю (read)'
      and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
fh = FakeHarness(exc=LLMError('провайдер упал'))
d._core.harness = fh
d._harness_answer('100', dict(MSG))
check('e2e сбой модели: квитанция доставлена, сводки нет',
      len(api.sent) == 1 and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
fh = FakeHarness(r=_result(), acts=[])   # тулзов не было
d._core.harness = fh
d._harness_answer('100', dict(MSG))
check('e2e ход без тулзов: сводка не создаётся',
      len(api.sent) == 1 and api.sent[0][1] == 'готово' and not api.edited)

shutil.rmtree(TMP, ignore_errors=True)

# ---- итог ----------------------------------------------------------
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('все проверки пройдены')
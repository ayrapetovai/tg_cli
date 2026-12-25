# -*- coding: utf-8 -*-
"""Юнит-тесты п118: verbose — сводка активности хода (решения
владельца 2026-12-25).

Демон БЕЗ участия LLM дописывает сводку активности хода в чат:
строки — текст-наррация модели рядом с вызовами либо фразы
категорий тулзов; дописывание — редактирование сообщения ответа
(полный текст + новая строка), рендер — markdown-политика ответа.
Гейты: harness.verbosity (dialog/verbose/verbatim; дефолт dialog);
только ходы админа (user-роли всегда dialog); тулзов не было —
сводки нет; итог send-тула не правится (сводка новым сообщением);
системные ответы не сводятся; доставка ответа не удалась —
сводка пропускается.

Запуск: python test_verbosity.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli import secrets_store
from tg_cli.agentd_harness import (_TURN_SUMMARY_LINE_CAP,
                                   _turn_summary_line,
                                   _turn_summary_lines)
from tg_cli.api import TelegramError
from tg_cli.config import Config
from tg_cli.harness import Harness, LLMError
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

# ---- B. Харнес: сбор активности итераций ---------------------------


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


llm = FakeLLM([
    _resp('изучаю файлы',
          [{'id': '1', 'name': 'read', 'arguments': '{}'}]),
    _resp('готово'),
])
h = Harness(llm, executor=lambda name, args: 'ok',
            tool_schemas=[{'type': 'function',
                           'function': {'name': 'read',
                                        'description': 'чтение',
                                        'parameters': {}}}],
            max_iters=5)
r = h.handle(10, 'посмотри', is_admin=True)
check('харнес: активность — текст модели + имена тулзов итерации',
      r['activity'] == [{'text': 'изучаю файлы', 'tools': ['read']}])
check('харнес: ответ и счётчик итераций как обычно',
      r['text'] == 'готово' and r['iterations'] == 1)

h2 = Harness(FakeLLM([_resp('простой ответ')]))
r2 = h2.handle(11, 'привет', is_admin=True)
check('харнес: тулзов не было — активность пуста',
      r2['activity'] == [])

# ---- C. Строки сводки (чистые функции) -----------------------------

check('строка: текст модели приоритетнее категорий',
      _turn_summary_line({'text': 'читаю конфиг', 'tools': ['read']})
      == 'читаю конфиг')
check('строка: текст усечён до потолка',
      (lambda t: t.startswith('x' * _TURN_SUMMARY_LINE_CAP)
       and t.endswith('…'))(
          _turn_summary_line({'text': 'x' * 900, 'tools': []})))
check('строка: категории тулзов без дублей',
      _turn_summary_line({'text': None,
                          'tools': ['read', 'glob', 'grep']})
      == 'изучаю файлы')
check('строка: шелл — имя платформы и алиас; python — код',
      _turn_summary_line({'tools': [shell_tool_name()]})
      == 'выполняю команды'
      and _turn_summary_line({'tools': ['shell']}) == 'выполняю команды'
      and _turn_summary_line({'tools': ['python']}) == 'выполняю код')
check('строка: несколько категорий — в порядке тулзов',
      _turn_summary_line({'tools': ['write', 'shell']})
      == 'правлю файлы, выполняю команды')
check('строка: доставочные тулзы — не рабочая активность',
      _turn_summary_line({'tools': ['send', 'forward', 'send_media']})
      == '')
check('строка: неизвестный тул — по имени',
      _turn_summary_line({'tools': ['custom']}) == 'использую custom')
check('строки: по одной на итерацию',
      _turn_summary_lines([{'text': 'а', 'tools': ['read']},
                           {'text': None, 'tools': ['write']}])
      == ['а', 'правлю файлы'])
check('строки: пустая активность — пусто',
      _turn_summary_lines([]) == [] and _turn_summary_lines(None) == [])

# ---- D/E. Демон: sent_out, дописывание, фолбэки --------------------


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
box = []
ok = d._send_answer('100', 'ответ', sent_out=box)
check('_send_answer: sent_out — сообщение при успехе',
      ok is True and len(box) == 1 and box[0]['message_id'] == 101)
check('_send_answer: без sent_out — как прежде (True)',
      d._send_answer('100', 'ответ') is True)

# Провал доставки: все попытки — TelegramError; очередь (tries=2)
_real_sleep = time.sleep
slept = []
time.sleep = lambda s: slept.append(s)
try:
    class FailAPI(SumAPI):
        def send_message(self, chat, text, **kw):
            self.n += 1
            raise TelegramError('сетевой сбой')

    api_f = FailAPI()
    d_f = make_daemon(api_f, _SEC)
    box_f = []
    ok_f = d_f._send_answer('100', 'ответ', sent_out=box_f)
    check('_send_answer: провал — False, sent_out пуст, очередь на месте',
          ok_f is False and box_f == [] and len(d_f.queue) == 1)
finally:
    time.sleep = _real_sleep

api = SumAPI()
d = make_daemon(api, _SEC)
d._append_turn_summary('100', '**жирный** ответ', {'message_id': 42},
                       [{'text': None, 'tools': ['read', 'shell']}])
check('сводка: дописана правкой сообщения ответа (одна)',
      len(api.edited) == 1 and api.edited[0][0] == '100'
      and api.edited[0][1] == 42 and not api.sent)
full = api.edited[0][2]
check('сводка: полный текст + строка; рендер как у ответа (HTML)',
      full.startswith('<b>жирный</b>') and 'ответ' in full
      and 'изучаю файлы, выполняю команды' in full)
check('сводка: parse_mode=HTML (markdown-политика)',
      api.edited[0][3].get('parse_mode') == 'HTML')

api2 = SumAPI(edit_fails=True)
d2 = make_daemon(api2, _SEC)
d2._append_turn_summary('100', 'ответ', {'message_id': 42},
                        [{'text': 'наррация', 'tools': []}])
check('сводка: провал правки — фолбэк отдельным сообщением',
      not api2.edited and len(api2.sent) == 1
      and api2.sent[0][1] == 'наррация')

api3 = SumAPI()
d3 = make_daemon(api3, _SEC)
d3._append_turn_summary('100', 'внутренний', None,
                        [{'text': None, 'tools': ['read']}])
check('сводка: сообщения нет — новое сообщение',
      not api3.edited and len(api3.sent) == 1
      and api3.sent[0][1] == 'изучаю файлы')

api4 = SumAPI()
d4 = make_daemon(api4, _SEC)
d4._append_turn_summary('100', 'ответ', {'message_id': 1}, [])
check('сводка: активности нет — вызовов нет',
      not api4.edited and not api4.sent)

# ---- F. End-to-end: _harness_answer с режимами ---------------------


class FakeHarness:
    def __init__(self, r=None, exc=None):
        self.r = r
        self.exc = exc

    def handle(self, *a, **kw):
        if self.exc is not None:
            raise self.exc
        return self.r


def _result(sent=False, activity=None):
    return {'text': 'готово', 'iterations': 2,
            'usage': {'prompt_tokens': 5, 'completion_tokens': 5,
                      'total_tokens': 10, 'cached_tokens': 0},
            'limited': False, 'sent': sent,
            'activity': activity if activity is not None
            else [{'text': 'работаю', 'tools': ['read']}]}


MSG = {'text': 'сделай', 'message_id': 5, 'admin': True}

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
d.harness = FakeHarness(r=_result())
d._harness_answer('100', dict(MSG))
check('e2e verbose: ответ доставлен, сводка дописана в него',
      len(api.sent) == 1 and api.sent[0][1] == 'готово'
      and len(api.edited) == 1 and api.edited[0][1] == 101
      and 'работаю' in api.edited[0][2])

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm'})   # dialog — дефолт
d.harness = FakeHarness(r=_result())
d._harness_answer('100', dict(MSG))
check('e2e dialog: ответ как обычно, сводки нет',
      len(api.sent) == 1 and api.sent[0][1] == 'готово' and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
d.harness = FakeHarness(r=_result())
msg_user = {'text': 'привет', 'message_id': 6}    # admin нет
d._harness_answer('100', msg_user)
check('e2e user-роль: verbose не действует — сводки нет',
      len(api.sent) == 1 and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
d.harness = FakeHarness(r=_result(sent=True))
d._harness_answer('100', dict(MSG))
check('e2e итог через тул: ответ не пересылают, сводка — новым '
      'сообщением',
      len(api.sent) == 1 and api.sent[0][1] == 'работаю'
      and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
d.harness = FakeHarness(exc=LLMError('провайдер упал'))
d._harness_answer('100', dict(MSG))
check('e2e сбой модели: квитанция доставлена, сводки нет',
      len(api.sent) == 1 and not api.edited)

api = SumAPI()
d = make_daemon(api, {'enabled': True, 'model': 'm',
                      'verbosity': 'verbose'})
d.harness = FakeHarness(r=_result(activity=[]))
d._harness_answer('100', dict(MSG))
check('e2e ход без тулзов: сводка не дописывается',
      len(api.sent) == 1 and not api.edited)

shutil.rmtree(TMP, ignore_errors=True)

# ---- итог ----------------------------------------------------------
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('все проверки пройдены')

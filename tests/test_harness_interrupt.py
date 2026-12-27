# -*- coding: utf-8 -*-
"""Юнит-тесты жёсткого прерывания хода харнеса (п50, PROPOSALS.md):
стоп-слово /stop прерывает ход СВОЕГО чата (решение владельца
2026-12-21); /stop пользователя в личном чате — жёсткое прерывание
без soft-флага (решение владельца 2026-12-22; в группах — только
админ).

Проверяет: чекпоинты цикла харнеса (граница итерации, перед каждым
тулом — TurnInterrupted с откатом истории к mark и steer_restore),
разрыв вызова модели (настоящий http.client: abort.fire()
размораживает блокирующий recv — TurnInterrupted вместо LLMError;
прерывание до запроса — без соединения), убийство дерева
shell-процесса (kill_live_procs), chat-scoped событие демона
(/stop чужого чата и отсутствие хода не прерывают; флаг квитанции
poll/wait остаётся), доставка квитанции (system — всегда; ask-слот
получает результат), сброс события/ручки в начале хода.

Стабы: FakeLLM, локальный сокет-сервер, настоящий shell-процесс.
Запуск: python test_harness_interrupt.py (cwd не важен)."""
import logging
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd, harness_tools
from tg_cli.harness import (Harness, LLMClient, LLMError, TurnInterrupted, LLMAbort, TokenBudget,
                            ClientOpts, CtxOpts, HandleHooks, HandleOpts, RunOpts)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


def text_resp(text, usage=None):
    return {'text': text, 'tool_calls': [],
            'usage': usage or {'prompt_tokens': 0, 'completion_tokens': 0,
                               'total_tokens': 0}}


def tool_resp(calls, usage=None):
    return {'text': None, 'tool_calls': calls,
            'usage': usage or {'prompt_tokens': 0, 'completion_tokens': 0,
                               'total_tokens': 0}}


class FakeLLM:
    """Сценарные ответы: по одному на вызов; последний переиспользуется.
    Элемент-исключение бросается при вызове. Хук on_call(n) — после
    записи вызова (n — номер вызова, 1-based): симуляция «/stop
    прилетел во время вызова»."""

    def __init__(self, script, on_call=None):
        self.script = list(script)
        self.calls = []
        self.on_call = on_call

    def complete(self, messages, tools=None):
        self.calls.append([dict(m) for m in messages])
        if self.on_call is not None:
            self.on_call(len(self.calls))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


# --- 1. Чекпоинты цикла (FakeLLM + interrupt_check) --------------------------

# 1a. Граница: /stop прилетел до первого complete — прерывание,
# квитанция, откат истории (user-сообщение снято)
h = Harness(FakeLLM([text_resp('не должно быть')]), run=RunOpts(interrupt_check=lambda: True))
r = h.handle('100', 'сделай')
check('граница: квитанция interrupted', r.get('interrupted') is True)
check('граница: system (доставка всегда)', r.get('system') is True)
check('граница: итераций 0', r['iterations'] == 0)
check('граница: текст ⏹ + граница итераций',
      r['text'].startswith('⏹') and 'граница итераций' in r['text'])
check('граница: история откачена', h.sessions.get('100').history == [])

# 1b. Тул: /stop во время первого complete (модель позвала тул) —
# прерывание ПЕРЕД исполнением; executor не дёргается; расход токенов
# до прерывания — в дневной потолок
stop1b = {'v': False}
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'shell', 'arguments': {}}],
                         usage={'prompt_tokens': 10,
                                'completion_tokens': 5,
                                'total_tokens': 15}),
               text_resp('не должно быть')],
              on_call=lambda n: stop1b.__setitem__('v', True)
              if n == 1 else None)
executed = []
budget = TokenBudget(1000)
h = Harness(llm,
            run=RunOpts(executor=lambda n, a: executed.append(n), interrupt_check=lambda: stop1b['v']),
            ctx=CtxOpts(budget=budget))
r = h.handle('100', 'сделай', opts=HandleOpts(is_admin=True))
check('тул: квитанция interrupted', r.get('interrupted') is True)
check('тул: имя инструмента в квитанции', 'shell' in r['text'])
check('тул: итерация 1', r['iterations'] == 1)
check('тул: executor не вызван', executed == [])
check('тул: история откачена', h.sessions.get('100').history == [])
check('тул: расход до прерывания в потолке', budget.spent('100') == 15)

# 1c. Фаза llm: исключение от транспорта — штамп итераций проставлен
llm = FakeLLM([TurnInterrupted('llm')])
h = Harness(llm, run=RunOpts(interrupt_check=lambda: False))
r = h.handle('100', 'сделай')
check('llm-фаза: квитанция interrupted', r.get('interrupted') is True)
check('llm-фаза: текст ⏹ + вызов модели',
      'вызов модели' in r['text'] and r['text'].startswith('⏹'))
check('llm-фаза: итерации проштампованы (0)', r['iterations'] == 0)
check('llm-фаза: история откачена', h.sessions.get('100').history == [])

# 1d. steer_restore: steer-сообщение внедрено на границе 0, прерывание
# на чекпоинте тула — откат вернул его в inbox демона (restore вызван)
restore = []
stop1d = {'v': False}
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'f', 'arguments': {}}])],
              on_call=lambda n: stop1d.__setitem__('v', True)
              if n == 1 else None)
h = Harness(llm, run=RunOpts(executor=lambda n, a: 'ok', interrupt_check=lambda: stop1d['v']))
r = h.handle('100',
             'сделай',
             hooks=HandleHooks(steer_drain=lambda: ['вот это учти'], steer_restore=lambda: restore.append(1)))
check('steer: restore вызван при прерывании', restore == [1])
check('steer: история откачена (steer-сообщение снято)',
      h.sessions.get('100').history == [])
check('steer: квитанция interrupted', r.get('interrupted') is True)

# --- 2. Разрыв вызова модели (настоящий http.client + сокет-сервер) ----------


class BlockServer:
    """Локальный HTTP-сервер: принял соединение, прочитал заголовок —
    блокируется на release (ответ не отправляет). conns — принятые
    соединения (сколько сервер успел принять)."""

    def __init__(self):
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(('127.0.0.1', 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.conns = []
        self.release = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        try:
            conn, _addr = self.srv.accept()
        except OSError:
            return
        self.conns.append(conn)
        try:
            data = b''
            while b'\r\n\r\n' not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            self.release.wait(20)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self.release.set()
        try:
            self.srv.close()
        except OSError:
            pass


# 2a. fire во время блокирующего вызова: shutdown сокета размораживает
# recv — TurnInterrupted (phase llm) вместо LLMError; немедленно
srv = BlockServer()
ab = LLMAbort()
c = LLMClient(f'http://127.0.0.1:{srv.port}/v1', 'k', 'm',
              opts=ClientOpts(timeout=5, abort=ab))


def fire_soon():
    time.sleep(0.3)
    ab.fire()


threading.Thread(target=fire_soon, daemon=True).start()
t0 = time.time()
try:
    c.complete([{'role': 'user', 'content': 'hi'}])
    check('llm-обрыв: подънят TurnInterrupted', False)
except TurnInterrupted as e:
    dt = time.time() - t0
    check('llm-обрыв: фаза llm', e.phase == 'llm')
    check('llm-обрыв: разморозил немедленно (< 10 c)', dt < 10)
except LLMError as e:
    check(f'llm-обрыв: не LLMError (получен {e})', False)
finally:
    srv.stop()

# 2b. Прерывание до запроса: /stop успел прилететь до complete —
# соединение не открываем, TurnInterrupted сразу
srv2 = BlockServer()
ab2 = LLMAbort()
ab2.fire()
c2 = LLMClient(f'http://127.0.0.1:{srv2.port}/v1', 'k', 'm',
               opts=ClientOpts(timeout=5, abort=ab2))
try:
    c2.complete([{'role': 'user', 'content': 'hi'}])
    check('llm-обрыв до запроса: подънят TurnInterrupted', False)
except TurnInterrupted:
    check('llm-обрыв до запроса: TurnInterrupted', True)
    check('llm-обрыв до запроса: соединение не открывалось',
          len(srv2.conns) == 0)
except LLMError:
    check('llm-обрыв до запроса: не LLMError', False)
finally:
    srv2.stop()

# --- 3. Дерево shell-процесса (kill_live_procs) ------------------------------

# 3a. Долгоиграющая команда: процесс в реестре живых — kill_live_procs
# убивает дерево, блокирующий communicate размораживается
wd = tempfile.mkdtemp(prefix='tgcli_int3_')
cmd = ('ping -n 60 127.0.0.1' if sys.platform == 'win32' else 'sleep 60')
res3 = {}


def run_shell3():
    try:
        res3['out'] = harness_tools.shell_run({'command': cmd}, wd)
    except Exception as e:      # noqa: BLE001 — тест ловит любой исход
        res3['err'] = e


th3 = threading.Thread(target=run_shell3, daemon=True)
th3.start()
deadline = time.time() + 5
while time.time() < deadline and not harness_tools._LIVE_PROCS:
    time.sleep(0.05)
check('shell: процесс в реестре живых', len(harness_tools._LIVE_PROCS) == 1)
t0 = time.time()
n_kill = harness_tools.kill_live_procs()
check('shell: kill_live_procs убил один', n_kill == 1)
th3.join(timeout=15)
check('shell: communicate разморозился (< 15 c)', not th3.is_alive())
check('shell: результат честный (exit code)',
      'exit code' in res3.get('out', ''))
check('shell: реестр пуст после завершения',
      not harness_tools._LIVE_PROCS)
shutil.rmtree(wd, ignore_errors=True)

# 3b. Пустой реестр — ноль убитых (ход без тулов)
check('shell: пустой реестр — ноль', harness_tools.kill_live_procs() == 0)

# --- 4. Демон: chat-scoped событие, квитанция, ask-слот ----------------------


class _Api4:
    def __init__(self):
        self.sent = []

    def send_chat_action(self, chat_id, action='typing'):
        return True

    def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return {'chat_id': chat_id, 'message_id': 1,
                'date': int(time.time()), 'text': text}


def _mk4():
    """Голый демон (прецедент test_agentd _mk18/_mk26) + атрибуты п50:
    событие прерывания, ручка разрыва, флаг квитанции, cond."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.log = logging.getLogger('test_int')
    d._run.owner_id = '42'
    d.stop_event = threading.Event()
    d.lock = threading.RLock()
    d.cond = threading.Condition(d.lock)
    d._ui.interrupt = False
    d._ui.interrupt_info = None
    d._turn._harness_busy = False
    d._ui._merge_window = 0.0
    d._turn._harness_turn_chat = None
    d._turn._harness_steer = {}
    d._turn_ctx._harness_chat = None
    d._turn._harness_stop = threading.Event()
    d._turn._harness_abort = None
    d._store.sent_log = []
    d._run.queue = []
    d.cfg = SimpleNamespace(send_md=False,
                            harness_steer=False)
    d.api = _Api4()
    d._core.harness = None
    return d


# 4a. Chat-scoped: /stop из чужого чата не ставит событие активного
# хода (решение владельца: прерывание не трогает чужой ход); флаг
# квитанции poll/wait поднимается как обычно
d = _mk4()
d._core.harness = Harness(FakeLLM([text_resp('ок')]))   # харнес включён
d._turn._harness_turn_chat = '100'
d._check_interrupt({'text': '/stop', 'chat_id': '200', 'message_id': 1,
                    'author_id': '42'})
check('scoping: чужой чат — флаг квитанции поднят', d._ui.interrupt is True)
check('scoping: чужой чат — событие не установлено',
      not d._turn._harness_stop.is_set())
check('scoping: подробности — chat_id', d._ui.interrupt_info['chat_id'] == '200')
d._check_interrupt({'text': '/stop плиз', 'chat_id': '100',
                    'message_id': 2, 'author_id': '42'})
check('scoping: чат хода — событие установлено', d._turn._harness_stop.is_set())
check('scoping: _harness_interrupted — True', d._harness_interrupted())

# 4b. Нет активного хода: флаг поднимается, событие не ставится
# (прерывать нечего)
d = _mk4()
d._check_interrupt({'text': '/stop', 'chat_id': '100', 'message_id': 1,
                    'author_id': '42'})
check('без хода: флаг поднят', d._ui.interrupt is True)
check('без хода: событие не установлено', not d._turn._harness_stop.is_set())

# 4c. Решение владельца 2026-12-22: /stop пользователя в ЛИЧНОМ
# чате работает — жёсткое прерывание (chat-scoped), БЕЗ soft-флага
# (квитанция poll/wait — только админ). В группах — только админ:
# гейт _process_updates (не-админ + группа к _check_interrupt не
# пускает)
def _gate4c(d, rec):
    """Ветка гейта _process_updates (решение 2026-12-22)."""
    if rec.get('admin'):
        d._check_interrupt(rec)
    elif rec.get('chat_type') == 'private':
        d._check_interrupt(rec, soft=False)


d = _mk4()
d._core.harness = Harness(FakeLLM([text_resp('ок')]))   # харнес включён
d._turn._harness_turn_chat = '100'
rec = {'text': '/stop', 'chat_id': '100', 'message_id': 3,
       'author_id': '777', 'chat_type': 'private'}
rec['admin'] = rec['author_id'] == d._run.owner_id   # строка _process_updates
_gate4c(d, rec)
check('пользователь: личный чат — событие установлено',
      d._turn._harness_stop.is_set())
check('пользователь: личный чат — soft-флаг не поднят',
      d._ui.interrupt is False)
# группа — не-админ не доходит до _check_interrupt (как раньше)
d = _mk4()
d._core.harness = Harness(FakeLLM([text_resp('ок')]))
d._turn._harness_turn_chat = '100'
rec = {'text': '/stop', 'chat_id': '100', 'message_id': 4,
       'author_id': '777', 'chat_type': 'group'}
rec['admin'] = rec['author_id'] == d._run.owner_id
_gate4c(d, rec)
check('пользователь: группа — событие не установлено',
      not d._turn._harness_stop.is_set())
check('пользователь: группа — флаг не поднят', d._ui.interrupt is False)

# 4d. Ручка разрыва: /stop чата хода fire'ит LLMAbort сессии; чужой
# чат — не fire'ит
d = _mk4()
d._core.harness = Harness(FakeLLM([text_resp('ок')]))   # харнес включён
ab4 = LLMAbort()
d._turn._harness_abort = ab4
d._turn._harness_turn_chat = '100'
d._check_interrupt({'text': '/stop', 'chat_id': '100', 'message_id': 4,
                    'author_id': '42'})
check('abort: fire при /stop чата хода', ab4.fired is True)
d = _mk4()
ab5 = LLMAbort()
d._turn._harness_abort = ab5
d._turn._harness_turn_chat = '100'
d._check_interrupt({'text': '/stop', 'chat_id': '200', 'message_id': 5,
                    'author_id': '42'})
check('abort: чужой чат — fire не случился', ab5.fired is False)

# 4e. Полный ход: /stop из чата хода во время первого вызова (модель
# позвала тул) — квитанция в чат (system: доставка всегда) и в
# ask-слот; ответ модели не доехал; история откачена
d = _mk4()
slot = {'result': None, 'done': threading.Event()}


def on_call4e(n):
    if n == 1:
        # «/stop прилетел» — как поток опроса демона зовёт _check_interrupt
        d._check_interrupt({'text': '/stop', 'chat_id': '100',
                            'message_id': 7, 'author_id': '42'})


llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'f', 'arguments': {}}]),
               text_resp('не должно дойти')], on_call=on_call4e)
d._core.harness = Harness(llm, run=RunOpts(executor=lambda n, a: 'ok', interrupt_check=d._harness_interrupted))
d._harness_turn('100', {'message_id': 6, 'text': 'сделай', 'admin': True,
                        'author_id': '42', 'ask_slot': slot})
sent4e = [t for _, t in d.api.sent]
check('ход: квитанция доставлена в чат (system — доставка всегда)',
      any(t.startswith('⏹') and 'прерван' in t for t in sent4e))
check('ход: ответ модели не доехал',
      not any('не должно дойти' in t for t in sent4e))
check('ход: ask-слот получил результат',
      slot['done'].is_set()
      and (slot['result'] or {}).get('text', '').startswith('⏹'))
check('ход: история откачена',
      d._core.harness.sessions.get('100').history == [])
check('ход: флаг хода снят', d._turn._harness_turn_chat is None)

# 4f. Сброс в начале хода: протухшие событие и ручка очищены — ход
# проходит с чистого листа
d = _mk4()
ab6 = LLMAbort()
ab6.fire()
d._turn._harness_abort = ab6
d._turn._harness_stop.set()
llm = FakeLLM([text_resp('ок')])
d._core.harness = Harness(llm, run=RunOpts(interrupt_check=d._harness_interrupted))
d._harness_turn('100', {'message_id': 8, 'text': 'свежий', 'admin': True,
                        'author_id': '42'})
check('сброс: протухшее событие очищено — ход прошёл до конца',
      [t for _, t in d.api.sent] == ['ок'])
check('сброс: протухшая ручка очищена', ab6.fired is False)

if FAILED:
    print(f'\nПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
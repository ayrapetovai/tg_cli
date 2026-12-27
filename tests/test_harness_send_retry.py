# -*- coding: utf-8 -*-
"""Юнит-тесты ретрая доставки ответа харнеса в чат (фикс LLM 2026-12-18).

Проверяет _send_answer: повтор при TelegramError (сетевой сбой —
инцидент WinError 10060), backoff-паузы между попытками, фолбэк в
очередь отложенной отправки при исчерпании попыток (tries=2 — очереди
остаётся одна попытка), семантика очереди (при tries=2 и сбое —
метка error; при успехе — запись уходит). 429: серверная пауза
retry_after уважается в ретрае (п73.3, секция E).
Запись очереди получает parse_mode=HTML (markdown-политика по
умолчанию, коммит 2cbf024): текст конвертируется до отправки, в
очередь встаёт уже сконвертированный (для plain «ответ» конвертация
— идентичность).

Запуск: python test_harness_send_retry.py (cwd не важен).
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
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.api import TelegramError
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_send_retry'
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


class ScriptedAPI:
    """send_message: первые self.fails вызовов бросают TelegramError.

    retry_after — серверная пауза 429 (п73.3): приставляется к ошибке.
    """

    def __init__(self, fails, retry_after=None):
        self.fails = fails
        self.retry_after = retry_after
        self.calls = 0
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.calls += 1
        if self.calls <= self.fails:
            err = TelegramError(f'сетевой сбой {self.calls}')
            err.retry_after = self.retry_after
            raise err
        self.sent.append((chat, text))
        return {'message_id': self.calls, 'text': text}

    def send_chat_action(self, chat):
        return True


_cfg_n = [0]


def make_daemon(api):
    # каждый демон — свой подкаталог: runtime.db (очередь отложенной
    # отправки, п108.2) резолвится от пути конфига — секции не должны
    # видеть очереди/состояние других демонов (прецедент:
    # test_harness_send_approval.py)
    _cfg_n[0] += 1
    d = TMP / f'cfg{_cfg_n[0]}'
    d.mkdir(parents=True, exist_ok=True)
    p = d / 'cfg.json'
    p.write_text(json.dumps(
        {'token': 'x',
         'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}},
        ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    ctx = SimpleNamespace(config=cfg, api=api)
    return agentd.AgentDaemon(ctx, None, 'open')


# time.sleep — в журнал (паузы ретрая не ждём по-настоящему)
_real_sleep = time.sleep
slept = []
time.sleep = lambda s: slept.append(s)
try:
    # A. Успех с первой попытки
    api = ScriptedAPI(fails=0)
    d = make_daemon(api)
    ok = d._send_answer('100', 'ответ')
    check('ретрай: успех с первой попытки',
          ok is True and api.sent == [('100', 'ответ')])
    check('ретрай: без пауз', slept == [])
    check('ретрай: очередь пуста', d._run.queue == [])

    # B. Сбой, затем успех
    slept.clear()
    api = ScriptedAPI(fails=1)
    d = make_daemon(api)
    ok = d._send_answer('100', 'ответ')
    check('ретрай: сбой затем успех — доставлено',
          ok is True and api.sent == [('100', 'ответ')])
    check('ретрай: пауза после первого сбоя',
          slept == [agentd.HARNESS_SEND_RETRY_DELAY])
    check('ретрай: очередь пуста после успеха', d._run.queue == [])

    # C. Все попытки исчерпаны — фолбэк в очередь
    slept.clear()
    api = ScriptedAPI(fails=10 ** 9)
    d = make_daemon(api)
    ok = d._send_answer('100', 'ответ')
    check('ретрай: все попытки исчерпаны — False', ok is False)
    check('ретрай: число попыток = HARNESS_SEND_RETRIES',
          api.calls == agentd.HARNESS_SEND_RETRIES)
    check('ретрай: backoff-паузы (5, 10)',
          slept == [agentd.HARNESS_SEND_RETRY_DELAY,
                    agentd.HARNESS_SEND_RETRY_DELAY * 2])
    check('ретрай: фолбэк — одна запись в очереди', len(d._run.queue) == 1)
    rec = d._run.queue[0]
    check('ретрай: запись очереди — поля',
          rec['chat'] == '100' and rec['text'] == 'ответ'
          and rec['kwargs'] == {'parse_mode': 'HTML'} and rec['tries'] == 2)
    check('ретрай: запись очереди — send_at в будущем',
          rec['send_at'] > time.time())

    # D1. Очередь: tries=2 + сбой — последняя попытка, метка error
    api = ScriptedAPI(fails=10 ** 9)
    d = make_daemon(api)
    d._run.queue.append({'send_at': time.time() - 1, 'chat': '100',
                    'text': 'ответ', 'kwargs': {}, 'tries': 2})
    d._queue_tick()
    rec = d._run.queue[0]
    check('очередь: последняя попытка сделана', api.calls == 1)
    check('очередь: после сбоя — метка error (tries=3)',
          rec.get('tries') == 3 and 'error' in rec)

    # D2. Очередь: успех — запись уходит
    api = ScriptedAPI(fails=0)
    d = make_daemon(api)
    d._run.queue.append({'send_at': time.time() - 1, 'chat': '100',
                    'text': 'ответ', 'kwargs': {}, 'tries': 2})
    d._queue_tick()
    check('очередь: успех — запись удалена',
          d._run.queue == [] and api.sent == [('100', 'ответ')])

    # E. 429: серверная пауза (п73.3) — ретрай уважает retry_after
    slept.clear()
    api = ScriptedAPI(fails=1, retry_after=7.0)
    d = make_daemon(api)
    ok = d._send_answer('100', 'ответ')
    check('retry_after: доставлено после паузы', ok is True)
    check('retry_after: пауза = retry_after (7 > дефолтных 5)',
          slept == [7.0])

    # E2. retry_after меньше backoff — остаётся backoff
    slept.clear()
    api = ScriptedAPI(fails=1, retry_after=2.0)
    d = make_daemon(api)
    ok = d._send_answer('100', 'ответ')
    check('retry_after: меньше backoff — сохраняется backoff',
          ok is True and slept == [agentd.HARNESS_SEND_RETRY_DELAY])
finally:
    time.sleep = _real_sleep

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
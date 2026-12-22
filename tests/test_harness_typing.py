# -*- coding: utf-8 -*-
"""Юнит-тесты harness-типинга: жизнь индикатора = жизнь хода
(решение владельца 2026-12-18).

Проверяет: индикатор поднимается при старте хода; продления идут всё
время жизни хода (без wall-clock потолка); событие done останавливает
поток; страховочный потолок останавливает аномальное зависание; сбой
send_chat_action не убивает поток.

Запуск: python tests/test_harness_typing.py (cwd не важен).
"""
import os
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tg_cli import agentd, agentd_harness
from tg_cli.api import TelegramError

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


class FakeApi:
    """Считает вызовы send_chat_action; первые fail_first — сбой."""

    def __init__(self, fail_first=0):
        self.calls = 0
        self.fail_first = fail_first

    def send_chat_action(self, chat_id, action='typing'):
        self.calls += 1
        if self.calls <= self.fail_first:
            raise TelegramError('boom')


def start(api, cap, done=None):
    """Поток _harness_typing на заглушке демона (только .api нужен)."""
    stub = SimpleNamespace(api=api)
    done = done if done is not None else threading.Event()
    t = threading.Thread(target=agentd.AgentDaemon._harness_typing,
                         args=(stub, 42, done, cap), daemon=True)
    t.start()
    return done, t


# быстрый refresh для теста (возврат в finally; константа читается в
# agentd_harness — мишень патча переехала туда при разгрузке 2026-12-22)
_old_refresh = agentd_harness.AGENT_TYPING_REFRESH
agentd_harness.AGENT_TYPING_REFRESH = 0.05
try:
    # 1. Подъём при старте хода + продления на всё время жизни хода
    api = FakeApi()
    done, t = start(api, cap=10.0)
    t0 = time.time()
    while time.time() - t0 < 1 and api.calls < 1:
        time.sleep(0.01)
    check('индикатор поднят при старте хода', api.calls >= 1)
    time.sleep(0.35)
    check('продления идут, пока ход жив (без wall-clock потолка)',
          api.calls >= 4 and t.is_alive())
    done.set()
    t.join(1)
    frozen = api.calls
    time.sleep(0.2)
    check('done останавливает поток', not t.is_alive()
          and api.calls == frozen)

    # 2. Страховочный потолок останавливает аномальное зависание
    api = FakeApi()
    done, t = start(api, cap=0.15)
    t.join(1)
    check('страховочный потолок: поток сам остановился', not t.is_alive())
    check('страховочный потолок: продления до потолка были',
          api.calls >= 2)

    # 3. Сбой send_chat_action не убивает поток
    api = FakeApi(fail_first=2)
    done, t = start(api, cap=10.0)
    time.sleep(0.35)
    check('сбой: поток жив, продления продолжаются',
          t.is_alive() and api.calls >= 4)
    done.set()
    t.join(1)

    # 4. Константы: страховка — час; окно inbox сохраняет 120 с
    check('константы: страховка 3600 с, inbox 120 с',
          agentd.HARNESS_TYPING_SAFETY_CAP == 3600.0
          and agentd.AGENT_TYPING_CAP == 120.0)
finally:
    agentd_harness.AGENT_TYPING_REFRESH = _old_refresh

print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

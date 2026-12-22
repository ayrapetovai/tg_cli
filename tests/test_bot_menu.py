# -*- coding: utf-8 -*-
"""Юнит-тесты меню команд бота (п88): пуш на старте демона.

Проверяет: список BOT_ADMIN_COMMANDS — требования Telegram к именам
(строчная латиница/цифры/_/-, 1-32) и описанию (1-256);
TelegramApi.set_my_commands — проброс scope/language_code
(None — не отправляются); agentd._push_bot_menu — демон пушит меню
на старте (решение владельца 2026-12-22: ручной setcommands удалён):
фикс-список + scope=all_private_chats + language_code=ru; сбой
вызова демона не роняет (best-effort).

Запуск: python test_bot_menu.py (cwd не важен).
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.api import TelegramApi, TelegramError
from tg_cli.commands import BOT_ADMIN_COMMANDS

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# 1. Список: требования Telegram к именам и описаниям
NAME_RE = re.compile(r'^[a-z0-9_-]{1,32}$')
for c in BOT_ADMIN_COMMANDS:
    check(f'п88: имя «{c["command"]}» — латиница, 1-32 символа',
          bool(NAME_RE.match(c['command'])))
    check(f'п88: описание «{c["command"]}» — 1-256 символов',
          1 <= len(c['description']) <= 256)
check('список — start, status, stop, wipe (/status возвращён в меню: '
      'багрепорт владельца 2026-12-22, отмена утреннего решения)',
      [c['command'] for c in BOT_ADMIN_COMMANDS]
      == ['start', 'status', 'stop', 'wipe'])

# 2. TelegramApi.set_my_commands: проброс параметров
api = TelegramApi('123:fake-token')
seen = []
api.call = lambda method, **params: seen.append((method, params)) or True

api.set_my_commands([{'command': 'stop', 'description': 'd'}],
                    scope='all_private_chats', language_code='ru')
method, params = seen[-1]
check('api: метод setMyCommands', method == 'setMyCommands')
check('api: commands — JSON-строка',
      params['commands'] == '[{"command": "stop", "description": "d"}]')
check('api: scope — JSON-объект BotCommandScope (фикс 2026-12-22)',
      params.get('scope') == '{"type": "all_private_chats"}'
      and params.get('language_code') == 'ru')
api.set_my_commands([{'command': 'stop', 'description': 'd'}])
check('api: scope/lang не заданы — в параметрах нет',
      'scope' not in seen[-1][1] and 'language_code' not in seen[-1][1])


# 3. agentd._push_bot_menu: демон пушит меню на старте (решение
# владельца 2026-12-22: ручной setcommands удалён)
class FakeAPI3:
    def __init__(self, exc=None):
        self.calls = []
        self.exc = exc

    def set_my_commands(self, commands, scope=None, language_code=None):
        if self.exc is not None:
            raise self.exc
        self.calls.append((commands, scope, language_code))


# Голый демон (__new__ — паттерн test_agentd): нужны лишь api и log
d3 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
d3.api = FakeAPI3()
d3.log = agentd._get_log()
# а. успех: фикс-список + scope + язык проброшены как есть
d3._push_bot_menu()
cmds, scope, lang = d3.api.calls[-1]
check('демон-пуш: список — BOT_ADMIN_COMMANDS',
      [c['command'] for c in cmds]
      == ['start', 'status', 'stop', 'wipe'])
check('демон-пуш: scope — all_private_chats', scope == 'all_private_chats')
check('демон-пуш: язык — ru', lang == 'ru')
# б. сбой вызова — демон не падает (best-effort)
d3.api = FakeAPI3(exc=TelegramError('сеть мертва'))
d3._push_bot_menu()   # не должен бросить
check('демон-пуш: сбой — не падает (best-effort)', True)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

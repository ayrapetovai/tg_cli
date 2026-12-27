# -*- coding: utf-8 -*-
"""Юнит-тесты меню команд бота (п88): пуш на старте демона.

Проверяет: списки BOT_ADMIN_COMMANDS (базовый) и
BOT_ADMIN_CHAT_COMMANDS (личный чат админа) — требования Telegram к
именам (строчная латиница/цифры/_/-, 1-32) и описанию (1-256);
TelegramApi.set_my_commands — проброс scope/language_code
(строковый scope оборачивается в {'type': ...}, готовый dict —
BotCommandScopeChat — пробрасывается как есть, v1.48.193;
None — не отправляются); agentd._push_bot_menu — демон пушит меню
на старте (решение владельца 2026-12-22: ручной setcommands
удалён): базовое меню (stop/wipe, scope=all_private_chats) +
личный чат каждого админа (BotCommandScopeChat, + /status —
уточнение владельца 2026-12-22, v1.48.193); /start в меню не
светится ни у кого (решение владельца 2026-12-22, п99,
v1.48.196); сбой каждого вызова демона не роняет (best-effort).

Запуск: python test_bot_menu.py (cwd не важен).
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.api import TelegramApi, TelegramError
from tg_cli.commands import BOT_ADMIN_CHAT_COMMANDS, BOT_ADMIN_COMMANDS

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# 1. Списки: требования Telegram к именам и описаниям
NAME_RE = re.compile(r'^[a-z0-9_-]{1,32}$')
for c in BOT_ADMIN_COMMANDS + BOT_ADMIN_CHAT_COMMANDS:
    check(f'п88: имя «{c["command"]}» — латиница, 1-32 символа',
          bool(NAME_RE.match(c['command'])))
    check(f'п88: описание «{c["command"]}» — 1-256 символов',
          1 <= len(c['description']) <= 256)
check('базовый список — stop, wipe (/status у обычных '
      'пользователей убран: уточнение владельца 2026-12-22, '
      'v1.48.193; /start не светится ни у кого: решение '
      'владельца 2026-12-22, п99)',
      [c['command'] for c in BOT_ADMIN_COMMANDS]
      == ['stop', 'wipe'])
check('список чата админа — status, stop, wipe (/status — '
      'только в меню админа; /start не светится ни у кого: '
      'решение владельца 2026-12-22, п99)',
      [c['command'] for c in BOT_ADMIN_CHAT_COMMANDS]
      == ['status', 'stop', 'wipe'])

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
api.set_my_commands([{'command': 'status', 'description': 'd'}],
                    scope={'type': 'chat', 'chat_id': 473734258},
                    language_code='ru')
check('api: scope dict (BotCommandScopeChat) — проброс с chat_id '
      '(v1.48.193)',
      json.loads(seen[-1][1].get('scope') or '{}')
      == {'type': 'chat', 'chat_id': 473734258})


# 3. agentd._push_bot_menu: демон пушит меню на старте (решение
# владельца 2026-12-22: ручной setcommands удалён)
class FakeAPI3:
    def __init__(self, exc=None, exc_dict=None):
        self.calls = []
        self.exc = exc        # сбой любых вызовов
        self.exc_dict = exc_dict  # сбой вызовов с dict-scope

    def set_my_commands(self, commands, scope=None, language_code=None):
        exc = (self.exc_dict
               if (self.exc_dict is not None and isinstance(scope, dict))
               else self.exc)
        if exc is not None:
            raise exc
        self.calls.append((commands, scope, language_code))


# Голый демон (__new__ — паттерн test_agentd): нужны лишь api, log,
# owner_id
d3 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d3)
d3.api = FakeAPI3()
d3.log = agentd._get_log()
d3._run.owner_id = '473734258'
# а. успех: базовое меню + меню чата каждого админа
d3._push_bot_menu()
check('демон-пуш: два вызова — базовое меню + чат админа',
      len(d3.api.calls) == 2)
cmds, scope, lang = d3.api.calls[0]
check('демон-пуш база: список — BOT_ADMIN_COMMANDS',
      [c['command'] for c in cmds] == ['stop', 'wipe'])
check('демон-пуш база: scope — all_private_chats',
      scope == 'all_private_chats')
check('демон-пуш база: язык — ru', lang == 'ru')
cmds, scope, lang = d3.api.calls[1]
check('демон-пуш админ: список — BOT_ADMIN_CHAT_COMMANDS',
      [c['command'] for c in cmds] == ['status', 'stop', 'wipe'])
check('демон-пуш админ: scope — BotCommandScopeChat с chat_id',
      scope == {'type': 'chat', 'chat_id': 473734258})
# б. сбой вызовов — демон не падает (best-effort)
d3.api = FakeAPI3(exc=TelegramError('сеть мертва'))
d3._push_bot_menu()   # не должен бросить
check('демон-пуш: сбой — не падает, вызовов не засчитано (best-effort)',
      len(d3.api.calls) == 0)
# в. сбой только dict-вызова (меню админа) — базовое пушится, не падает
d3.api = FakeAPI3(exc_dict=TelegramError('плохой чат'))
d3._push_bot_menu()
check('демон-пуш: сбой меню админа — не падает, базовое запушено',
      len(d3.api.calls) == 1
      and d3.api.calls[0][1] == 'all_private_chats')

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

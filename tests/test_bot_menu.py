# -*- coding: utf-8 -*-
"""Юнит-тесты меню команд бота (п88): setcommands [bot].

Проверяет: список админ-команд (BOT_ADMIN_COMMANDS) — требования
Telegram к именам (строчная латиница/цифры/_/-, 1-32) и описанию
(1-256); TelegramApi.set_my_commands — проброс scope/language_code
(None — не отправляются); cmd_setcommands — цель 'bot' (фикс-список +
scope=all_private_chats + language_code=ru), цель без аргумента (CLI-
реестр, без scope), неизвестная цель — ошибка.

Запуск: python test_bot_menu.py (cwd не важен).
"""
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.api import TelegramApi
from tg_cli.commands import (BOT_ADMIN_COMMANDS, CommandError,
                             cmd_setcommands)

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
check('п91: список — start, status, stop и wipe',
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


# 3. cmd_setcommands: цели
class FakeAPI:
    def __init__(self):
        self.calls = []

    def set_my_commands(self, commands, scope=None, language_code=None):
        self.calls.append((commands, scope, language_code))


class FakeUI:
    def __init__(self):
        self.messages = []

    def success(self, text):
        self.messages.append(text)


def run_cmd(args):
    api = FakeAPI()
    ui = FakeUI()
    cmd_setcommands(SimpleNamespace(api=api), args, ui)
    return api, ui


api, ui = run_cmd(['bot'])
cmds, scope, lang = api.calls[-1]
check('setcommands bot: список — BOT_ADMIN_COMMANDS',
      [c['command'] for c in cmds]
      == ['start', 'status', 'stop', 'wipe'])
check('setcommands bot: scope — all_private_chats',
      scope == 'all_private_chats')
check('setcommands bot: язык — ru', lang == 'ru')

api, ui = run_cmd([])
cmds, scope, lang = api.calls[-1]
check('setcommands (без аргумента): CLI-реестр, без scope',
      len(cmds) > 2 and scope is None and lang is None)

try:
    run_cmd(['мусор'])
    check('setcommands: неизвестная цель — ошибка', False)
except CommandError as e:
    check('setcommands: неизвестная цель — ошибка', 'bot' in str(e))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

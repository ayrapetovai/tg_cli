# -*- coding: utf-8 -*-
"""Юнит-тесты логирования сбоев тулов (п159).

Матрица:
  * ошибка исполнителя — WARNING-журнал (чат, имя тула, текст ошибки)
    и строка «Ошибка инструмента: ...» модели, ход не роняется;
  * успех — сбой-логов нет;
  * усечение: текст ошибки длиннее 300 символов — журнал усечён,
    модели уходит полный текст;
  * исполнитель отсутствует — «Инструмент недоступен» + WARNING;
  * chat_key — ключ сессии группы («chat_id:author_id») в журнале;
  * юнит _tool_execute: dict-результат проходит как есть (п62).

Запуск: python test_tool_error_log.py (cwd не важен).
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tg_cli import harness as harness_mod
from tg_cli.harness import (HandleOpts, Harness, InstrOpts, RunOpts)
from tg_cli.harness_logic import _tool_execute

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


class _LogCap(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def warns_of(cap):
    return [r.getMessage() for r in cap.records
            if r.levelno >= logging.WARNING]


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)

    def complete(self, messages, tools=None):
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def txt(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def call_resp(name, arguments):
    return {'text': None,
            'tool_calls': [{'id': 'c1', 'name': name,
                            'arguments': arguments}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


SCHEMAS = [{'type': 'function',
            'function': {'name': 'websearch', 'description': 'поиск',
                         'parameters': {'type': 'object',
                                        'properties': {}}}}]


def boom(name, arguments):
    raise RuntimeError('HTTP 429 ip_rate_limit_exceeded')


def boom_long(name, arguments):
    raise RuntimeError('x' * 500)


def make_harness(executor, script):
    return Harness(FakeLLM(script),
                   run=RunOpts(executor=executor, tool_schemas=SCHEMAS),
                   instr=InstrOpts(agents_md=False))


def tool_records(h, skey):
    session = h.sessions.get(skey)
    return [m for m in session.history if m.get('role') == 'tool']


# 1. Ошибка исполнителя: WARNING-журнал + строка модели, ход жив
cap = _LogCap()
_old_level = harness_mod._log.level
harness_mod._log.setLevel(logging.WARNING)
harness_mod._log.addHandler(cap)
try:
    h = make_harness(boom, [call_resp('websearch', {'query': 'тест'}),
                            txt('готово')])
    res = h.handle(473734258, 'найди', opts=HandleOpts(is_admin=True))
finally:
    harness_mod._log.removeHandler(cap)
    harness_mod._log.setLevel(_old_level)
check('ошибка: ход не роняет — ответ модели дошёл',
      res.get('text') == 'готово' and res.get('iterations') == 1)
ws = warns_of(cap)
check('ошибка: ровно один WARNING — «ошибка инструмента»',
      len(ws) == 1 and 'ошибка инструмента' in ws[0])
check('ошибка: в журнале чат, имя тула и текст ошибки',
      ws and all(s in ws[0] for s in ('чат=473734258', 'тул=websearch',
                                      'HTTP 429 ip_rate_limit_exceeded')))
tr = tool_records(h, 473734258)
check('ошибка: модели уходит строка «Ошибка инструмента: ...»',
      len(tr) == 1
      and tr[0].get('content') == 'Ошибка инструмента: HTTP 429 '
                                  'ip_rate_limit_exceeded')

# 2. Успех: сбой-логов нет
cap = _LogCap()
harness_mod._log.addHandler(cap)
try:
    h = make_harness(lambda n, a: 'нашёл: результат',
                     [call_resp('websearch', {'query': 'тест'}),
                      txt('готово')])
    h.handle(473734258, 'найди', opts=HandleOpts(is_admin=True))
finally:
    harness_mod._log.removeHandler(cap)
check('успех: сбой-логов нет', not warns_of(cap))
check('успех: результат тула — в истории как есть',
      tool_records(h, 473734258)[0].get('content') == 'нашёл: результат')

# 3. Усечение: журнал — первые 300 символов, модели — полный текст
cap = _LogCap()
harness_mod._log.addHandler(cap)
try:
    h = make_harness(boom_long, [call_resp('websearch', {'query': 'тест'}),
                                 txt('готово')])
    h.handle(473734258, 'найди', opts=HandleOpts(is_admin=True))
finally:
    harness_mod._log.removeHandler(cap)
ws = warns_of(cap)
check('усечение: журнал — текст ошибки не длиннее 300 символов',
      len(ws) == 1 and ('x' * 300 in ws[0]) and ('x' * 301 not in ws[0])
      and len(ws[0]) < 450)
check('усечение: модели уходит полный текст ошибки',
      'x' * 500 in tool_records(h, 473734258)[0].get('content'))

# 4. Исполнитель отсутствует: маркер + WARNING
cap = _LogCap()
harness_mod._log.addHandler(cap)
try:
    h = Harness(FakeLLM([call_resp('read', {'path': 'x'}), txt('ок')]),
                run=RunOpts(executor=None, tool_schemas=SCHEMAS),
                instr=InstrOpts(agents_md=False))
    h.handle(11, 'прочитай', opts=HandleOpts(is_admin=True))
finally:
    harness_mod._log.removeHandler(cap)
ws = warns_of(cap)
check('нет исполнителя: «инструмент недоступен» + чат/тул в журнале',
      len(ws) == 1 and 'инструмент недоступен' in ws[0]
      and 'чат=11' in ws[0] and 'тул=read' in ws[0])
check('нет исполнителя: маркер «Инструмент недоступен» — в истории',
      tool_records(h, 11)[0].get('content') == 'Инструмент недоступен')

# 5. Ключ сессии группы (п101) — в журнале
cap = _LogCap()
harness_mod._log.addHandler(cap)
try:
    h = make_harness(boom, [call_resp('websearch', {'query': 'тест'}),
                            txt('готово')])
    h.handle(-1002408886150, 'найди',
             opts=HandleOpts(is_admin=True,
                             session_key='-1002408886150:767821659'))
finally:
    harness_mod._log.removeHandler(cap)
ws = warns_of(cap)
check('группа: в журнале ключ сессии «chat_id:author_id»',
      ws and 'чат=-1002408886150:767821659' in ws[0])

# 6. Юнит _tool_execute: dict-результат проходит как есть (п62)
class _Tools:
    @staticmethod
    def executor(name, arguments):
        return {'image': 'base64...', 'text': 'описание'}


out = _tool_execute(_Tools(), {'name': 'view_image', 'arguments': {}}, 'k')
check('юнит: dict-результат — как есть (картинку вытаскивает цикл)',
      out == {'image': 'base64...', 'text': 'описание'})

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

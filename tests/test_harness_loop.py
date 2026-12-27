# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 4 харнеса: сессии и ядро цикла (FakeLLM).

Проверяет: простой диалог (текст завершает цикл), сессии на чат
(раздельные истории, контекст только своего чата), tool-call -> op ->
продолжение (executor вызван, результат в истории и в контексте),
лимит итераций (честный ответ, не тишина; executor не дёргается
после исчерпания), доводка около лимита (видна за 3 итерации, один
раз, из истории удаляется), ошибка инструмента не роняет цикл, откат сессии
при LLMError, накопление usage, админ с инструментами / не-админ без,
системный промпт по роли.

Запуск: python test_harness_loop.py (cwd не важен).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tg_cli.harness import (Harness, LLMError, SessionStore, SYSTEM_PROMPT_ADMIN,
                            SYSTEM_PROMPT_USER, HandleHooks, HandleOpts, RunOpts)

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
    Элемент-исключение бросается при вызове. effort (п111) пишется в
    вызов: production передаёт kw только когда задан — старые сценарии
    его не видят."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, messages, tools=None, effort=None):
        self.calls.append({'messages': [dict(m) for m in messages],
                           'tools': tools, 'effort': effort})
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


# 1. Простой диалог: текст завершает цикл
llm = FakeLLM([text_resp('привет-привет')])
h = Harness(llm)
r = h.handle(111, 'залп')
check('диалог: ответ модели', r['text'] == 'привет-привет')
check('диалог: ноль итераций инструментов', r['iterations'] == 0)
sess = h.sessions.get(111)
check('диалог: история user+assistant',
      [m['role'] for m in sess.history] == ['user', 'assistant']
      and sess.history[0]['content'] == 'залп'
      and sess.history[1]['content'] == 'привет-привет')
check('диалог: системный промпт в контексте первым (не-админ)',
      llm.calls[0]['messages'][0] == {'role': 'system',
                                      'content': SYSTEM_PROMPT_USER})
check('диалог: инструменты не-админу не положены',
      llm.calls[0]['tools'] is None)

# 2. Сессии на чат: раздельные истории
llm = FakeLLM([text_resp('а'), text_resp('б')])
h = Harness(llm)
h.handle(1, 'чат-один')
h.handle(2, 'чат-два')
check('сессии: истории раздельные',
      h.sessions.get(1).history[0]['content'] == 'чат-один'
      and h.sessions.get(2).history[0]['content'] == 'чат-два')
check('сессии: контекст второго чата без истории первого',
      'чат-один' not in str(llm.calls[1]['messages']))
check('сессии: список чатов', sorted(h.sessions.chats()) == [1, 2])

# 3. tool-call -> op -> продолжение
calls = [{'id': 'c1', 'name': 'echo', 'arguments': {'text': 'раз'}}]
executed = []


def executor(name, arguments):
    executed.append((name, arguments))
    return f'эхо: {arguments.get("text")}'


llm = FakeLLM([tool_resp(calls),
               text_resp('готово', {'prompt_tokens': 5,
                                    'completion_tokens': 2,
                                    'total_tokens': 7})])
schemas = [{'type': 'function', 'function': {'name': 'echo'}}]
h = Harness(llm, run=RunOpts(executor=executor, max_iters=5, tool_schemas=schemas))
r = h.handle(7, 'сделай', opts=HandleOpts(is_admin=True))
check('цикл с инструментом: итоговый текст', r['text'] == 'готово')
check('цикл с инструментом: executor вызван один раз',
      executed == [('echo', {'text': 'раз'})])
check('цикл с инструментом: итераций одна', r['iterations'] == 1)
hist = h.sessions.get(7).history
check('цикл с инструментом: роли истории верные',
      [m['role'] for m in hist]
      == ['user', 'assistant', 'tool', 'assistant'])
check('цикл с инструментом: результат инструмента в истории',
      hist[2]['content'] == 'эхо: раз' and hist[2]['tool_call_id'] == 'c1')
second_ctx = str(llm.calls[1]['messages'])
check('цикл с инструментом: второй вызов видит результат',
      'эхо: раз' in second_ctx)
check('цикл с инструментом: админу схемы инструментов переданы',
      llm.calls[0]['tools'] == schemas)
check('цикл с инструментом: usage накоплен',
      r['usage'] == {'prompt_tokens': 5, 'completion_tokens': 2,
                     'total_tokens': 7, 'cached_tokens': 0})

# 4. Лимит итераций: честный ответ, не тишина
llm = FakeLLM([tool_resp([{'id': 'x', 'name': 'loop', 'arguments': {}}])])
h = Harness(llm, run=RunOpts(executor=executor, max_iters=3))
r = h.handle(9, 'зациклись', opts=HandleOpts(is_admin=True))
check('лимит: честный ответ в чат', 'Лимит итераций' in r['text'])
check('лимит: ровно 3 раунда', r['iterations'] == 3)
check('лимит: executor дёргался 3 раза',
      sum(1 for n, a in executed if n == 'loop') == 3)
check('лимит: вызов без результата в историю не лёг',
      all(not (m['role'] == 'assistant' and m.get('tool_calls') is not None
               and m.get('content') is None)
          for m in h.sessions.get(9).history[-1:])
      or h.sessions.get(9).history[-1]['role'] == 'tool')

# 4b. Доводка около лимита (решение владельца 2026-12-18): появляется
# за 3 итерации до лимита, модель видит её ровно один раз, из истории
# удаляется до возврата (живёт только внутри хода)
llm = FakeLLM([tool_resp([{'id': 'w', 'name': 'wraptool', 'arguments': {}}])])
h = Harness(llm, run=RunOpts(executor=executor, max_iters=5))
r = h.handle(91, 'почти лимит', opts=HandleOpts(is_admin=True))
check('доводка: сообщение лимита как обычно', 'Лимит итераций' in r['text'])
check('доводка: видна в контексте третьего вызова (wrap_at = 5-3 = 2)',
      any((m.get('content') or '').startswith('[harness]')
          for m in llm.calls[2]['messages']))
check('доводка: во втором вызове её ещё нет',
      not any((m.get('content') or '').startswith('[harness]')
              for m in llm.calls[1]['messages']))
check('доводка: текст — остаток 3 раунда',
      any('[harness] 3 tool rounds left' in (m.get('content') or '')
          for m in llm.calls[2]['messages']))
check('доводка: ровно одна на каждый контекст',
      all(sum(1 for m in c['messages']
              if (m.get('content') or '').startswith('[harness]')) <= 1
          for c in llm.calls))
check('доводка: из истории сессии удалена',
      not any((m.get('content') or '').startswith('[harness]')
              for m in h.sessions.get(91).history))

# 4c. Доводка при обычном завершении (успели до лимита) — историю чистит
llm = FakeLLM([tool_resp([{'id': 'w', 'name': 'wraptool', 'arguments': {}}]),
               text_resp('готово')])
h = Harness(llm, run=RunOpts(executor=executor, max_iters=5))
r = h.handle(92, 'успел вовремя', opts=HandleOpts(is_admin=True))
check('доводка: обычное завершение — ответ цел', r['text'] == 'готово')
check('доводка: после обычного завершения история чистая',
      not any((m.get('content') or '').startswith('[harness]')
              for m in h.sessions.get(92).history))

# 4d. Малый лимит: guard wrap_at=1, остаток 1
llm = FakeLLM([tool_resp([{'id': 'w', 'name': 'wraptool', 'arguments': {}}])])
h = Harness(llm, run=RunOpts(executor=executor, max_iters=2))
r = h.handle(93, 'малый лимит', opts=HandleOpts(is_admin=True))
check('доводка: max_iters=2 — остаток 1 во втором вызове',
      any('[harness] 1 tool rounds left' in (m.get('content') or '')
          for m in llm.calls[1]['messages']))
check('доводка: max_iters=2 — сообщение лимита',
      'Лимит итераций' in r['text'])

# 5. Ошибка инструмента не роняет цикл
def bad_executor(name, arguments):
    raise ValueError('взрыв')


llm = FakeLLM([tool_resp([{'id': 'b', 'name': 'f', 'arguments': {}}]),
               text_resp('спасибо, всё')])
h = Harness(llm, run=RunOpts(executor=bad_executor, max_iters=5))
r = h.handle(3, 'тест', opts=HandleOpts(is_admin=True))
check('ошибка инструмента: цикл жив, ответ дошёл', r['text'] == 'спасибо, всё')
check('ошибка инструмента: модель видела текст ошибки',
      'Ошибка инструмента' in str(h.sessions.get(3).history))

# 6. LLMError: проброс + откат сессии
llm = FakeLLM([tool_resp([{'id': 'c', 'name': 'f', 'arguments': {}}]),
               LLMError('провайдер лёг')])
h = Harness(llm, run=RunOpts(executor=executor, max_iters=5))
try:
    h.handle(5, 'падение', opts=HandleOpts(is_admin=True))
    check('LLMError: проброшен наверх', False)
except LLMError:
    check('LLMError: проброшен наверх', True)
check('LLMError: сессия откатана к состоянию до вызова',
      h.sessions.get(5).history == [])

# 7. Накопление usage по раундам (п71: кэш-чтения копятся тоже)
llm = FakeLLM([tool_resp([{'id': 'c', 'name': 'f', 'arguments': {}}],
                         {'prompt_tokens': 10, 'completion_tokens': 5,
                          'total_tokens': 15, 'cached_tokens': 8}),
               text_resp('fin', {'prompt_tokens': 3, 'completion_tokens': 2,
                                 'total_tokens': 5, 'cached_tokens': 2})])
h = Harness(llm, run=RunOpts(executor=executor, max_iters=5))
r = h.handle(6, 'sum', opts=HandleOpts(is_admin=True))
check('usage: сумма по раундам',
      r['usage'] == {'prompt_tokens': 13, 'completion_tokens': 7,
                     'total_tokens': 20, 'cached_tokens': 10})

# 8. Системный промпт по роли: админ — своя версия
# п68: к промпту добавляется блок текущего чата — проверка startswith
llm = FakeLLM([text_resp('да')])
h = Harness(llm)
h.handle(8, 'привет', opts=HandleOpts(is_admin=True))
check('роль админа: системный промпт админской версии',
      llm.calls[0]['messages'][0]['content'].startswith(SYSTEM_PROMPT_ADMIN))

# 9. Пустой SessionStore и переиспользование сессии между сообщениями
store = SessionStore()
llm = FakeLLM([text_resp('один'), text_resp('два')])
h = Harness(llm, sessions=store)
h.handle(42, 'первое')
h.handle(42, 'второе')
check('сессия переиспользуется: история растёт',
      len(store.get(42).history) == 4)
check('второй вызов видит историю чата',
      'первое' in str(llm.calls[1]['messages']))

# 10. Steering (HARNESS.md «Steering: сообщения во время хода — в
#      LLM», opencode): сообщения, пришедшие во время хода,
#      внедряются на границе итераций; при LLMError steer_restore
#      возвращает их в inbox
# Сообщение пришло «во время первого вызова LLM» (drain на границе
# первой итерации пуст), модель позвала тул; на границе второй
# итерации steer-сообщения внедрены — второй вызов их видит
steer_script10 = [[], ['сообщение во время хода — одно',
                       'сообщение во время хода — два']]
llm = FakeLLM([tool_resp([{'id': 'c', 'name': 'f', 'arguments': {}}]),
               text_resp('готово')])
h = Harness(llm, run=RunOpts(executor=executor, max_iters=5))
restored10 = []
r = h.handle(77,
             'старт',
             opts=HandleOpts(is_admin=True),
             hooks=HandleHooks(steer_drain=lambda: (steer_script10.pop(0) if steer_script10 else []), steer_restore=lambda: restored10.append(1)))
check('steering: ответ дошёл', r['text'] == 'готово')
check('steering: второй вызов LLM видит steer-сообщения',
      'сообщение во время хода — одно' in str(llm.calls[1]['messages'])
      and 'сообщение во время хода — два' in str(llm.calls[1]['messages']))
check('steering: первый вызов их не видел (пришли позже)',
      'во время хода' not in str(llm.calls[0]['messages']))
check('steering: steer-сообщения в истории (user)',
      any(m['role'] == 'user'
          and m['content'] == 'сообщение во время хода — два'
          for m in h.sessions.get(77).history))
check('steering: при успехе восстановления нет', restored10 == [])
check('steering: лишних вызовов нет (inbox потреблён)', len(llm.calls) == 2)

# LLMError: внедрённое сообщение откачено вместе с историей —
# steer_restore вернул его в inbox (следующий ход повторит; иначе
# потерялось бы для модели: из очереди оно уже извлечено)
llm = FakeLLM([LLMError('провайдер лёг')])
h = Harness(llm, run=RunOpts(max_iters=5))
restored10 = []
try:
    h.handle(78,
             'основное',
             hooks=HandleHooks(steer_drain=lambda: ['steer во время хода'], steer_restore=lambda: restored10.append('steer во время хода')))
    check('steering: LLMError — проброшен', False)
except LLMError:
    check('steering: LLMError — проброшен', True)
check('steering: LLMError — steer-сообщение возвращено (restore)',
      restored10 == ['steer во время хода'])
check('steering: LLMError — сессия откатана',
      h.sessions.get(78).history == [])

# 11. Уровень усилия размышлений (п111): шлётся только ходам админа
#     (параметр только для админа — решение владельца 2026-12-24);
#     конфиг не задан — не шлётся никому
llm = FakeLLM([text_resp('а'), text_resp('б')])
h = Harness(llm, run=RunOpts(reasoning_effort='high'))
h.handle(91, 'вопрос админа', opts=HandleOpts(is_admin=True))
h.handle(92, 'вопрос пользователя')
check('п111: ход админа — effort дошёл до вызова',
      llm.calls[0].get('effort') == 'high')
check('п111: не-админ ход — effort не передан',
      llm.calls[1].get('effort') is None)
llm = FakeLLM([text_resp('а')])
h = Harness(llm)
h.handle(93, 'вопрос админа', opts=HandleOpts(is_admin=True))
check('п111: конфиг не задан — effort не передан даже админу',
      llm.calls[0].get('effort') is None)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

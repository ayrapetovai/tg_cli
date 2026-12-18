# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 7 харнеса: компактификация контекста.

Проверяет: триггер по бюджету (оценка по символам), хвост до
compact_keep, чекпоинт первым сообщением (формат + пометка
«исторический контекст»), промпт суммаризации (рамка + шаблон +
правила последним сообщением, весь диалог включая хвост), NUDGE
при непрошедшей валидации, сбой дважды — фолбэк-обрезка (сессия
выживает), режим обновления на второй компактификации, служебные
токены не входят в дневной потолок пользователя.

Запуск: python test_harness_compaction.py (cwd не важен).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tg_cli.harness import (CHECKPOINT_MARK, NUDGE, Harness,
                            SUMMARY_FRAME_PRIMARY, SUMMARY_FRAME_UPDATE,
                            TokenBudget)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


class FakeLLM:
    """Сценарные ответы: по одному на вызов; последний переиспользуется.
    Элемент-исключение бросается при вызове."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({'messages': [dict(m) for m in messages],
                           'tools': tools})
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def txt(text, total=1):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': total, 'completion_tokens': 0,
                      'total_tokens': total}}


def msg(role, text):
    return {'role': role, 'content': text}


GOOD = '## Objective\n- цель теста\n\n## Next Move\n1. (none)'
BAD = 'просто текст без заголовков шаблона'

# Оценка: est('х' * 30) = 10 — считаем в «символах/3».


# 1. Триггер по бюджету: чекпоинт появляется, хвост дословно
llm = FakeLLM([txt('о' * 30), txt('а' * 30), txt(GOOD)])
h = Harness(llm, context_tokens=40, compact_keep=10)
h.handle(1, 'у' * 30)                     # est 10 — мало
check('мало: компактификации нет', len(h.sessions.get(1).history) == 2)
h.handle(1, 'а' * 30)                     # +user(10)+asst(10) = 40 — триггер
sess = h.sessions.get(1)
check('триггер: история стала одним чекпоинтом',
      len(sess.history) == 1
      and sess.history[0]['role'] == 'user')
cp = sess.history[0]['content']
check('чекпоинт: маркер первым', cp.startswith(CHECKPOINT_MARK))
check('чекпоинт: пометка «исторический контекст»',
      'Treat it as historical context' in cp)
check('чекпоинт: резюме в секции summary',
      '<summary>' in cp and GOOD in cp)
check('чекпоинт: хвост дословно в recent-context',
      '<recent-context>' in cp and ('а' * 30) in cp)
# Промпт суммаризации: весь диалог + рамка последним сообщением
sumcall = llm.calls[2]['messages']
check('суммаризация: весь диалог отправлен',
      len(sumcall) == 5)                  # system не тут: 4 сообщения + промпт
last = sumcall[-1]['content']
check('суммаризация: рамка первичного режима',
      SUMMARY_FRAME_PRIMARY in last)
check('суммаризация: шаблон и правила внутри',
      '## Objective' in last and 'Rules:' in last
      and 'Do not continue the task or call tools.' in last)

# 2. Ниже бюджета — история не тронута
llm = FakeLLM([txt('ок')])
h = Harness(llm, context_tokens=100000, compact_keep=10)
h.handle(2, 'у' * 30)
h.handle(2, 'а' * 30)
check('ниже бюджета: история цела', len(h.sessions.get(2).history) == 4)

# 3. NUDGE: нет заголовков — одно напоминание, потом успех
llm = FakeLLM([txt('о' * 30), txt('а' * 30), txt(BAD), txt(GOOD)])
h = Harness(llm, context_tokens=40, compact_keep=10)
h.handle(3, 'у' * 30)
h.handle(3, 'а' * 30)
check('NUDGE: чекпоинт собран после напоминания',
      h.sessions.get(3).history[0]['content'].startswith(CHECKPOINT_MARK))
check('NUDGE: второй вызов содержал напоминание',
      NUDGE in llm.calls[3]['messages'][-1]['content'])

# 4. Валидация провалилась дважды — фолбэк-обрезка, сессия выживает
llm = FakeLLM([txt('о' * 30), txt('а' * 30), txt(BAD)])
h = Harness(llm, context_tokens=40, compact_keep=10)
h.handle(4, 'у' * 30)
h.handle(4, 'а' * 30)
hist = h.sessions.get(4).history
check('фолбэк: чекпоинта нет', not hist[0]['content'].startswith(CHECKPOINT_MARK))
check('фолбэк: старые сообщения опущены, свежее осталось',
      len(hist) < 4 and hist[-1]['content'] == 'а' * 30)
# Сессия жива: следующее сообщение обрабатывается
llm.script = [txt('после фолбэка')]
r = h.handle(4, 'ещё')
check('фолбэк: сессия выживает (следующий вызов работает)',
      r['text'] == 'после фолбэка')

# 5. Режим обновления на второй компактификации
llm = FakeLLM([txt('о' * 30), txt('а' * 30), txt(GOOD),
               txt('в' * 30), txt(GOOD)])
h = Harness(llm, context_tokens=40, compact_keep=10)
h.handle(5, 'у' * 30)
h.handle(5, 'а' * 30)                     # компактификация 1 (первичная)
check('обновление: первая — чекпоинт',
      h.sessions.get(5).history[0]['content'].startswith(CHECKPOINT_MARK))
h.handle(5, 'в' * 30)                     # чекпоинт сам по себе уже
                                          # выше бюджета — компактификация 2
calls = llm.calls
update_prompts = [c['messages'][-1]['content'] for c in calls
                  if 'Update the existing checkpoint' in c['messages'][-1]['content']]
check('обновление: второй промпт — режим обновления',
      len(update_prompts) >= 1)
check('обновление: правила приоритета внутри',
      update_prompts and 'Newer history always takes precedence'
      in update_prompts[0])
primary = [c for c in calls
           if SUMMARY_FRAME_PRIMARY in c['messages'][-1]['content']]
check('обновление: первый промпт — первичная рамка', len(primary) == 1)

# 6. Сбой вызова суммаризации — фолбэк, демон жив
llm = FakeLLM([txt('о' * 30), txt('а' * 30), RuntimeError('сеть отвалилась')])
h = Harness(llm, context_tokens=40, compact_keep=10)
h.handle(6, 'у' * 30)
h.handle(6, 'а' * 30)
check('сбой суммаризации: фолбэк-обрезка без чекпоинта',
      not h.sessions.get(6).history[0]['content'].startswith(CHECKPOINT_MARK))
llm.script = [txt('работает')]
r = h.handle(6, 'работает')
check('сбой суммаризации: цикл продолжает работать', r['text'] == 'работает')

# 7. Служебные токены не входят в дневной потолок пользователя
budget = TokenBudget(1000)
big = {'text': GOOD, 'tool_calls': [],
       'usage': {'prompt_tokens': 500, 'completion_tokens': 100,
                 'total_tokens': 600}}
llm = FakeLLM([txt('о' * 30, 10), txt('а' * 30, 10), big])
h = Harness(llm, context_tokens=40, compact_keep=10, budget=budget)
h.handle(7, 'у' * 30)
h.handle(7, 'а' * 30)
check('служебные токены: потолок пользователя не тронут суммаризацией',
      budget.spent('7') == 20)            # только два основных ответа
check('служебные токены: учтены отдельно',
      h.service_usage['total_tokens'] == 600)

# 8. Оценка по символам
from tg_cli.harness import _est_tokens  # noqa: E402
check('оценка: 30 символов — 10 токенов', _est_tokens('х' * 30) == 10)
check('оценка: пусто — минимум 1', _est_tokens('') == 1
      and _est_tokens(None) == 1)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

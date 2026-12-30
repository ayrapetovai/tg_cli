# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 7 харнеса: компактификация контекста.

Проверяет: триггер по потолку (оценка запроса ЦЕЛИКОМ: системный
промпт + схемы инструментов + история с tool_calls; потолок = окно
минус буфер — opencode), проверка бюджета посреди хода (длинный
tool-ход), хвост до compact_keep, чекпоинт первым сообщением
(формат + пометка «исторический контекст»), промпт суммаризации
(рамка + шаблон + правила последним сообщением, весь диалог
включая хвост), NUDGE при непрошедшей валидации, сбой дважды —
фолбэк-обрезка (сессия выживает), режим обновления на второй
компактификации, ретрай после отказа провайдера «слишком длинно»
(компактификация + повтор запроса один раз), граница хвоста
не внутри группы tool_calls, урезка tool-выводов в хвосте,
служебные токены не входят в дневной потолок пользователя.
Секция 18 — пробелы мутационного ревью: пересборка payload при
ретрае, защита свежего обмена транскрипта, резерв под пометку,
кап лида фонового саммари, дедупликация валидного hold,
фингерпринт старта истории. Секция 19 — п98: окна контекста по
ролям (context_tokens_user/context_tokens_admin), потолок по
роли сессии, отсутствие старого единого ключа context_tokens.
Секция 20 — п120: сверка с opencode (update-рамка с обёртками,
строгая валидация по точному заголовку шаблона, журнал
заполненного шаблона после валидации).

Запуск: python test_harness_compaction.py (cwd не важен).
"""
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tg_cli.harness import (CHECKPOINT_MARK, LLMError, NUDGE, Harness, SUMMARY_FRAME_PRIMARY,
                            SUMMARY_FRAME_UPDATE, TokenBudget, _clip, _est_msgs, _has_heading,
                            _shrink_transcript, CompactOpts, CtxOpts, RunOpts)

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


class SlowSummaryLLM(FakeLLM):
    """FakeLLM с задержкой на вызовах суммаризации (тест ожидания
    фонового потока на потолке)."""

    def __init__(self, script, delay):
        FakeLLM.__init__(self, script)
        self.delay = delay

    def complete(self, messages, tools=None):
        last = str((messages[-1] or {}).get('content') or '')
        if 'You MUST summarize' in last:
            time.sleep(self.delay)
        return FakeLLM.complete(self, messages, tools=tools)


class OverflowBySize(FakeLLM):
    """FakeLLM, моделирующий отказ провайдера ПО РАЗМЕРУ запроса:
    оценка выше `limit` — отказ «prompt is too long» (отказ записан
    в calls — тест сравнивает размеры payload). У секции 11 такой
    модели нет: там отказ задан скриптом, а не размером запроса."""

    def __init__(self, script, limit):
        FakeLLM.__init__(self, script)
        self.limit = limit

    def complete(self, messages, tools=None):
        if _est_msgs(messages) > self.limit:
            self.calls.append({'messages': [dict(m) for m in messages],
                               'tools': tools})
            raise LLMError('HTTP 400: prompt is too long for the model')
        return FakeLLM.complete(self, messages, tools=tools)


def _wait_done(hold, timeout=5.0):
    """Ждать завершения фонового потока (тест фоновой компактификации)."""
    t0 = time.time()
    while (hold is not None and not hold['done'].is_set()
           and time.time() - t0 < timeout):
        time.sleep(0.02)
    return hold


def txt(text, total=1):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': total, 'completion_tokens': 0,
                      'total_tokens': total}}


def tc_resp(cid, total=1):
    """Ответ модели с одним вызовом инструмента (нормализованный вид)."""
    return {'text': None,
            'tool_calls': [{'id': cid, 'name': 't', 'arguments': {}}],
            'usage': {'prompt_tokens': total, 'completion_tokens': 0,
                      'total_tokens': total}}


def msg(role, text):
    return {'role': role, 'content': text}


GOOD = '## Objective\n- цель теста\n\n## Next Move\n1. (none)'
BAD = 'просто текст без заголовков шаблона'

# Override системного промпта 'S': арифметика оценок предсказуема
# (системный промпт — 1 токен). Оценка: символы/3.
PROMPTS = {'admin': 'S', 'user': 'S'}

# Оценка: est('х' * 30) = 10 — считаем в «символах/3».


# 1. Триггер по бюджету: чекпоинт появляется, хвост дословно
#    (context_tokens_user=60: потолок 51; после 2-го хода оценка 57)
llm = FakeLLM([txt('о' * 42), txt('а' * 42), txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
h.handle(1, 'у' * 42)                     # оценка 15 — мало
check('мало: компактификации нет', len(h.sessions.get(1).history) == 2)
h.handle(1, 'а' * 42)                     # +user(14)+asst(14) = 57 — триггер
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
      '<recent-context>' in cp and ('а' * 42) in cp)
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
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000, compact_keep=10))
h.handle(2, 'у' * 42)
h.handle(2, 'а' * 42)
check('ниже бюджета: история цела', len(h.sessions.get(2).history) == 4)

# 3. NUDGE: нет заголовков — одно напоминание, потом успех
llm = FakeLLM([txt('о' * 42), txt('а' * 42), txt(BAD), txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
h.handle(3, 'у' * 42)
h.handle(3, 'а' * 42)
check('NUDGE: чекпоинт собран после напоминания',
      h.sessions.get(3).history[0]['content'].startswith(CHECKPOINT_MARK))
check('NUDGE: второй вызов содержал напоминание',
      NUDGE in llm.calls[3]['messages'][-1]['content'])

# 4. Валидация провалилась дважды — фолбэк-обрезка, сессия выживает
llm = FakeLLM([txt('о' * 42), txt('а' * 42), txt(BAD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
h.handle(4, 'у' * 42)
h.handle(4, 'а' * 42)
hist = h.sessions.get(4).history
check('фолбэк: чекпоинта нет', not hist[0]['content'].startswith(CHECKPOINT_MARK))
check('фолбэк: старые сообщения опущены, свежее осталось',
      len(hist) < 4 and hist[-1]['content'] == 'а' * 42)
# Сессия жива: следующее сообщение обрабатывается
llm.script = [txt('после фолбэка')]
r = h.handle(4, 'ещё')
check('фолбэк: сессия выживает (следующий вызов работает)',
      r['text'] == 'после фолбэка')

# 5. Режим обновления на второй компактификации (принудительная —
#    чекпоинт сам по себе уже велик для маленького окна)
llm = FakeLLM([txt('о' * 42), txt('а' * 42), txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
h.handle(5, 'у' * 42)
h.handle(5, 'а' * 42)                     # компактификация 1 (первичная)
check('обновление: первая — чекпоинт',
      h.sessions.get(5).history[0]['content'].startswith(CHECKPOINT_MARK))
sess = h.sessions.get(5)
sess.history.append(msg('user', 'в' * 42))
h._compaction.context_tokens_user = 10000            # чекпоинт влезает в окно
h._compaction.context_tokens_admin = 10000           # (п98: обе роли)
h.maybe_compact(sess, opts=CompactOpts(force=True))         # компактификация 2 — обязательная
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
llm = FakeLLM([txt('о' * 42), txt('а' * 42), RuntimeError('сеть отвалилась')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
h.handle(6, 'у' * 42)
h.handle(6, 'а' * 42)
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
llm = FakeLLM([txt('о' * 42, 10), txt('а' * 42, 10), big])
h = Harness(llm,
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=60, compact_keep=10, budget=budget))
h.handle(7, 'у' * 42)
h.handle(7, 'а' * 42)
check('служебные токены: потолок пользователя не тронут суммаризацией',
      budget.spent('7') == 20)            # только два основных ответа
check('служебные токены: учтены отдельно',
      h._usage.service_usage['total_tokens'] == 600)

# 8. Оценка по символам: полная сериализация + запрос целиком
#    (инцидент 2026-12-18: tool_calls и служебный контекст были
#    невидимы для триггера)
from tg_cli.harness import (_est_msg_tokens,  # noqa: E402
                            _est_tokens)
check('оценка: 30 символов — 10 токенов', _est_tokens('х' * 30) == 10)
check('оценка: пусто — минимум 1', _est_tokens('') == 1
      and _est_tokens(None) == 1)
m_tc = {'role': 'assistant', 'content': None,
        'tool_calls': [{'id': '1', 'name': 'shell',
                        'arguments': {'command': 'х' * 300}}]}
check('оценка: tool_calls сообщения учитываются',
      _est_msg_tokens(m_tc) > 100 and _est_msg_tokens(m_tc)
      > _est_tokens(None))
h = Harness(FakeLLM([txt('ок')]), run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000))
check('оценка: запрос включает системный промпт',
      h._est_request('S', None, []) == 1)
check('оценка: запрос включает схемы инструментов',
      h._est_request('S', [{'type': 'function',
                            'function': {'name': 'х' * 300}}], []) > 100)
check('оценка: запрос включает историю с tool_calls',
      h._est_request('S', None, [m_tc]) > 100)

# 9. Потолок — окно минус буфер (opencode calculateCeiling: 15%,
#    но для окон >= 32k не менее 16k)
h_big = Harness(FakeLLM([txt('ок')]), ctx=CtxOpts(context_tokens_user=256192))
check('потолок: 15% окна', h_big._ceiling('user') == 256192 - 38428)
h_mid = Harness(FakeLLM([txt('ок')]), ctx=CtxOpts(context_tokens_user=32000))
check('потолок: окно >= 32k — буфер не менее 16k',
      h_mid._ceiling('user') == 16000)
h_small = Harness(FakeLLM([txt('ок')]), ctx=CtxOpts(context_tokens_user=20))
check('потолок: малое окно — 15%', h_small._ceiling('user') == 17)

# 10. Триггер посреди хода: длинный tool-ход (~55 оценок за итерацию;
#     потолок 510 при окне 600 — достижим на 10-й итерации):
#     компактификация ДО отправки, ход завершается ответом
llm = FakeLLM([tc_resp('c1')] * 10 + [txt(GOOD), txt('готово')])
h = Harness(llm,
            run=RunOpts(prompts=PROMPTS, executor=lambda name, args: 'з' * 120, max_iters=15),
            ctx=CtxOpts(context_tokens_user=600, compact_keep=10))
r = h.handle(10, 'у' * 30)
check('посреди хода: ход завершён ответом', r['text'] == 'готово')
check('посреди хода: раунды инструментов посчитаны', r['iterations'] == 10)
check('посреди хода: компактификация случилась внутри хода',
      any(c['messages'][-1]['content'].startswith(CHECKPOINT_MARK)
          for c in llm.calls))
check('посреди хода: последний вызов — чекпоинт (+ системный)',
      len(llm.calls[-1]['messages']) == 2)
sess = h.sessions.get(10)
check('посреди хода: история — чекпоинт + ответ',
      len(sess.history) == 2
      and sess.history[0]['content'].startswith(CHECKPOINT_MARK))

# 10b. Проверка после КАЖДОГО tool-результата (не только на границе
#      итерации): раунд из 3 тулов — потолок достижим ПОСРЕДИ раунда
#      (после 2-го тула из 3). Окно 196: потолок 166; est после
#      user=11, +asst=96, +tool1=136 (< 166), +tool2=176 (>= 166 —
#      компактификация внутри раунда). Ход завершается ответом.
llm = FakeLLM([tc_resp('c1'), tc_resp('c2'), tc_resp('c3'),
               txt(GOOD), txt('готово')])
h = Harness(llm,
            run=RunOpts(prompts=PROMPTS, executor=lambda name, args: 'з' * 120, max_iters=15),
            ctx=CtxOpts(context_tokens_user=196, compact_keep=10))
# Раунд из трёх тулов — одним ответом модели
llm.script = [{'text': None,
               'tool_calls': [{'id': 'c1', 'name': 't', 'arguments': {}},
                              {'id': 'c2', 'name': 't', 'arguments': {}},
                              {'id': 'c3', 'name': 't', 'arguments': {}}],
               'usage': {'prompt_tokens': 1, 'completion_tokens': 0,
                         'total_tokens': 1}},
              txt(GOOD), txt('готово')]
r = h.handle(100, 'у' * 30)
check('per-tool: ход завершён ответом', r['text'] == 'готово')
cp_calls = [i for i, c in enumerate(llm.calls)
            if str(c['messages'][0].get('content') or ''
                   ).startswith(CHECKPOINT_MARK)]
check('per-tool: компактификация случилась внутри хода', cp_calls)
check('per-tool: чекпоинт появился ДО конца раунда из 3 тулов',
      cp_calls and cp_calls[0] < 4)   # 4-й вызов — уже следующий раунд
sess = h.sessions.get(100)
check('per-tool: история — чекпоинт + ответ',
      len(sess.history) == 2
      and sess.history[0]['content'].startswith(CHECKPOINT_MARK))

# 10c. Оценка запроса учитывает картинки хода (п58/п62): data-URL
#      base64 — в историю не попадает, но в каждом вызове модели есть
im = {'name': 'x.png', 'mime': 'image/png',
      'url': 'data:image/png;base64,' + 'A' * 300}
h = Harness(FakeLLM([txt('ок')]), run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000))
base = h._est_request('S', None, [])
with_img = h._est_request('S', None, [], images=[im])
with_tool = h._est_request('S', None, [], tool_imgs=[im])
check('оценка: картинка чата (п58) учитывается', with_img > base)
check('оценка: картинка view_image (п62) учитывается', with_tool > base)
check('оценка: картинки складываются',
      h._est_request('S', None, [], images=[im, im],
                     tool_imgs=[im]) > with_img)

# 11. Переполнение: провайдер отказал «слишком длинно» — компактификация
#     + ПОВТОР запроса один раз (opencode): ход завершается ответом
llm = FakeLLM([LLMError('HTTP 400: prompt is too long for the model'),
               txt(GOOD),          # резюме компактификации
               txt('готово')])     # ответ после ретрая
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100, compact_keep=10))
sess = h.sessions.get(11)
sess.history = [msg('user' if i % 2 == 0 else 'assistant', 'х' * 3)
                for i in range(60)]
r = h.handle(11, 'новый')
check('ретрай переполнения: ход завершён ответом', r['text'] == 'готово')
check('ретрай переполнения: история компактифицирована',
      sess.history[0]['content'].startswith(CHECKPOINT_MARK))
check('ретрай переполнения: в истории чекпоинт + ответ',
      len(sess.history) == 2 and sess.history[1]['content'] == 'готово')

# 11b. Второй отказ — честная LLMError; сессия выживает
llm = FakeLLM([LLMError('HTTP 400: prompt is too long for the model'),
               txt(GOOD),
               LLMError('HTTP 400: prompt is too long for the model')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100, compact_keep=10))
sess = h.sessions.get('11b')
sess.history = [msg('user' if i % 2 == 0 else 'assistant', 'х' * 3)
                for i in range(60)]
try:
    h.handle('11b', 'новый')
    check('ретрай переполнения: второй отказ — LLMError', False)
except LLMError:
    check('ретрай переполнения: второй отказ — LLMError', True)
check('ретрай переполнения: компактификация случилась до ретрая',
      bool(sess.history)
      and sess.history[0]['content'].startswith(CHECKPOINT_MARK))
llm.script = [txt('ок')]
r = h.handle('11b', 'дальше')
check('ретрай переполнения: сессия выживает после ошибки',
      r['text'] == 'ок')

# 12. Граница хвоста не внутри группы tool_calls (осиротевший
#     tool-результат сервер отвергнет запрос)
llm = FakeLLM([txt('ок')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100, compact_keep=10))
sess = h.sessions.get(12)
sess.history = [
    msg('user', 'старый вопрос'),
    {'role': 'assistant', 'content': None,
     'tool_calls': [{'id': '1', 'name': 't', 'arguments': {}}]},
    msg('tool', 'результат'),
]
h._truncate(sess)      # проверка границы напрямую (юнит)
check('граница: хвост не начинается с осиротевшего tool',
      bool(sess.history) and sess.history[0]['role'] == 'assistant'
      and len(sess.history) == 2)

# 13. Урезка tool-выводов в <recent-context> (opencode: длинные
#     tool-выводы в сохранённой свежей части урезаются)
check('урезка: _clip — начало и конец, середина — маркер',
      _clip('т' * 6000).startswith('т' * 1000)
      and _clip('т' * 6000).endswith('т' * 1000)
      and '…[урезано]…' in _clip('т' * 6000)
      and len(_clip('т' * 6000)) < 6000
      and _clip('короткий') == 'короткий')
llm = FakeLLM([txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=5500, compact_keep=2500))
sess = h.sessions.get(13)
hist = sess.history
for i in range(300):
    hist.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
hist.append({'role': 'assistant', 'content': None,
             'tool_calls': [{'id': '1', 'name': 't', 'arguments': {}}]})
hist.append({'role': 'tool', 'content': 'т' * 6000})
hist.append(msg('user', 'а' * 30))
h.handle(13, 'б' * 30)          # триггер: оценка >= потолка
cp = h.sessions.get(13).history[0]['content']
check('урезка: длинный tool-вывод хвоста урезан в чекпоинте',
      '…[урезано]…' in cp and 'т' * 2000 not in cp)

# 14. Сокращённая версия для суммаризации (фаза 3, opencode deliver):
#     ранний выход «>= окна → обрезка» убран; ступени: весь диалог →
#     история без хвоста → транскрипт со сжатием обменов
# 14a. огромное sys+tools: оценка запроса >= окна, но запрос
#      суммаризации sys/схемы не содержит — суммаризация случается
llm = FakeLLM([txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=4000, compact_keep=10))
sess = h.sessions.get('14a')
sess.history = [msg('user' if i % 2 == 0 else 'assistant', 'х' * 3)
                for i in range(60)]
h.maybe_compact(sess, sys_text='S' * 12000, opts=CompactOpts(force=True))
# оценка = 4000 (sys) + 60 >= окно 4000; запрос суммаризации = 60 + ~907
cp = sess.history[0]['content']
check('упрощение: огромное sys+tools — суммаризация случается',
      cp.startswith(CHECKPOINT_MARK))
check('упрощение: ступень 1 — отправлен весь диалог + промпт',
      len(llm.calls[-1]['messages']) == 61)

# 14b. Ступень 2: весь диалог не влезает, история без хвоста — влезает
#      (окно 4000: target ~3022; est истории 2200, хвост ~200)
llm = FakeLLM([txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=4000, compact_keep=200))
sess = h.sessions.get('14b')
sess.history = [msg('user' if i % 2 == 0 else 'assistant', 'х' * 30)
                for i in range(220)]
h.maybe_compact(sess, opts=CompactOpts(force=True))
check('упрощение: ступень 2 — история без хвоста (200 + промпт)',
      len(llm.calls[-1]['messages']) == 201
      and sess.history[0]['content'].startswith(CHECKPOINT_MARK))

# 14c. Ступень 3: не влезает и без хвоста — транскрипт; обмены
#      режутся старые первыми, отметка о пропущенных
llm = FakeLLM([txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=4000, compact_keep=10))
sess = h.sessions.get('14c')
sess.history = [msg('user' if i % 2 == 0 else 'assistant', 'х' * 30)
                for i in range(600)]
h.maybe_compact(sess, opts=CompactOpts(force=True))
tr = llm.calls[-1]['messages']
check('упрощение: ступень 3 — транскрипт одним сообщением + промпт',
      len(tr) == 2 and tr[0]['role'] == 'user')
check('упрощение: транскрипт — отметка о пропущенных обменах',
      'older exchanges omitted' in tr[0]['content'])
check('упрощение: транскрипт — только user-текст (уровень сжатия)',
      '[user]' in tr[0]['content'] and '[assistant]' not in tr[0]['content'])
check('упрощение: самый свежий обмен не выброшен',
      tr[0]['content'].rstrip().endswith('х' * 30))
check('упрощение: чекпоинт собран',
      sess.history[0]['content'].startswith(CHECKPOINT_MARK))

# 15. Фоновая компактификация (фаза 4, opencode compaction.ts):
#     held-саммари в ОЗУ; старт — конец хода close к потолку;
#     подмена на потолке без вызова модели
# 15a. Старт и held: история не тронута, саммари записано, токены —
#      служебный учёт
llm = FakeLLM([txt('ок'), txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000, compact_keep=10))
# потолок 85000; lead = min(60000, 42500) = 42500; старт: est >= 42500
sess = h.sessions.get('15a')
for i in range(4300):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15a', 'привет')               # est ~43004 >= 42500 — старт
hold = _wait_done(h._compaction._bg.get('15a'))
check('фон: hold запущен и саммари записано',
      hold is not None and hold['done'].is_set() and hold['text'] == GOOD)
check('фон: история не тронута (hold не применён)', len(sess.history) > 1)
check('фон: служебные токены учтены отдельно',
      h._usage.service_usage['total_tokens'] > 0)
check('фон: вызовов ровно два (ход + саммари)', len(llm.calls) == 2)

# 15b. Подмена на потолке: валидный hold — чекпоинт без вызова модели
#      (окно 200000: потолок 170000, lead 60000, порог хвоста 68000)
llm = FakeLLM([txt('ок'), txt(GOOD), txt('ок2')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=200000, compact_keep=10))
sess = h.sessions.get('15b')
for i in range(11000):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15b', 'привет')               # est ~110004 >= 110000 — старт
hold = _wait_done(h._compaction._bg.get('15b'))
check('фон: hold записан до роста', hold is not None and hold['text'] == GOOD)
for i in range(6000):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
n_calls = len(llm.calls)
h.handle('15b', 'ещё')                  # потолок — подмена без вызова модели
check('фон: подмена на потолке — нового вызова суммаризации нет',
      len(llm.calls) == n_calls + 1)
cp = sess.history[0]['content']
check('фон: чекпоинт из hold (резюме + recent-context)',
      cp.startswith(CHECKPOINT_MARK) and '<summary>' in cp and GOOD in cp
      and '<recent-context>' in cp)
check('фон: хвост дословно в recent-context',
      ('х' * 30) in cp.split('<recent-context>')[-1])

# 15c. Отброс по росту хвоста: > 40% потолка — компактификация заново
GOOD2 = '## Objective\n- цель теста 15c\n\n## Next Move\n1. (none)'
llm = FakeLLM([txt('ок'), txt(GOOD), txt(GOOD2)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=200000, compact_keep=10))
sess = h.sessions.get('15c')
for i in range(11000):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15c', 'привет')
hold = _wait_done(h._compaction._bg.get('15c'))
check('фон: hold записан (рост хвоста)', hold is not None)
for i in range(7000):                   # хвост ~70000 > порог 68000
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
n_calls = len(llm.calls)
h.handle('15c', 'ещё')
check('фон: хвост вырос — отказ от hold, суммаризация заново',
      len(llm.calls) == n_calls + 2)    # новое саммари + основной ответ
check('фон: чекпоинт собран после отброса',
      sess.history[0]['content'].startswith(CHECKPOINT_MARK))
check('фон: hold израсходован', '15c' not in h._compaction._bg)

# 15d. Отброс по смене старта истории: /wipe сбрасывает hold
llm = FakeLLM([txt('ок'), txt(GOOD)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000, compact_keep=10))
sess = h.sessions.get('15d')
for i in range(4300):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15d', 'привет')
hold = _wait_done(h._compaction._bg.get('15d'))
check('фон: hold существует до wipe', hold is not None)
r = h.handle('15d', '/wipe')
check('фон: /wipe сбрасывает hold', '15d' not in h._compaction._bg)
check('фон: /wipe отвечает', bool(r.get('text')))

# 15e. Поток не закончился к потолку — ждём (кап BG_JOIN_TIMEOUT)
llm = SlowSummaryLLM([txt('ок'), txt(GOOD), txt('ок2')], 1.0)
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=200000, compact_keep=10))
sess = h.sessions.get('15e')
for i in range(11000):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15e', 'привет')
hold = h._compaction._bg.get('15e')
check('фон: поток запущен', hold is not None)
for i in range(6000):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15e', 'ещё')                  # потолок — ждём поток
check('фон: на потолке ждём поток — чекпоинт собран',
      sess.history[0]['content'].startswith(CHECKPOINT_MARK)
      and GOOD in sess.history[0]['content'])
check('фон: подмена — без нового вызова суммаризации',
      len(llm.calls) == 3)              # ход + саммари + ход

# 15f. Сбой фонового саммари: счётчик до двух, потом останов
llm = FakeLLM([txt('ок1'), LLMError('сбой сети'), LLMError('сбой сети'),
               txt('ок2'), LLMError('сбой сети'), LLMError('сбой сети'),
               txt('ок3')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000, compact_keep=10))
sess = h.sessions.get('15f')
for i in range(4300):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15f', 'раз')
hold = _wait_done(h._compaction._bg.get('15f'))
check('фон: сбой зафиксирован', hold is not None and hold['failed'])
h.handle('15f', 'два')                  # failures=1 < 2 — рестарт
hold = _wait_done(h._compaction._bg.get('15f'))
check('фон: вторая попытка после сбоя', hold is not None and hold['failed'])
h.handle('15f', 'три')                  # failures=2 — останов
hold3 = h._compaction._bg.get('15f')
check('фон: два сбоя — останов (hold сохранён со счётчиком)',
      hold3 is not None and hold3.get('failures', 0) >= 2)
h.handle('15f', 'четыре')               # останов действует
n_prompt = sum(1 for c in llm.calls
               if 'You MUST summarize'
               in str(c['messages'][-1].get('content') or ''))
n_nudge = sum(1 for c in llm.calls
              if NUDGE in str(c['messages'][-1].get('content') or ''))
check('фон: ровно 4 вызова суммаризации (2 попытки × (саммари+NUDGE))',
      n_prompt == 2 and n_nudge == 2)
r = h.handle('15f', 'пять')
check('фон: ходы работают после сбоев', r['text'] == 'ок3')

# 15g. Ключ выключен — фона нет
llm = FakeLLM([txt('ок')])
h = Harness(llm,
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_keep=10, background=False))
sess = h.sessions.get('15g')
for i in range(4300):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant', 'х' * 30))
h.handle('15g', 'привет')
check('фон: ключ выключен — hold и вызов суммаризации отсутствуют',
      '15g' not in h._compaction._bg and len(llm.calls) == 1)

# 16. Конфиг-ключи (фаза 5): compact_buffer и compaction_model
# 16a. compact_buffer: дефолт (None) — 15%, минимум 16k для окон >= 32k
h = Harness(FakeLLM([txt('ок')]), run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000))
check('buffer: дефолт — минимум 16k для окна >= 32k', h._ceiling('user') == 84000)
h = Harness(FakeLLM([txt('ок')]), run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=20000))
check('buffer: дефолт — 15% для малого окна', h._ceiling('user') == 17000)

# 16b. compact_buffer: процент «20%» — 20% окна
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer='20%'))
check('buffer: процент «20%» — 20% окна', h._ceiling('user') == 80000)

# 16c. compact_buffer: число токенов
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer=30000))
check('buffer: число токенов — окно минус буфер', h._ceiling('user') == 70000)

# 16d. Буфер без места (>= окна) игнорируется — дефолт
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer=150000))
check('buffer: без места — игнор, дефолт', h._ceiling('user') == 84000)

# 16e. Мусорная строка — дефолт
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer='abc'))
check('buffer: мусор — дефолт', h._ceiling('user') == 84000)

# 16f. compaction_model: суммаризация — отдельный клиент сессии
session_llm = FakeLLM([txt('ок')])
summary_llm = FakeLLM([txt(GOOD)])
h = Harness(session_llm,
            run=RunOpts(prompts=PROMPTS, summary_client=summary_llm),
            ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
sess = h.sessions.get('16f')
sess.history = [msg('user' if i % 2 == 0 else 'assistant', 'х' * 3)
                for i in range(20)]
h.maybe_compact(sess, opts=CompactOpts(force=True))
check('модель: суммаризация — отдельный клиент',
      len(summary_llm.calls) == 1)
check('модель: клиент сессии не вызывался для суммаризации',
      len(session_llm.calls) == 0)
check('модель: чекпоинт собран',
      sess.history[0]['content'].startswith(CHECKPOINT_MARK))

# 16g. Без summary_client — фолбэк на клиент сессии
session_llm = FakeLLM([txt(GOOD)])
h = Harness(session_llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
sess = h.sessions.get('16g')
sess.history = [msg('user' if i % 2 == 0 else 'assistant', 'х' * 3)
                for i in range(20)]
h.maybe_compact(sess, opts=CompactOpts(force=True))
check('модель: без summary_client — суммаризация у клиента сессии',
      len(session_llm.calls) == 1
      and sess.history[0]['content'].startswith(CHECKPOINT_MARK))

# 17. Ревью-фиксы: мусор compact_buffer и пустые обмены транскрипта
# 17a. Отрицательный буфер — мусор: потолок не выходит за окно
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer=-5000))
check('buffer: отрицательный — мусор, дефолт', h._ceiling('user') == 84000)
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer='-20%'))
check('buffer: отрицательный процент — мусор, дефолт', h._ceiling('user') == 84000)

# 17b. Нечисловой мусор (nan/inf) — дефолт без падения
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer='nan'))
check('buffer: nan — мусор, дефолт (без падения)', h._ceiling('user') == 84000)
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer='inf'))
check('buffer: inf — мусор, дефолт (без падения)', h._ceiling('user') == 84000)
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=100000, compact_buffer=float('nan')))
check('buffer: nan числом — мусор, дефолт (без падения)',
      h._ceiling('user') == 84000)

# 17c. Пустые обмены не завышают счётчик «пропущено»
tr = _shrink_transcript([msg('user', ''), msg('assistant', ''),
                        msg('user', 'у' * 3000),
                        msg('assistant', 'а' * 3000)], 100000)
check('транскрипт: пустой обмен не в счётчике пропущенных',
      tr is not None and 'omitted' not in tr[0]['content'])
check('транскрипт: только пустые обмены — None',
      _shrink_transcript([msg('user', ''), msg('assistant', '')],
                         100000) is None)

# 17d. Сжатие: пропущен считаются только непустые обмены
tight = [msg('user', 'у' * 3000), msg('assistant', 'а' * 3000),
         msg('user', ''), msg('assistant', ''),
         msg('user', 'у' * 30)]
tr = _shrink_transcript(tight, 100)
check('транскрипт: пометка — только реально пропущенные',
      tr is not None and '1 older exchanges omitted' in tr[0]['content']
      and '2 older exchanges omitted' not in tr[0]['content'])

# 18. Мутационное ревью (v1.48.95): пробелы покрытия — выжившие
#     мутации закреплены здесь. M2: ретрай пересобирает payload;
#     M7: защита свежего обмена; M8: резерв под пометку; M11: кап
#     лида фона; M12: дедупликация валидного hold; M18: фингерпринт
#     старта истории.
# 18a. Ретрай после переполнения ПО РАЗМЕРУ: провайдер отказывает
#      тяжёлый запрос; повтор собирается из компактной истории
#      (секция 11 отказ задаёт скриптом — пересборку payload не
#      видела; без пересборки повтор ушёл бы тем же тяжёлым
#      запросом и ход честно упал бы)
llm = OverflowBySize([txt('готово')], 1000)
sum_llm = FakeLLM([txt(GOOD)])
h = Harness(llm,
            run=RunOpts(prompts=PROMPTS, summary_client=sum_llm),
            ctx=CtxOpts(context_tokens_user=3000, compact_keep=10))
sess = h.sessions.get('18a')
for i in range(20):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant',
                            'х' * 300))
try:
    r = h.handle('18a', 'новый')
    ok18 = r['text'] == 'готово'
except LLMError:
    ok18 = False
check('ретрай по размеру: ход завершён ответом', ok18)
check('ретрай по размеру: повтор собран из компактной истории',
      len(llm.calls) == 2
      and _est_msgs(llm.calls[1]['messages']) < 1000
      and _est_msgs(llm.calls[1]['messages'])
      < _est_msgs(llm.calls[0]['messages']))
check('ретрай по размеру: история компактифицирована (чекпоинт)',
      sess.history[0]['content'].startswith(CHECKPOINT_MARK))

# 18b. Защита самого свежего обмена: даже при тесноте не выбрасывается
#      — при нехватке бюджета результат None (голая обрезка), а не
#      транскрипт из одной пометки (мутация: защита не включалась —
#      в 14c бюджета хватало на выброс старых обменов)
m7 = [msg('user', 'у' * 3), msg('assistant', 'а' * 3),
      msg('user', 'у' * 3), msg('assistant', 'а' * 3),
      msg('user', 'у' * 3000), msg('assistant', 'а' * 3000)]
check('транскрипт: свежий обмен не выброшен и при тесноте (None)',
      _shrink_transcript(m7, 500) is None)

# 18c. Резерв под пометку: бюджет = комната минус самая длинная
#      пометка; результат никогда не превышает комнату (мутация: без
#      резерва итог с пометкой выходил за комнату)
m8 = [msg('user', 'у' * 3000), msg('user', 'у' * 1985)]
tr8 = _shrink_transcript(m8, 670)
check('транскрипт: резерв под пометку — результат не выше комнаты',
      tr8 is None
      or _est_tokens(tr8[0]['content']) + 2 <= 670)

# 18d. Кап лида фона: min(60000, потолок//2) — на окне 100k фон не
#      стартует каждый ход (мутация: без капа порог 25000 вместо
#      42500 — саммари лилось бы на каждом ходу)
llm = FakeLLM([txt('ок')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000, compact_keep=10))
sess = h.sessions.get('18d')
for i in range(3000):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant',
                            'х' * 30))
h.handle('18d', 'привет')               # est ~30003 < 42500 — рано
check('фон: кап лида — на 30k фон не стартует',
      '18d' not in h._compaction._bg and len(llm.calls) == 1)
for i in range(1300):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant',
                            'х' * 30))
h.handle('18d', 'ещё раз')               # est ~43005 >= 42500 — старт
check('фон: кап лида — на 43k фон стартует',
      h._compaction._bg.get('18d') is not None)

# 18e. Дедупликация валидного hold: следующий ход рядом с порогом не
#      перезапускает саммари (мутация: каждый ход пересаммаризовал —
#      жиг токенов)
llm = FakeLLM([txt('ок'), txt(GOOD), txt('ок2')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000, compact_keep=10))
sess = h.sessions.get('18e')
for i in range(4300):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant',
                            'х' * 30))
h.handle('18e', 'привет')
hold = _wait_done(h._compaction._bg.get('18e'))
check('фон: hold записан', hold is not None and hold['text'] == GOOD)
n18 = len(llm.calls)
h.handle('18e', 'ещё')
_wait_done(h._compaction._bg.get('18e'))
check('фон: валидный hold не перезапускается (вызовов нет)',
      len(llm.calls) == n18 + 1)
check('фон: hold тот же (не подменён)', h._compaction._bg.get('18e') is hold)

# 18f. Фингерпринт старта истории: старт подменён извне (сравнение с
#      hold['first']) — hold отбрасывается, суммаризация заново
#      (мутация: фингерпринт не сверялся — старое саммари подменяло
#      чужую историю)
GOOD18 = '## Objective\n- цель 18f\n\n## Next Move\n1. (none)'
llm = FakeLLM([txt('ок'), txt(GOOD), txt(GOOD18)])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=100000, compact_keep=10))
sess = h.sessions.get('18f')
for i in range(4300):
    sess.history.append(msg('user' if i % 2 == 0 else 'assistant',
                            'х' * 30))
h.handle('18f', 'привет')
hold = _wait_done(h._compaction._bg.get('18f'))
check('фон: hold записан (фингерпринт)',
      hold is not None and hold['text'] == GOOD)
sess.history[0] = msg('user', 'совсем другое начало')
h.maybe_compact(sess, opts=CompactOpts(force=True, chat_key='18f'))
check('фон: старт истории подменён — hold отброшен, саммари заново',
      len(llm.calls) == 3 and GOOD18 in sess.history[0]['content'])

# 19. п98: окна контекста по ролям (context_tokens_user /
#     context_tokens_admin): окно выбирается по роли хода
#     (session.role); старый единый ключ context_tokens не
#     обрабатывается — как будто его нет (решение владельца
#     2026-12-22)
# 19a. Дефолты без параметров: 16k / 32k
h = Harness(FakeLLM([txt('ок')]), run=RunOpts(prompts=PROMPTS))
check('п98: дефолтные окна — user 16k / admin 32k',
      h._compaction.context_tokens_user == 16000 and h._compaction.context_tokens_admin == 32000)
# Потолки при дефолтном буфере: user — 15% (окно < 32k — минимума
# буфера нет): 16000 - 2400 = 13600; admin — буфер max(15%, 16k)
# = 16000: 32000 - 16000 = 16000
check('п98: потолок по роли (буфер дефолтный)',
      h._ceiling('user') == 13600 and h._ceiling('admin') == 16000)
# 19b. Старый единый параметр context_tokens absent: конструктор его
#      не принимает (решение владельца 2026-12-22 — не обрабатывать,
#      как будто его нет)
try:
    Harness(FakeLLM([txt('ок')]), context_tokens=50000, prompts=PROMPTS)
    absent = False
except TypeError:
    absent = True
check('п98: старый параметр context_tokens — absent (TypeError)', absent)
# 19c. Явные окна ролей
h = Harness(FakeLLM([txt('ок')]),
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=60, context_tokens_admin=200))
check('п98: окна ролей — потолок по каждой',
      h._ceiling('user') == 51 and h._ceiling('admin') == 170)
# 19d. Триггер компактификации по роли сессии: ОДИНАКОВАЯ история
#      (как в секции 1: оценка 57) компактифицируется в user-сессии
#      (потолок 51) и не трогается в admin-сессии (потолок 170)
llm = FakeLLM([txt(GOOD)])
h = Harness(llm,
            run=RunOpts(prompts=PROMPTS),
            ctx=CtxOpts(context_tokens_user=60, context_tokens_admin=200, compact_keep=10))
hist4 = [msg('user', 'у' * 42), msg('assistant', 'о' * 42),
         msg('user', 'а' * 42), msg('assistant', 'а' * 42)]
su = h.sessions.get('19d-u')
su.role = 'user'
su.history = list(hist4)
sa = h.sessions.get('19d-a')
sa.role = 'admin'
sa.history = list(hist4)
check('п98: user-сессия — компактификация срабатывает (потолок 51)',
      h.maybe_compact(su) is True
      and su.history[0]['content'].startswith(CHECKPOINT_MARK))
check('п98: admin-сессия — та же история не тронута (потолок 170)',
      h.maybe_compact(sa) is False and len(sa.history) == 4)
# 19e. context_usage (agent status): окно роли из конфига (п196 —
# знаменатель статуса вместо потолка компактификации)
h2 = Harness(FakeLLM([txt('ок')]),
             run=RunOpts(prompts=PROMPTS),
             ctx=CtxOpts(context_tokens_user=60, context_tokens_admin=200))
h2.sessions.get('19e-u').role = 'user'
h2.sessions.get('19e-a').role = 'admin'
check('п196: context_usage — окно роли из конфига',
      h2.context_usage('19e-u')['window'] == 60
      and h2.context_usage('19e-a')['window'] == 200)

# 20. п120: сверка с opencode — update-рамка (обёртки прежнего
#     чекпоинта), строгая валидация по точному заголовку шаблона,
#     журнал заполненного шаблона после валидации
check('п120: update-рамка — строка про обёртки чекпоинта',
      'wrapper tags from the previous checkpoint' in SUMMARY_FRAME_UPDATE
      and '`<conversation-checkpoint>`' in SUMMARY_FRAME_UPDATE)
check('п120: валидация — точный ###-заголовок принимается',
      _has_heading('### Completed\n- готово'))
check('п120: валидация — точный ##-заголовок принимается',
      _has_heading('## Objective\n- цель'))
check('п120: валидация — произвольный «## Чепуха» не проходит',
      not _has_heading('## Чепуха\n- x'))
check('п120: валидация — голый текст не проходит', not _has_heading(BAD))

# e2e: «## Чепуха» дважды — NUDGE и фолбэк (строгая валидация)
llm = FakeLLM([txt('о' * 42), txt('а' * 42), txt('## Чепуха\n- x'),
               txt('## Чепуха')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
h.handle(20, 'у' * 42)
h.handle(20, 'а' * 42)
check('п120: e2e «## Чепуха» — чекпоинта нет (фолбэк)',
      not h.sessions.get(20).history[0]['content'].startswith(CHECKPOINT_MARK))
check('п120: e2e «## Чепуха» — NUDGE был',
      NUDGE in llm.calls[3]['messages'][-1]['content'])

# e2e: точный ###-заголовок — чекпоинт собран
llm = FakeLLM([txt('о' * 42), txt('а' * 42), txt('### Completed\n- готово')])
h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
h.handle(20, 'у' * 42)
h.handle(20, 'а' * 42)
check('п120: e2e ###-заголовок — чекпоинт собран',
      h.sessions.get(20).history[0]['content'].startswith(CHECKPOINT_MARK))

# журнал: заполненный шаблон после валидации — полный текст
class _Cap(logging.Handler):
    def __init__(self):
        logging.Handler.__init__(self, logging.INFO)
        self.msgs = []

    def emit(self, record):
        self.msgs.append(record.getMessage())


cap = _Cap()
log = logging.getLogger('tg_cli')
log.setLevel(logging.INFO)
log.addHandler(cap)
try:
    llm = FakeLLM([txt('о' * 42), txt('а' * 42), txt(GOOD)])
    h = Harness(llm, run=RunOpts(prompts=PROMPTS), ctx=CtxOpts(context_tokens_user=60, compact_keep=10))
    h.handle(20, 'у' * 42)
    h.handle(20, 'а' * 42)
finally:
    log.removeHandler(cap)
check('п120: журнал — заполненный шаблон после валидации (полный текст)',
      any('сводка компактификации после валидации' in m and GOOD in m
          for m in cap.msgs))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
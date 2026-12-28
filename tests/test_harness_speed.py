# -*- coding: utf-8 -*-
"""Юнит-тесты п161 харнеса: окно скоростей вызовов модели (SpeedStats).

Источник данных — блок timings нормализованного ответа (сервер basalt
считает фазы сам: prompt_ms — чтение промпта, predicted_ms —
генерация). Проверяет: взвешенное среднее по окну (sum(токены)/
sum(мс) — не среднее скоростей вызовов: короткие вызовы не искажают);
вытеснение старых вызовов (deque maxlen); мусор/нули/отрицательные
длительности — вне окна; пустое окно — нули; E2E через Harness:
FakeLLM с timings в ответе — ход питает окно; без timings — окно
пусто (другие провайдеры).

Запуск: python test_harness_speed.py (cwd не важен).
"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.harness import CtxOpts, HandleOpts, Harness, SpeedStats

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
    def __init__(self, resp):
        self.resp = resp
        self.calls = 0

    def complete(self, messages, tools=None):
        self.calls += 1
        return self.resp


# 1. Взвешенное среднее: sum(токены)/sum(мс), а не среднее скоростей
s = SpeedStats()
s.add({'prompt_n': 200, 'prompt_ms': 400.0,
       'predicted_n': 100, 'predicted_ms': 1000.0})   # 100 ток/с ген.
s.add({'prompt_n': 100, 'prompt_ms': 100.0,
       'predicted_n': 50, 'predicted_ms': 250.0})     # 200 ток/с ген.
gen, read_s, n = s.summary()
check('окно: счётчик — два вызова', n == 2)
check('окно: генерация — взвешенно (150/1250 с = 120.0)',
      gen == 120.0)
check('окно: чтение — взвешенно (300/500 с = 600.0)',
      read_s == 600.0)
check('окно: взвешенное ≠ среднее скоростей (150.0)',
      gen != 150.0)

# 2. Вытеснение: окно 3, пять вызовов — остаются последние три
# (скорости 100/200/300/400/500 ток/с; среднее трёх последних = 400.0,
# с учётом вытесненных было бы 300.0)
s = SpeedStats(window=3)
for k in range(5):
    s.add({'prompt_n': 10, 'prompt_ms': 10.0,
           'predicted_n': 100 * (k + 1), 'predicted_ms': 1000.0})
gen, read_s, n = s.summary()
check('окно: вытеснение — остались три вызова', n == 3)
check('окно: вытеснение — среднее по оставшимся', gen == 400.0)

# 3. Мусор/нулевые длительности — вне окна
s = SpeedStats()
for bad in (None, 'мусор', {}, [], {'prompt_n': 10},
            {'prompt_n': 0, 'prompt_ms': 10.0,
             'predicted_n': 10, 'predicted_ms': 10.0},
            {'prompt_n': 10, 'prompt_ms': -5.0,
             'predicted_n': 10, 'predicted_ms': 10.0},
            {'prompt_n': 'много', 'prompt_ms': 10.0,
             'predicted_n': 10, 'predicted_ms': 10.0}):
    s.add(bad)
check('окно: мусор и нули — no-op', s.summary() == (0.0, 0.0, 0))

# 4. Пустое окно — нули
check('окно: пустое — нули', SpeedStats().summary() == (0.0, 0.0, 0))

# 5. E2E: ход питает окно (FakeLLM с timings; 40/800 = 50.0, 100/200 = 500.0)
TMP = Path(tempfile.gettempdir()) / 'tgcli_speed_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)
resp_speed = {'text': 'ок', 'tool_calls': [],
              'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
                        'total_tokens': 15},
              'timings': {'prompt_n': 100, 'prompt_ms': 200.0,
                          'predicted_n': 40, 'predicted_ms': 800.0}}
h = Harness(FakeLLM(resp_speed), ctx=CtxOpts())
h.handle(1, 'привет', opts=HandleOpts(author_id='x'))
gen, read_s, n = h._usage.speed.summary()
check('e2e: ход питает окно', n == 1 and gen == 50.0 and read_s == 500.0)

# 6. E2E: в ответе нет timings — окно пусто (другие провайдеры)
h2 = Harness(FakeLLM({'text': 'ок', 'tool_calls': [],
                      'usage': {'prompt_tokens': 10,
                                'completion_tokens': 5,
                                'total_tokens': 15}}),
             ctx=CtxOpts())
h2.handle(2, 'привет', opts=HandleOpts(author_id='x'))
check('e2e: без timings — окно пусто',
      h2._usage.speed.summary() == (0.0, 0.0, 0))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

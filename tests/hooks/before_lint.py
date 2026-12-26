# -*- coding: utf-8 -*-
"""Lint-хук тест-цикла (п143): Pylint по продуктовому коду.

Вызывается run_all.py ДО пула тестов (хук-фреймворк tests/hooks/,
префикс before_*). Область — продуктовый код: tg_cli/, installer.py,
main.py; тесты НЕ линтерятся (проверяются прогоном регрессии).
Конфиг — .pylintrc в корне репо (подогнан под конвенции проекта;
пороги сложности — дефолты Pylint: долг виден намеренно, решение
владельца 2026-12-27 — текущие максимумы не замораживать).

Режимы:
  * по умолчанию — ADVISORY: сводка (число сообщений + топ символов)
    печатается в вывод цикла, прогон не краснеет — долг виден и
    избавляется, а не блокирует;
  * TG_CLI_LINT_GATE=1 — жёсткий гейт: любое сообщение роняет прогон.

Pylint не установлен (свежий клон без dev-зависимостей) — хук
печатает SKIP и не краснеет (прецедент п77: telethon-SKIP).
"""
import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TARGETS = ['tg_cli', 'installer.py', 'main.py']
TOP_N = 8
TIMEOUT = 300


def main():
    if importlib.util.find_spec('pylint') is None:
        print('lint: SKIP — pylint не установлен '
              '(pip install -r requirements-dev.txt)')
        return 0
    try:
        p = subprocess.run(
            [sys.executable, '-m', 'pylint', *TARGETS,
             '--output-format=json'],
            capture_output=True, timeout=TIMEOUT, cwd=str(REPO))
    except subprocess.TimeoutExpired:
        print(f'lint: ERROR — pylint не ответил за {TIMEOUT} с')
        return 1
    try:
        msgs = json.loads((p.stdout or b'').decode('utf-8', 'replace')
                          or '[]')
    except json.JSONDecodeError:
        print('lint: ERROR — не разобран вывод pylint (json); '
              'stderr: '
              + (p.stderr or b'').decode('utf-8', 'replace').strip()[:200])
        return 1
    n = len(msgs)
    if n == 0:
        print('lint: чисто — 0 сообщений')
        return 0
    syms = Counter(m.get('symbol', '?') for m in msgs)
    top = ', '.join(f'{s}×{c}' for s, c in syms.most_common(TOP_N))
    print(f'lint: {n} сообщений (сводка долга), топ: {top}')
    if os.environ.get('TG_CLI_LINT_GATE') == '1':
        print('lint: GATE (TG_CLI_LINT_GATE=1) — прогон красный по '
              'lint-сообщениям')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

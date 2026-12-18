# -*- coding: utf-8 -*-
"""Раннер полной регрессии: все test_*.py в этом каталоге.

Каждый тест — отдельный подпроцесс (PYTHONIOENCODING=utf-8: консоль
может быть cp1251); в конце — сводка и код возврата (1 при провале).
Артефакты тестов живут во временном каталоге ОС (tempfile.gettempdir).

Запуск: python tests/run_all.py (cwd не важен).
"""
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PER_TEST_TIMEOUT = 600      # секунд на набор (shell-тесты медленнее всех)


def main():
    files = sorted(HERE.glob('test_*.py'))
    if not files:
        print('test_*.py не найдены')
        return 1
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    failed = []
    for f in files:
        try:
            p = subprocess.run([sys.executable, str(f)],
                               capture_output=True, env=env,
                               timeout=PER_TEST_TIMEOUT)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            rc = -1
            p = None
        if rc == 0:
            print(f'OK   {f.name}')
            continue
        failed.append(f.name)
        print(f'FAIL {f.name} (код {rc})')
        if p is not None:
            tail = (p.stdout or b'').decode('utf-8', 'replace').splitlines()
            for line in tail[-6:]:
                print(f'     {line}')
    print(f'всего: {len(files)}, провалов: {len(failed)}')
    if failed:
        for name in failed:
            print(f'  - {name}')
        return 1
    print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
    return 0


if __name__ == '__main__':
    sys.exit(main())

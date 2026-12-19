# -*- coding: utf-8 -*-
"""Раннер полной регрессии: все test_*.py в этом каталоге.

Каждый тест — отдельный подпроцесс (PYTHONIOENCODING=utf-8: консоль
может быть cp1251). Файлы исполняются ПАРАЛЛЕЛЬНО (пул воркеров):
тесты сна/IO-bound и изолированы (свой временный каталог и эфемерные
порты у каждого; фиксированный порт только у rotation) — последователь
ный прогон держал 20 ядер в простое и складывал время всех файлов
(78 с), пул срезает до критического пути самого медленного (~20 с).

В конце — сводка и код возврата (1 при провале). Артефакты тестов
живут во временном каталоге ОС (tempfile.gettempdir).

Запуск: python tests/run_all.py (cwd не важен).
"""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
PER_TEST_TIMEOUT = 600      # секунд на набор (shell-тесты медленнее всех)
WORKERS = min(8, max(1, os.cpu_count() or 4))   # пул: сна/IO-bound тесты


def run_one(f):
    """Один набор: подпроцесс, код возврата + хвост вывода при провале."""
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    try:
        p = subprocess.run([sys.executable, str(f)],
                           capture_output=True, env=env,
                           timeout=PER_TEST_TIMEOUT)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        return f.name, -1, None
    if rc != 0:
        tail = (p.stdout or b'').decode('utf-8', 'replace').splitlines()
        return f.name, rc, tail[-6:]
    return f.name, 0, None


def main():
    files = sorted(HERE.glob('test_*.py'))
    if not files:
        print('test_*.py не найдены')
        return 1
    failed = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futures = [ex.submit(run_one, f) for f in files]
        # порядок — по завершению (live-обратная связь), не по алфавиту
        for fut in as_completed(futures):
            name, rc, tail = fut.result()
            if rc == 0:
                print(f'OK   {name}', flush=True)
                continue
            failed.append(name)
            print(f'FAIL {name} (код {rc})', flush=True)
            for line in tail or []:
                print(f'     {line}', flush=True)
    print(f'всего: {len(files)}, провалов: {len(failed)}')
    if failed:
        for name in failed:
            print(f'  - {name}')
        return 1
    print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
    return 0


if __name__ == '__main__':
    sys.exit(main())

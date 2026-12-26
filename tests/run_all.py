# -*- coding: utf-8 -*-
"""Раннер полной регрессии: все test_*.py в этом каталоге.

Каждый тест — отдельный подпроцесс (PYTHONIOENCODING=utf-8: консоль
может быть cp1251). Файлы исполняются ПАРАЛЛЕЛЬНО (пул воркеров):
тесты сна/IO-bound и изолированы (свой временный каталог и эфемерные
порты у каждого; фиксированный порт только у rotation) — последователь
ный прогон держал 20 ядер в простое и складывал время всех файлов
(78 с), пул срезает до критического пути самого медленного (~20 с).

Первая строка вывода SKIP — файл сам себя пропустил (например, нет
telethon — п77): в сводке помечается SKIP, провалом не считается.

Хук-фреймворк (п143): до пула тестов run_all.py вызывает скрипты
tests/hooks/before_*.py (по алфавиту), после пула — after_*.py;
произвольный код (пока один: lint-хук before_lint.py — сводка
Pylint по продуктовому коду, advisory). Провал хука (rc != 0)
красит прогон; провал before-фазы — тесты не запускаются.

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
WORKERS = min(8, max(1, os.cpu_count() or 4))   # пул: сна/IO-bound
HOOKS_DIR = HERE / 'hooks'
HOOK_TIMEOUT = 300          # секунд на хук (pylint медленнее тестов) тесты

# Герметичность секретов (п103 уровень 1): тесты НЕ должны трогать
# настоящий keyring ОС (чтение реальных секретов/запись в сервис
# tg-harness) — все подпроцессы получают MemoryStore через хук
# окружения (secrets_store.default_store)
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'


def run_one(f):
    """Один набор: подпроцесс, код возврата + хвост вывода при провале;
    skip — файл сам себя пропустил (первая строка SKIP, п77)."""
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    try:
        p = subprocess.run([sys.executable, str(f)],
                           capture_output=True, env=env,
                           timeout=PER_TEST_TIMEOUT)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        return f.name, -1, None, False
    out = (p.stdout or b'').decode('utf-8', 'replace')
    if rc != 0:
        return f.name, rc, out.splitlines()[-6:], False
    return f.name, 0, None, out.lstrip().startswith('SKIP')


def run_hook(hook):
    """Один хук: подпроцесс из корня репо; (rc, строки вывода)."""
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    try:
        p = subprocess.run([sys.executable, str(hook)],
                           capture_output=True, env=env,
                           timeout=HOOK_TIMEOUT, cwd=str(HERE.parent))
    except subprocess.TimeoutExpired:
        return 1, ['таймаут']
    out = (p.stdout or b'').decode('utf-8', 'replace')
    return p.returncode, out.splitlines()


def run_hooks(prefix):
    """tests/hooks/{prefix}*.py по алфавиту; 0 — все зелёные.

    Хук-фреймворк (п143): произвольный код до/после тестов. Провал
    (rc != 0) — прогон краснеет; вывод хуков с префиксом HOOK.
    """
    if not HOOKS_DIR.is_dir():
        return 0
    bad = 0
    for h in sorted(HOOKS_DIR.glob(f'{prefix}*.py')):
        rc, lines = run_hook(h)
        if rc == 0:
            for ln in lines:
                print(f'HOOK {h.name}: {ln}', flush=True)
        else:
            bad += 1
            print(f'HOOK FAIL {h.name} (код {rc})', flush=True)
            for ln in lines[-6:]:
                print(f'     {ln}', flush=True)
    return bad


def main():
    files = sorted(HERE.glob('test_*.py'))
    if not files:
        print('test_*.py не найдены')
        return 1
    if run_hooks('before_'):
        print('пред-хуки провалены — тесты не запускаются')
        return 1
    failed = []
    skipped = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futures = [ex.submit(run_one, f) for f in files]
        # порядок — по завершению (live-обратная связь), не по алфавиту
        for fut in as_completed(futures):
            name, rc, tail, is_skip = fut.result()
            if rc == 0:
                if is_skip:
                    skipped.append(name)
                    print(f'SKIP {name}', flush=True)
                else:
                    print(f'OK   {name}', flush=True)
                continue
            failed.append(name)
            print(f'FAIL {name} (код {rc})', flush=True)
            for line in tail or []:
                print(f'     {line}', flush=True)
    bad_after = run_hooks('after_')
    print(f'всего: {len(files)}, провалов: {len(failed)}')
    if skipped:
        print(f'пропущено: {len(skipped)} ({", ".join(skipped)})')
    if failed:
        for name in failed:
            print(f'  - {name}')
    if failed or bad_after:
        return 1
    print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
    return 0


if __name__ == '__main__':
    sys.exit(main())

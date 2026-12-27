# -*- coding: utf-8 -*-
"""Общие механизмы движков voice/tts (voice.py — faster-whisper,
tts.py — Piper): каталог моделей, проверка доступности движка,
установка через pip.

pip install — без консольного окна (Windows): демон detached,
console-app ребёнок без CREATE_NO_WINDOW всплывает окном на мгновение
(тот же класс, что harness_tools._NO_WINDOW). На POSIX 0 — no-op."""

import subprocess
import sys
from importlib import import_module
from pathlib import Path

# pip install — без консольного окна (Windows); на POSIX 0 — no-op
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def models_dir(config):
    """Каталог моделей: <каталог конфига>/models (создаётся по мере
    нужды; общий для voice и tts)."""
    d = Path(config.path).parent / 'models'
    d.mkdir(parents=True, exist_ok=True)
    return d


def module_available(*names):
    """Доступен ли хотя бы один пакет (без импорта-падения): проверка
    движка (voice — faster_whisper; tts — piper_tts/piper)."""
    for name in names:
        try:
            import_module(name)
        except ImportError:
            continue
        return True
    return False


def pip_install(pip_name, notify=None, error=RuntimeError):
    """Установка движка через pip (один раз). Сбой — error (сообщение
    с хвостом вывода pip)."""
    if notify:
        notify(f'ставлю {pip_name} (pip, один раз)...')
    r = subprocess.run(
        [sys.executable, '-m', 'pip', 'install', pip_name],
        capture_output=True, text=True, check=False,
        creationflags=_NO_WINDOW)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or '')[-300:]
        raise error(f'pip install {pip_name} не удался: {tail}')

# -*- coding: utf-8 -*-
"""Общие механизмы движков voice/tts (voice.py — faster-whisper,
tts.py — Piper): каталог моделей, проверка доступности движка,
установка через pip.

pip install — без консольного окна (Windows): демон detached,
console-app ребёнок без CREATE_NO_WINDOW всплывает окном на мгновение
(тот же класс, что harness_tools._NO_WINDOW). На POSIX 0 — no-op."""

import json
import subprocess
import sys
import time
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
    result = subprocess.run(
        [sys.executable, '-m', 'pip', 'install', pip_name],
        capture_output=True, text=True, check=False,
        creationflags=_NO_WINDOW)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or '')[-300:]
        raise error(f'pip install {pip_name} не удался: {tail}')


def marker_path(config, name):
    """Файл-маркер установки движка в каталоге моделей (name — имя
    файла маркера: 'tts_installed.json' / 'installed.json'; п195 —
    консолидация маркер-I/O voice/tts)."""
    return models_dir(config) / name


def write_marker(config, name, key, value):
    """Маркер явной установки: JSON {key: value, installed_at: ts}
    (key — 'voice' для tts, 'model' для voice)."""
    marker_path(config, name).write_text(
        json.dumps({key: value, 'installed_at': time.time()}),
        encoding='utf-8')


def read_marker(config, name):
    """Содержимое маркера установки как dict (None — маркера нет или
    битый JSON)."""
    try:
        return json.loads(
            marker_path(config, name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None

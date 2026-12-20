# -*- coding: utf-8 -*-
"""Распознавание речи (голосовые → текст) для агентного режима.

Движок — faster-whisper (необязательная зависимость; ставится один раз
командой `voice setup`). Модель (по умолчанию small) скачивается один
раз в <каталог конфига>/models/ — дальше всё офлайн, без загрузок.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

ENGINE_PIP = 'faster-whisper'
DEFAULT_MODEL = 'small'

# pip install — без консольного окна (Windows): демон detached,
# console-app ребёнок без CREATE_NO_WINDOW всплывает окном на мгновение
# (тот же класс, что harness_tools._NO_WINDOW). На POSIX 0 — no-op.
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class VoiceError(Exception):
    """Ошибка распознавания речи (понятное сообщение пользователю)."""


def models_dir(config):
    """Каталог моделей: <каталог конфига>/models (создаётся по мере нужды)."""
    d = Path(config.path).parent / 'models'
    d.mkdir(parents=True, exist_ok=True)
    return d


def engine_installed():
    """Доступен ли faster-whisper (без импорта-падения)."""
    try:
        import faster_whisper  # noqa: F401
        return True
    except ImportError:
        return False


def _marker(config):
    """Файл-маркер успешного voice setup в каталоге моделей."""
    return models_dir(config) / 'installed.json'


def model_installed(config, model=None):
    """Устанавливал ли пользователь модель явно (voice setup).

    Авто-разбор голосовых включён только после явной установки: иначе
    клиент не должен ничего качать сам. Маркер хранит имя модели —
    сменил voice_model → нужно повторить setup.
    """
    m = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    try:
        data = json.loads(_marker(config).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return bool(data) and data.get('model') == m


# Кэш загруженных моделей: {имя_модели: WhisperModel} — сессия не грузит
# модель на каждое сообщение (загрузка из кэша — секунды, не минуты)
_WM_CACHE = {}


def _model(config, model=None):
    """(WhisperModel, имя модели) — из кэша или с загрузкой в models_dir."""
    m = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    wm = _WM_CACHE.get(m)
    if wm is None:
        from faster_whisper import WhisperModel
        wm = WhisperModel(m, device='cpu', compute_type='int8',
                          download_root=str(models_dir(config)))
        _WM_CACHE[m] = wm
    return wm, m


def setup(config, model=None, notify=None):
    """Установить движок и скачать модель (однократно).

    notify(text) — необязательный статус-колбэк. Возвращает
    {'engine': ..., 'model': ..., 'dir': ...}.
    """
    m = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    if not engine_installed():
        if notify:
            notify(f'ставлю {ENGINE_PIP} (pip, один раз)...')
        r = subprocess.run(
            [sys.executable, '-m', 'pip', 'install', ENGINE_PIP],
            capture_output=True, text=True, creationflags=_NO_WINDOW)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or '')[-300:]
            raise VoiceError(f'pip install {ENGINE_PIP} не удался: {tail}')
    if notify:
        notify(f'скачиваю/грузую модель «{m}» (один раз)...')
    try:
        _wm, m2 = _model(config, m)
    except Exception as e:            # noqa: BLE001 — сеть/диск/модель
        raise VoiceError(
            f'модель «{m}» не загружена: {type(e).__name__}: {e}') from None
    # маркер явной установки: авто-разбор голосовых с этого момента включён
    _marker(config).write_text(
        json.dumps({'model': m2, 'installed_at': time.time()}),
        encoding='utf-8')
    return {'engine': ENGINE_PIP, 'model': m2,
            'dir': str(models_dir(config))}


def _model_dirs(config):
    """Подкаталоги models_dir — скачанные модели (раскладка HF-кэша)."""
    d = models_dir(config)
    return [p for p in d.iterdir() if p.is_dir()]


def _dir_size(path):
    """Суммарный размер каталога в байтах (ошибки доступа пропускаем)."""
    total = 0
    for p in Path(path).rglob('*'):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def remove(config, model=None, notify=None):
    """Удалить модель(ли) — антипод setup.

    model — конкретная модель; без неё удаляются все модели в models_dir
    вместе с маркером installed.json. Сам pip-движок (faster-whisper)
    остаётся — это общая зависимость. Возвращает
    {'removed': [...], 'freed': байт, 'dir': ...}.
    """
    import shutil
    m = str(model) if model else None
    targets = [p for p in _model_dirs(config)
               if m is None or p.name.endswith(m)]
    freed = 0
    removed = []
    for p in targets:
        freed += _dir_size(p)
        shutil.rmtree(p, ignore_errors=True)
        removed.append(p.name)
    _WM_CACHE.clear()          # сбросить кэш загруженных моделей процесса
    _marker(config).unlink(missing_ok=True)   # снимаем маркер установки
    return {'removed': removed, 'freed': freed,
            'dir': str(models_dir(config))}


def _decode_audio(path):
    """Аудиофайл → float32 моно 16 кГц (numpy.ndarray) через av.

    faster-whisper внутри зовёт av.open(..., metadata_errors=...) — с
    av>=19 несовместимо (аргумент убран). Декодируем сами и отдаём
    массив напрямую модели, обходя decode_audio движка.
    """
    import av
    import numpy as np
    chunks = []

    def _take(frame):
        arr = frame.to_ndarray().astype('float32') / 32768.0
        chunks.append(arr.reshape(-1))

    with av.open(str(path)) as container:
        resampler = av.AudioResampler(format='s16p', layout='mono',
                                      rate=16000)
        for frame in container.decode(audio=0):
            for rf in resampler.resample(frame):
                _take(rf)
        for rf in resampler.resample(None):       # хвост ресемплера
            _take(rf)
    if not chunks:
        return np.zeros(0, dtype='float32')
    return np.concatenate(chunks)


def transcribe(config, path, model=None):
    """Аудиофайл (.oga/.mp3/...) → {'text', 'language', 'model'}.

    Модель берётся из аргумента или конфига (voice_model, по умолчанию
    small); при первом запуске скачивается в models_dir(config), дальше
    — из кэша процесса. Аудио декодируется самим (_decode_audio).
    """
    if not engine_installed():
        raise VoiceError('Движок распознавания не установлен — '
                         'выполни: voice setup')
    if not model_installed(config, model):
        raise VoiceError('Модель распознавания не установлена — выполни '
                         'один раз: voice setup [модель]')
    p = Path(path)
    if not p.exists():
        raise VoiceError(f'Файл не найден: {path}')
    try:
        wm, m = _model(config, model)
        audio = _decode_audio(p)
        segments, info = wm.transcribe(audio)
        text = ' '.join(s.text.strip() for s in segments).strip()
    except VoiceError:
        raise
    except Exception as e:            # noqa: BLE001 — движок/аудио
        raise VoiceError(
            f'распознавание не удалось: {type(e).__name__}: {e}') from None
    return {'text': text,
            'language': getattr(info, 'language', None),
            'model': m}

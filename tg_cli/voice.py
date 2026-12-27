# -*- coding: utf-8 -*-
"""Распознавание речи (голосовые → текст) для агентного режима.

Движок — faster-whisper (необязательная зависимость; ставится один раз
командой `voice setup`). Модель (по умолчанию small) скачивается один
раз в <каталог конфига>/models/<модель>/ — дальше всё офлайн, без
загрузок. Скачивание — собственный загрузчик (п131): Range-чанки
(дозакачка), таймаут на чанк, повторы, проверка sha256 — стойкость к
зависаниям длинных соединений (клиент huggingface_hub виснет на
некоторых сетях); huggingface_hub в скачивании не участвует.
Язык распознавания — явный (п133): voice_language из конфига
(по умолчанию 'ru' — small на коротких фразах путает языки);
пустая строка — авто-определение.
"""

import hashlib
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ENGINE_PIP = 'faster-whisper'
DEFAULT_MODEL = 'small'
DEFAULT_LANGUAGE = 'ru'   # язык по умолчанию (п133); '' в конфиге — авто

# Закачка модели (п131): API-список файлов HF (tree/main) + resolve-URL
HF_API = 'https://huggingface.co'
# Белый список файлов репозитория под закачку (что нужно для загрузки/
# инференса; .gitattributes/README не нужны). vocabulary.txt/.json —
# вариант — зависит от репо (small — .txt, turbo — .json; движок качает
# vocabulary.* — п136)
MODEL_FILES = ('config.json', 'preprocessor_config.json',
               'tokenizer.json', 'tokenizer_config.json',
               'vocabulary.txt', 'vocabulary.json',
               'model.bin', 'model.safetensors')
_CHUNK = 4 * 1024 * 1024   # Range-чанк (4 МБ): короткие запросы — зависание не копит байты
_TIMEOUT = 30              # socket-таймаут на чанк: нет данных 30с — завис → повтор
_RETRIES = 5               # повторов на чанк (backoff 2→30с)
_RETRY_BASE = 2.0


def _human(n):
    """Размер для статуса: МБ (≥1 МБ) или КБ."""
    return f'{n >> 20} МБ' if n >= (1 << 20) else f'{n >> 10} КБ'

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


def _repo_id(m):
    """Репозиторий на HF Hub: полный ID ('org/name') — как есть;
    имя модели (нейминг faster-whisper, например 'small') — через
    маппинг движка (п136): turbo/large-v3-turbo живут на
    mobiuslabsgmbh, distil-* на faster-distil-whisper — одного
    префикса Systran не хватает. Маппинг недоступен (движок не
    установлен) — фолбэк на префикс Systran."""
    if '/' in m:
        return m
    try:
        from faster_whisper.utils import _MODELS
        if m in _MODELS:
            return _MODELS[m]
    except ImportError:
        pass
    return f'Systran/faster-whisper-{m}'


def _http_json(url):
    """Малый GET (JSON): метаданные (список файлов) — короткий запрос,
    таймаут."""
    req = urllib.request.Request(url, headers={'User-Agent': 'tg-cli'})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        return json.loads(r.read().decode('utf-8'))


def _repo_files(repo):
    """Файлы репозитория (HF API tree/main) → [{'path', 'size',
    'sha256'}]: только белый список MODEL_FILES; sha256 — для LFS-
    файлов (lfs.oid), None — у обычных."""
    data = _http_json(f'{HF_API}/api/models/{repo}/tree/main')
    out = []
    for e in data:
        if not isinstance(e, dict) or e.get('type') != 'file':
            continue
        if e.get('path') not in MODEL_FILES:
            continue
        lfs = e.get('lfs') if isinstance(e.get('lfs'), dict) else {}
        out.append({'path': str(e['path']),
                    'size': int(e.get('size') or 0),
                    'sha256': lfs.get('oid')})
    return out


def _http_download(url, dest, size, sha256=None, notify=None, desc=''):
    """Файл → dest (п131, собственный загрузчик):

    - чанки по _CHUNK байт (Range) — короткие запросы: зависание
      одного чанка не рвёт закачку целиком (длинные соединения
      виснут на некоторых сетях — клиент huggingface_hub именно так);
    - таймаут на чанк (_TIMEOUT): нет данных — зависание → повтор
      того же чанка (backoff, до _RETRIES раз);
    - дозакачка: частичный файл — продолжаем с его размера (сервер
      проигнорировал Range и отдал весь файл — перезаписываем с
      нуля);
    - проверка sha256 (LFS-файлы): несовпадение — файл удалён,
      VoiceError (повтор setup — закачка с нуля).
    """
    if size <= 0:                      # пустой файл — создать/обнулить
        dest.write_bytes(b'')
        return
    pos = 0
    if dest.exists():
        pos = dest.stat().st_size
        if pos > size:                 # мусор прошлой попытки — заново
            dest.unlink()
            pos = 0
    backoff = _RETRY_BASE
    fails = 0
    next_pct = 10
    while pos < size:
        end = min(pos + _CHUNK, size) - 1
        req = urllib.request.Request(
            url, headers={'Range': f'bytes={pos}-{end}',
                          'User-Agent': 'tg-cli'})
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
                data = r.read()
                full = getattr(r, 'status', 206) == 200
        except Exception as e:         # noqa: BLE001 — сеть/зависание/HTTP
            fails += 1
            if fails > _RETRIES:
                raise VoiceError(
                    f'{desc}: закачка не удалась после {_RETRIES} '
                    f'повторов ({type(e).__name__}: {e}) — дозакачка: '
                    'запусти voice setup повторно') from e
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
            continue
        if not data:                   # пустой чанк — тоже сбой (повтор)
            fails += 1
            if fails > _RETRIES:
                raise VoiceError(f'{desc}: сервер вернул пустой чанк')
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
            continue
        fails = 0
        mode = 'wb' if full else 'ab'  # 200 (Range проигнорирован) — перезапись
        with open(dest, mode) as f:
            f.write(data)
        pos = len(data) if full else pos + len(data)
        # Прогресс — только для многочанковых файлов (иначе шум)
        if size and notify and size >= _CHUNK:
            pct = pos * 100 // size
            if pct >= next_pct:
                notify(f'{desc}: {pct}% '
                       f'({_human(pos)}/{_human(size)})')
                next_pct = pct + 10
    if sha256:
        h = hashlib.sha256()
        with open(dest, 'rb') as f:
            for block in iter(lambda: f.read(1 << 20), b''):
                h.update(block)
        if h.hexdigest() != sha256:
            dest.unlink(missing_ok=True)
            raise VoiceError(f'{desc}: контрольная сумма не совпала — '
                             'файл удалён, запусти voice setup повторно')


def _ensure_model_files(config, m, notify=None):
    """Файлы модели → <models_dir>/<m>/ (п131): список из HF API,
    недостающие — закачка собственным загрузчиком. Идемпотентно:
    файл на месте нужного размера — пропуск. Возвращает каталог."""
    repo = _repo_id(m)
    try:
        files = _repo_files(repo)
    except VoiceError:
        raise
    except Exception as e:             # noqa: BLE001 — сеть/список
        raise VoiceError(f'репозиторий {repo}: список файлов недоступен '
                         f'({type(e).__name__}: {e})') from e
    if not files:
        raise VoiceError(f'репозиторий {repo}: не найдено файлов модели '
                         f'({", ".join(MODEL_FILES)})')
    d = models_dir(config) / m
    for f in files:
        dest = d / f['path']
        if dest.is_file() and dest.stat().st_size == f['size']:
            continue                   # уже на месте — пропуск
        if notify:
            notify(f'{f["path"]}: скачиваю ({_human(f["size"])})...')
        d.mkdir(parents=True, exist_ok=True)
        _http_download(f'{HF_API}/{repo}/resolve/main/{f["path"]}',
                       dest, f['size'], sha256=f.get('sha256'),
                       notify=notify, desc=f['path'])
    return d


# Кэш загруженных моделей: {имя_модели: WhisperModel} — сессия не грузит
# модель на каждое сообщение (загрузка из кэша — секунды, не минуты)
_WM_CACHE = {}


def _model(config, model=None):
    """(WhisperModel, имя модели) — из кэша или с загрузкой.

    Источник загрузки (п131): каталог <models>/<m> (собственный
    загрузчик — voice setup) приоритетнее; каталога нет — прежний
    путь (huggingface_hub через faster-whisper с download_root —
    старые установки)."""
    m = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    wm = _WM_CACHE.get(m)
    if wm is None:
        from faster_whisper import WhisperModel
        local = models_dir(config) / m
        if (local / 'config.json').is_file():
            wm = WhisperModel(str(local), device='cpu',
                              compute_type='int8')
        else:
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
            capture_output=True, text=True, check=False,
            creationflags=_NO_WINDOW)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or '')[-300:]
            raise VoiceError(f'pip install {ENGINE_PIP} не удался: {tail}')
    # п131: файлы модели → <models>/<m>/ — собственный загрузчик
    # (чанки, дозакачка, проверка sha256): huggingface_hub не
    # участвует; в память модель грузится при первой транскрипции
    try:
        dir_path = _ensure_model_files(config, m, notify=notify)
    except VoiceError:
        raise
    except Exception as e:            # noqa: BLE001 — сеть/диск
        raise VoiceError(
            f'модель «{m}» не скачана: {type(e).__name__}: {e}') from None
    # маркер явной установки: авто-разбор голосовых с этого момента включён
    _marker(config).write_text(
        json.dumps({'model': m, 'installed_at': time.time()}),
        encoding='utf-8')
    return {'engine': ENGINE_PIP, 'model': m, 'dir': str(dir_path)}


def _model_dirs(config):
    """Подкаталоги models_dir — скачанные модели: <models>/<m>/ (п131)
    и старая раскладка HF-кэша (models--org--repo)."""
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
    small); установка — voice setup (п131: файлы в <models>/<m>/),
    в память грузится один раз (кэш процесса _WM_CACHE). Аудио
    декодируется самим (_decode_audio). Язык — явный (п133):
    voice_language из конфига (по умолчанию 'ru'); пустая строка —
    авто-определение (language=None, старое поведение).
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
    # п133 (решение владельца 2026-12-26): язык — явный; small на
    # коротких фразах путает языки (русская речь → польская). Не задан
    # — DEFAULT_LANGUAGE; нормализация strip/lower; '' — авто-определение
    lang = config.data.get('voice_language')
    if lang is None:
        lang = DEFAULT_LANGUAGE
    lang = str(lang).strip().lower() or None
    try:
        wm, m = _model(config, model)
        audio = _decode_audio(p)
        segments, info = wm.transcribe(audio, language=lang)
        text = ' '.join(s.text.strip() for s in segments).strip()
    except VoiceError:
        raise
    except Exception as e:            # noqa: BLE001 — движок/аудио
        raise VoiceError(
            f'распознавание не удалось: {type(e).__name__}: {e}') from None
    return {'text': text,
            'language': getattr(info, 'language', None),
            'model': m}

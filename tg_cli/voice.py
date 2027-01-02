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
Устройство разбора — voice_regognition_device из конфига (п212):
GPU/GPUX/CPU/CPUX (X — номер устройства), регистр не важен;
устройства нет в системе — запуск на доступном; не задан — CPU.
"""

import hashlib
import json
import logging
import re
import time
import urllib.request
from pathlib import Path

from .engines import (marker_path, models_dir, module_available, pip_install,
                      read_marker, write_marker)
from .fs_util import dir_size

ENGINE_PIP = 'faster-whisper'
DEFAULT_MODEL = 'small'
DEFAULT_LANGUAGE = 'ru'   # язык по умолчанию (п133); '' в конфиге — авто
_MARKER = 'installed.json'   # маркер успешного setup в models_dir

_log = logging.getLogger('tg_cli.voice')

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


def _human(size):
    """Размер для статуса: МБ (≥1 МБ) или КБ."""
    return f'{size >> 20} МБ' if size >= (1 << 20) else f'{size >> 10} КБ'


class VoiceError(Exception):
    """Ошибка распознавания речи (понятное сообщение пользователю)."""


def engine_installed():
    """Доступен ли faster-whisper (без импорта-падения)."""
    return module_available('faster_whisper')


def model_installed(config, model=None):
    """Устанавливал ли пользователь модель явно (voice setup).

    Авто-разбор голосовых включён только после явной установки: иначе
    клиент не должен ничего качать сам. Маркер хранит имя модели —
    сменил voice_model → нужно повторить setup.
    """
    model = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    data = read_marker(config, _MARKER)
    return bool(data) and data.get('model') == model


def _repo_id(model):
    """Репозиторий на HF Hub: полный ID ('org/name') — как есть;
    имя модели (нейминг faster-whisper, например 'small') — через
    маппинг движка (п136): turbo/large-v3-turbo живут на
    mobiuslabsgmbh, distil-* на faster-distil-whisper — одного
    префикса Systran не хватает. Маппинг недоступен (движок не
    установлен) — фолбэк на префикс Systran."""
    if '/' in model:
        return model
    try:
        from faster_whisper.utils import _MODELS
        if model in _MODELS:
            return _MODELS[model]
    except ImportError:
        pass
    return f'Systran/faster-whisper-{model}'


def _http_json(url):
    """Малый GET (JSON): метаданные (список файлов) — короткий запрос,
    таймаут."""
    req = urllib.request.Request(url, headers={'User-Agent': 'tg-cli'})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode('utf-8'))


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


def _verify_sha256(dest, sha256, desc):
    """Контрольная сумма sha256 закачанного файла (LFS-файлы):
    несовпадение — файл удалён, VoiceError (повтор setup — закачка с
    нуля). Перенос дословный из _http_download."""
    if not sha256:
        return
    hasher = hashlib.sha256()
    with open(dest, 'rb') as file:
        for block in iter(lambda: file.read(1 << 20), b''):
            hasher.update(block)
    if hasher.hexdigest() != sha256:
        dest.unlink(missing_ok=True)
        raise VoiceError(f'{desc}: контрольная сумма не совпала — '
                         'файл удалён, запусти voice setup повторно')


class DownloadOpts:
    """Опции загрузки _http_download (п155 R0917): sha256 —
    контрольная сумма (LFS-файлы; несовпадение — файл удалён),
    notify — callback прогресса, desc — описание файла в сообщениях
    и ошибках."""

    def __init__(self, sha256=None, notify=None, desc=''):
        self.sha256 = sha256
        self.notify = notify
        self.desc = desc


def _http_download(url, dest, size, opts=None):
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

    Хвост опций — холдер DownloadOpts (п155 R0917).
    """
    opts = opts or DownloadOpts()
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
        # п156 R0914: end — инлайн (одноиспользуемая)
        req = urllib.request.Request(
            url, headers={'Range': f'bytes={pos}-{min(pos + _CHUNK, size) - 1}',
                          'User-Agent': 'tg-cli'})
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                data = resp.read()
                full = getattr(resp, 'status', 206) == 200
        except Exception as e:         # noqa: BLE001 — сеть/зависание/HTTP
            fails += 1
            if fails > _RETRIES:
                raise VoiceError(
                    f'{opts.desc}: закачка не удалась после {_RETRIES} '
                    f'повторов ({type(e).__name__}: {e}) — дозакачка: '
                    'запусти voice setup повторно') from e
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
            continue
        if not data:                   # пустой чанк — тоже сбой (повтор)
            fails += 1
            if fails > _RETRIES:
                raise VoiceError(f'{opts.desc}: сервер вернул пустой чанк')
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
            continue
        fails = 0
        # 200 (Range проигнорирован) — перезапись (п156 R0914: mode
        # инлайн)
        with open(dest, 'wb' if full else 'ab') as file:
            file.write(data)
        pos = len(data) if full else pos + len(data)
        # Прогресс — только для многочанковых файлов (иначе шум)
        if size and opts.notify and size >= _CHUNK:
            pct = pos * 100 // size
            if pct >= next_pct:
                opts.notify(f'{opts.desc}: {pct}% '
                            f'({_human(pos)}/{_human(size)})')
                next_pct = pct + 10
    _verify_sha256(dest, opts.sha256, opts.desc)


def _ensure_model_files(config, model, notify=None):
    """Файлы модели → <models_dir>/<m>/ (п131): список из HF API,
    недостающие — закачка собственным загрузчиком. Идемпотентно:
    файл на месте нужного размера — пропуск. Возвращает каталог."""
    repo = _repo_id(model)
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
    d = models_dir(config) / model
    for file in files:
        dest = d / file['path']
        if dest.is_file() and dest.stat().st_size == file['size']:
            continue                   # уже на месте — пропуск
        if notify:
            notify(f'{file["path"]}: скачиваю ({_human(file["size"])})...')
        d.mkdir(parents=True, exist_ok=True)
        _http_download(f'{HF_API}/{repo}/resolve/main/{file["path"]}',
                       dest, file['size'],
                       opts=DownloadOpts(sha256=file.get('sha256'),
                                         notify=notify, desc=file['path']))
    return d


# Кэш загруженных моделей: {(модель, устройство, индекс): WhisperModel} —
# сессия не грузит модель на каждое сообщение (загрузка из кэша —
# секунды, не минуты)
_WM_CACHE = {}

# Устройство разбора голоса (п212): регистронезависимый разбор значения
# voice_regognition_device — GPU/GPUX/CPU/CPUX (X — номер устройства;
# у CPU индекс не значим)
_DEVICE_SPEC = re.compile(r'(GPU|CPU)(\d+)?', re.IGNORECASE)


def _parse_device_spec(value):
    """Значение voice_regognition_device → ('gpu'|'cpu', индекс|None);
    None — значение не распознано."""
    if value is None:
        return None
    match = _DEVICE_SPEC.fullmatch(str(value).strip())
    if not match:
        return None
    index = match.group(2)
    return match.group(1).lower(), int(index) if index else None


def _cuda_device_count():
    """Число CUDA-устройств, видимых процессу (ctranslate2); 0 — CUDA
    нет или движок не отвечает."""
    try:
        import ctranslate2
        return int(ctranslate2.get_cuda_device_count())
    except Exception:            # noqa: BLE001 — нет CUDA-стена/движка
        return 0


def _resolve_device(config, announce=True):
    """(device, device_index, compute_type) — где грузить модель (п212).

    Ключ voice_regognition_device (решение владельца 2027-01-02):
    GPU/GPUX/CPU/CPUX, регистр не важен, X — номер устройства;
    устройства нет в системе — запуск на том, что есть: GPU без
    индекса — первое доступное (0), GPUN при N вне диапазона — тоже
    0, CUDA нет вовсе — CPU. Ключ не задан/пустой/не распознан — CPU
    (дефолт — прежнее поведение). announce=False — без warning-логов
    (повторный резолв на пути фолбэка)."""
    raw = config.data.get('voice_regognition_device')
    if raw is None or not str(raw).strip():
        return 'cpu', None, 'int8'
    spec = _parse_device_spec(raw)
    if spec is None:
        if announce:
            _log.warning('voice_regognition_device: значение «%s» не '
                         'распознано — разбор голоса на CPU', raw)
        return 'cpu', None, 'int8'
    kind, index = spec
    if kind == 'cpu':
        return 'cpu', None, 'int8'      # CPUN: индекс у CPU не значим
    count = _cuda_device_count()
    if count <= 0:
        if announce:
            _log.warning('CUDA-устройств нет — модель разбора голоса '
                         'грузится на CPU')
        return 'cpu', None, 'int8'
    if index is None:
        index = 0                      # GPU без номера — первое доступное
    elif index >= count:
        if announce:
            _log.warning('GPU%d нет в системе (доступно %d) — GPU 0',
                         index, count)
        index = 0
    return 'cuda', index, 'float16'


def _load(config, model, device, device_index, compute_type):
    """WhisperModel на заданном устройстве (п212). Источник загрузки
    (п131): каталог <models>/<m> (собственный загрузчик — voice setup)
    приоритетнее; каталога нет — прежний путь (huggingface_hub через
    faster-whisper с download_root — старые установки)."""
    from faster_whisper import WhisperModel
    models = models_dir(config)
    local = models / model
    kwargs = {'device': device, 'compute_type': compute_type}
    if device == 'cuda':
        kwargs['device_index'] = device_index
    if (local / 'config.json').is_file():
        return WhisperModel(str(local), **kwargs)
    return WhisperModel(model, download_root=str(models), **kwargs)


def _model(config, model=None):
    """(WhisperModel, имя модели) — из кэша или с загрузкой.

    Устройство — voice_regognition_device из конфига (п212); ключ
    кэша — (модель, устройство, индекс)."""
    model = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    device, device_index, compute_type = _resolve_device(config)
    # п214: журнал фаз разбора — где и чем грузится модель (форензика
    # «где застрял»: живой кейс 2027-01-02)
    _log.info('разбор голоса: модель=%s устройство=%s%s', model, device,
              f' индекс {device_index}' if device_index is not None else '')
    key = (model, device, device_index)
    wm = _WM_CACHE.get(key)
    if wm is None:
        wm = _load(config, model, device, device_index, compute_type)
        _WM_CACHE[key] = wm
    return wm, model


def setup(config, model=None, notify=None):
    """Установить движок и скачать модель (однократно).

    notify(text) — необязательный статус-колбэк. Возвращает
    {'engine': ..., 'model': ..., 'dir': ...}.
    """
    model = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    if not engine_installed():
        pip_install(ENGINE_PIP, notify, VoiceError)
    # п131: файлы модели → <models>/<m>/ — собственный загрузчик
    # (чанки, дозакачка, проверка sha256): huggingface_hub не
    # участвует; в память модель грузится при первой транскрипции
    try:
        dir_path = _ensure_model_files(config, model, notify=notify)
    except VoiceError:
        raise
    except Exception as e:            # noqa: BLE001 — сеть/диск
        raise VoiceError(
            f'модель «{model}» не скачана: {type(e).__name__}: {e}') from None
    # маркер явной установки: авто-разбор голосовых с этого момента включён
    write_marker(config, _MARKER, 'model', model)
    return {'engine': ENGINE_PIP, 'model': model, 'dir': str(dir_path)}


def _model_dirs(config):
    """Подкаталоги models_dir — скачанные модели: <models>/<m>/ (п131)
    и старая раскладка HF-кэша (models--org--repo)."""
    d = models_dir(config)
    return [path for path in d.iterdir() if path.is_dir()]


def remove(config, model=None, notify=None):
    """Удалить модель(ли) — антипод setup.

    model — конкретная модель; без неё удаляются все модели в models_dir
    вместе с маркером installed.json. Сам pip-движок (faster-whisper)
    остаётся — это общая зависимость. Возвращает
    {'removed': [...], 'freed': байт, 'dir': ...}.
    """
    import shutil
    model = str(model) if model else None
    targets = [path for path in _model_dirs(config)
               if model is None or path.name.endswith(model)]
    freed = 0
    removed = []
    for path in targets:
        freed += dir_size(path)
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path.name)
    _WM_CACHE.clear()          # сбросить кэш загруженных моделей процесса
    marker_path(config, _MARKER).unlink(missing_ok=True)   # снимаем маркер установки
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
    авто-определение (language=None, старое поведение). Устройство —
    voice_regognition_device (п212); сбой CUDA «в бою» при живом
    устройстве — один повтор на CPU (решение владельца 2027-01-02).
    """
    if not engine_installed():
        raise VoiceError('Движок распознавания не установлен — '
                         'выполни: voice setup')
    if not model_installed(config, model):
        raise VoiceError('Модель распознавания не установлена — выполни '
                         'один раз: voice setup [модель]')
    audio_path = Path(path)
    if not audio_path.exists():
        raise VoiceError(f'Файл не найден: {path}')
    # п133 (решение владельца 2026-12-26): язык — явный; small на
    # коротких фразах путает языки (русская речь → польская). Не задан
    # — DEFAULT_LANGUAGE; нормализация strip/lower; '' — авто-определение
    lang = config.data.get('voice_language')
    if lang is None:
        lang = DEFAULT_LANGUAGE
    lang = str(lang).strip().lower() or None
    model = model or str(config.data.get('voice_model') or DEFAULT_MODEL)
    _t0 = time.time()   # п214: время разбора — журнал завершения
    try:
        wm, model = _model(config, model)
        audio = _decode_audio(audio_path)
        segments, info = wm.transcribe(audio, language=lang)
        text = ' '.join(segment.text.strip() for segment in segments).strip()
    except VoiceError:
        raise
    except Exception as e:            # noqa: BLE001 — движок/аудио
        if _resolve_device(config, announce=False)[0] != 'cuda':
            raise VoiceError(
                f'распознавание не удалось: {type(e).__name__}: {e}') from None
        # п212 (решение владельца 2027-01-02): устройство есть, но CUDA
        # в бою сломалась (нет cuDNN и т.п.) — один повтор на CPU.
        _log.warning('разбор голоса на GPU сломался (%s: %s) — повтор на CPU',
                     type(e).__name__, e)
        try:
            wm = _load(config, model, 'cpu', None, 'int8')
            _WM_CACHE[(model, 'cpu', None)] = wm
            audio = _decode_audio(audio_path)
            segments, info = wm.transcribe(audio, language=lang)
            text = ' '.join(segment.text.strip() for segment in segments).strip()
        except VoiceError:
            raise
        except Exception as err:        # noqa: BLE001 — движок/аудио
            raise VoiceError(
                f'распознавание не удалось: {type(err).__name__}: {err}') from None
    # п214: журнал завершения — сколько заняло и что вышло (форензика)
    _log.info('разбор голоса завершён: %.1f с, %d симв.',
              time.time() - _t0, len(text))
    return {'text': text,
            'language': getattr(info, 'language', None),
            'model': model}

# -*- coding: utf-8 -*-
"""Синтез речи (текст → голосовое) для агентного режима.

Движок — Piper (необязательная зависимость; ставится один раз командой
`tts setup`). Модель голоса (по умолчанию ru_RU-dmitri-medium) скачивается
один раз в <каталог конфига>/models/ — дальше всё офлайн, без загрузок.
Результат синтеза — OGG/Opus (формат голосовых Telegram); если кодировать
нечем, фолбэк — WAV как есть.
"""

import json
import subprocess
import sys
import time
import wave
from pathlib import Path

ENGINE_PIP = 'piper-tts'
DEFAULT_VOICE = 'ru_RU-dmitri-medium'
OPUS_RATE = 48000        # стандарт для Opus; Piper выдаёт 22050/24000

# pip install — без консольного окна (Windows): демон detached,
# console-app ребёнок без CREATE_NO_WINDOW всплывает окном на мгновение
# (тот же класс, что harness_tools._NO_WINDOW). На POSIX 0 — no-op.
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class TtsError(Exception):
    """Ошибка синтеза речи (понятное сообщение пользователю)."""


def models_dir(config):
    """Каталог моделей: <каталог конфига>/models (общий с voice)."""
    d = Path(config.path).parent / 'models'
    d.mkdir(parents=True, exist_ok=True)
    return d


def engine_installed():
    """Доступен ли Piper (без импорта-падения; piper_tts — новое имя
    пакета, piper — устаревшее совместимое)."""
    try:
        import piper_tts  # noqa: F401
        return True
    except ImportError:
        try:
            import piper  # noqa: F401
            return True
        except ImportError:
            return False


def _marker(config):
    """Файл-маркер успешного tts setup в каталоге моделей."""
    return models_dir(config) / 'tts_installed.json'


def voice_installed(config, voice=None):
    """Устанавливал ли пользователь голос явно (tts setup).

    Авто-синтез включён только после явной установки: иначе клиент не
    должен ничего качать сам. Маркер хранит имя голоса — сменил
    tts_voice → нужно повторить setup.
    """
    v = voice or str(config.data.get('tts_voice') or DEFAULT_VOICE)
    try:
        data = json.loads(_marker(config).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return bool(data) and data.get('voice') == v


def available_voices():
    """Список голосов, доступных для скачивания (сеть; по явному запросу)."""
    if not engine_installed():
        raise TtsError('Движок синтеза не установлен — выполни: tts setup')
    try:
        try:
            from piper_tts.download_voices import get_voices
        except ImportError:
            from piper.download_voices import get_voices
        return sorted(get_voices())
    except Exception as e:            # noqa: BLE001 — сеть/каталог голосов
        raise TtsError(f'список голосов не получен: '
                       f'{type(e).__name__}: {e}') from None


# Кэш загруженных голосов: {имя: PiperVoice} — сессия не грузит модель на
# каждую фразу (загрузка — доли секунды)
_VOICE_CACHE = {}


def _voice_obj(config, voice):
    """PiperVoice из кэша или загрузка .onnx из models_dir (один раз)."""
    vo = _VOICE_CACHE.get(voice)
    if vo is None:
        try:
            from piper_tts import PiperVoice
        except ImportError:
            from piper import PiperVoice
        # load сам выведет config как <onnx>.json — путь обязателен полный
        vo = PiperVoice.load(models_dir(config) / f'{voice}.onnx')
        _VOICE_CACHE[voice] = vo
    return vo


def setup(config, voice=None, notify=None):
    """Установить движок и скачать голос (однократно).

    notify(text) — необязательный статус-колбэк. Возвращает
    {'engine': ..., 'voice': ..., 'dir': ...}.
    """
    v = voice or str(config.data.get('tts_voice') or DEFAULT_VOICE)
    if not engine_installed():
        if notify:
            notify(f'ставлю {ENGINE_PIP} (pip, один раз)...')
        r = subprocess.run(
            [sys.executable, '-m', 'pip', 'install', ENGINE_PIP],
            capture_output=True, text=True, check=False,
            creationflags=_NO_WINDOW)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or '')[-300:]
            raise TtsError(f'pip install {ENGINE_PIP} не удался: {tail}')
    if notify:
        notify(f'скачиваю голос «{v}» (один раз)...')
    try:
        try:
            from piper_tts.download_voices import download_voice
        except ImportError:
            from piper.download_voices import download_voice
        name = download_voice(v, models_dir(config))
    except Exception as e:            # noqa: BLE001 — сеть/диск/голос
        raise TtsError(
            f'голос «{v}» не скачан: {type(e).__name__}: {e}') from None
    config.data['tts_voice'] = name
    config.save()
    # маркер явной установки: авто-синтез с этого момента включён
    _marker(config).write_text(
        json.dumps({'voice': name, 'installed_at': time.time()}),
        encoding='utf-8')
    _VOICE_CACHE.pop(name, None)      # на случай устаревшего кэша процесса
    return {'engine': ENGINE_PIP, 'voice': name,
            'dir': str(models_dir(config))}


def _voice_files(d):
    """Скачанные голоса Piper: *.onnx-файлы в каталоге моделей
    (модели whisper лежат подкаталогами — их не трогаем)."""
    return sorted(p for p in Path(d).iterdir()
                  if p.is_file() and p.suffix == '.onnx')


def remove(config, voice=None):
    """Удалить голос(а) — антипод setup.

    voice — конкретный голос; без неё удаляются все голоса в models_dir
    вместе с маркером tts_installed.json. Сам pip-движок (piper-tts)
    остаётся — это общая зависимость. Возвращает
    {'removed': [...], 'freed': байт, 'dir': ...}.
    """
    d = models_dir(config)
    targets = [p for p in _voice_files(d)
               if voice is None or p.stem == str(voice)]
    freed = 0
    removed = []
    for p in targets:
        # .onnx + парный ему .onnx.json (конфиг голоса)
        for f in (p, p.with_suffix(p.suffix + '.json')):
            if f.exists():
                try:
                    freed += f.stat().st_size
                    f.unlink()
                except OSError:
                    pass
        removed.append(p.stem)
        _VOICE_CACHE.pop(p.stem, None)
    # удалённый голос был выбран в конфиге — сбрасываем выбор
    if voice is None or str(config.data.get('tts_voice') or '') in removed:
        config.data['tts_voice'] = None
        config.save()
    _marker(config).unlink(missing_ok=True)   # снимаем маркер установки
    return {'removed': removed, 'freed': freed, 'dir': str(d)}


def _wav_to_opus(wav_path, ogg_path):
    """WAV → OGG/Opus (формат голосовых Telegram) через av (PyAV).

    Ресемплинг в 48 кГц моно (стандарт Opus); битрейт 24 кбит/с —
    компромисс качества и размера для речи.
    """
    import av
    with av.open(str(wav_path)) as inc:
        resampler = av.AudioResampler(format='s16p', layout='mono',
                                      rate=OPUS_RATE)
        with av.open(str(ogg_path), 'w') as out:
            stream = out.add_stream('libopus', rate=OPUS_RATE)
            stream.layout = 'mono'
            try:
                stream.bit_rate = 24000
            except Exception:         # noqa: BLE001 — старые версии av
                pass
            for frame in inc.decode(audio=0):
                for rf in resampler.resample(frame):
                    for packet in stream.encode(rf):
                        out.mux(packet)
            for packet in stream.encode(None):    # flush хвоста
                out.mux(packet)


def synthesize(config, text, out_base, voice=None, fmt=None):
    """Текст → голосовой файл. out_base — путь без расширения.

    fmt: None — предпочесть OGG/Opus (формат войсов Telegram), при
    невозможности кодировать — WAV; 'wav' — только WAV; 'ogg' — только
    OGG/Opus (ошибка, если кодировать нечем).
    Голос — из аргумента или конфига (tts_voice, по умолчанию
    ru_RU-dmitri-medium); должен быть явно установлен (tts setup).
    Возвращает {'path', 'format', 'voice', 'bytes'}.
    """
    text = (text or '').strip()
    if not text:
        raise TtsError('Пустой текст — нечего синтезировать')
    if not engine_installed():
        raise TtsError('Движок синтеза не установлен — выполни: tts setup')
    v = voice or str(config.data.get('tts_voice') or DEFAULT_VOICE)
    if not voice_installed(config, v):
        raise TtsError(f'Голос «{v}» не установлен — выполни один раз: '
                       'tts setup [голос]')
    try:
        vo = _voice_obj(config, v)
    except Exception as e:            # noqa: BLE001 — загрузка модели
        raise TtsError(f'голос «{v}» не грузится: '
                       f'{type(e).__name__}: {e}') from None
    wav_path = Path(str(out_base) + '.wav')
    try:
        with wave.open(str(wav_path), 'wb') as wf:
            vo.synthesize_wav(text, wf)
        with wave.open(str(wav_path)) as wf:
            frames = wf.getnframes()
        if not frames:
            raise TtsError('Речь не синтезирована (пустой результат)')
        if fmt == 'wav':
            return {'path': str(wav_path), 'format': 'wav', 'voice': v,
                    'bytes': wav_path.stat().st_size}
        # OGG/Opus — формат голосовых Telegram; фолбэк — WAV как есть
        ogg_path = Path(str(out_base) + '.ogg')
        try:
            _wav_to_opus(wav_path, ogg_path)
        except Exception as e:         # noqa: BLE001 — нет кодировщика
            if fmt == 'ogg':
                wav_path.unlink(missing_ok=True)
                raise TtsError(f'OGG/Opus недоступен: '
                               f'{type(e).__name__}: {e}') from None
            return {'path': str(wav_path), 'format': 'wav', 'voice': v,
                    'bytes': wav_path.stat().st_size}
        wav_path.unlink(missing_ok=True)
        return {'path': str(ogg_path), 'format': 'ogg', 'voice': v,
                'bytes': ogg_path.stat().st_size}
    except TtsError:
        wav_path.unlink(missing_ok=True)
        raise
    except Exception as e:            # noqa: BLE001 — движок/диск
        wav_path.unlink(missing_ok=True)
        raise TtsError(
            f'синтез не удался: {type(e).__name__}: {e}') from None

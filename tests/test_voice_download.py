# -*- coding: utf-8 -*-
"""Юнит-тесты собственного загрузчика voice-модели (п131).

Клиент huggingface_hub виснет на закачке больших LFS-файлов на
некоторых сетях (0 байт: Xet и обычный HTTP) — curl с того же CDN
качает исправно. п131: voice setup скачивает сам — Range-чанки
(короткие запросы + дозакачка), таймаут на чанк, повторы с backoff,
sha256-проверка LFS-файлов. Здесь всё то же, но на фейковом сервере
(без сети): чанки, дозакачка, повторы, пустой чанк, sha256, игнор
Range сервером, белый список файлов, идемпотентность setup,
приоритет каталога <models>/<m>/ в _model, резолв _repo_id через
маппинг движка (п136).

Запуск: python test_voice_download.py (cwd не важен).
"""
import hashlib
import json
import sys
import tempfile
import time
import types
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import voice


class _Cfg:
    """Минимальный конфиг: путь к файлу + данные (models_dir —
    <каталог конфига>/models)."""

    def __init__(self, root):
        self.path = str(Path(root) / 'config.jsonc')
        self.data = {}


class _Resp:
    """Фейковый HTTP-ответ (контекст-менеджер как у urlopen)."""

    def __init__(self, data, status=206):
        self._data = data
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _range_server(data):
    """Фейковый сервер с поддержкой Range: (urlopen, список запросов)."""
    calls = []

    def urlopen(req, timeout=None):
        rng = req.headers.get('Range')
        calls.append(rng)
        if not rng:
            return _Resp(data)
        a, b = (int(x) for x in rng.split('=', 1)[1].split('-', 1))
        return _Resp(data[a:b + 1])
    return urlopen, calls


def _with_sleep_silenced(fn):
    """time.sleep — no-op (повторы с backoff не ждут реально)."""
    orig = time.sleep
    time.sleep = lambda s: None
    try:
        return fn()
    finally:
        time.sleep = orig


# 1. _repo_id + _repo_files: белый список MODEL_FILES, LFS → sha256
assert voice._repo_id('small') == 'Systran/faster-whisper-small'
assert voice._repo_id('org/repo') == 'org/repo'
# п136: резолв через маппинг движка — turbo/large-v3-turbo живут на
# mobiuslabsgmbh, distil-* на faster-distil-whisper (одного префикса
# Systran не хватает); движок absent — фолбэк на префикс
try:
    from faster_whisper.utils import _MODELS as _fw_models
except ImportError:
    _fw_models = None
if _fw_models:
    assert voice._repo_id('turbo') == \
        'mobiuslabsgmbh/faster-whisper-large-v3-turbo'
    assert voice._repo_id('large-v3-turbo') == \
        'mobiuslabsgmbh/faster-whisper-large-v3-turbo'
    assert voice._repo_id('distil-large-v2') == \
        'Systran/faster-distil-whisper-large-v2'
else:
    assert voice._repo_id('turbo') == 'Systran/faster-whisper-turbo'
assert voice._repo_id(
    'mobiuslabsgmbh/faster-whisper-large-v3-turbo') == \
    'mobiuslabsgmbh/faster-whisper-large-v3-turbo'
# п136: белый список покрывает оба варианта vocabulary (small — .txt,
# turbo — .json; движок качает vocabulary.*)
assert 'vocabulary.txt' in voice.MODEL_FILES
assert 'vocabulary.json' in voice.MODEL_FILES
api = [
    {'type': 'file', 'path': '.gitattributes', 'size': 1477},
    {'type': 'file', 'path': 'model.bin', 'size': 483546902,
     'lfs': {'oid': '3e3059', 'size': 483546902}},
    {'type': 'file', 'path': 'config.json', 'size': 2370},
    {'type': 'directory', 'path': 'folder'},
    {'type': 'file', 'path': 'README.md', 'size': 1998},
]
got_url = []
orig_json = voice._http_json
voice._http_json = lambda url: (got_url.append(url), api)[1]
try:
    out = voice._repo_files('Systran/faster-whisper-small')
finally:
    voice._http_json = orig_json
assert got_url == ['https://huggingface.co/api/models/'
                   'Systran/faster-whisper-small/tree/main'], got_url
assert out == [{'path': 'model.bin', 'size': 483546902,
                'sha256': '3e3059'},
               {'path': 'config.json', 'size': 2370, 'sha256': None}], out

# 2. закачка чанками (Range): тело собрано из нескольких запросов,
#    прогресс — только для многочанкового файла
tmp = tempfile.mkdtemp(prefix='tgcli_vdl_')
dest = Path(tmp) / 'model.bin'
body = bytes(range(256)) * 10                     # 2560 байт
orig_chunk = voice._CHUNK
voice._CHUNK = 1024
urlopen, calls = _range_server(body)
notes = []
orig_urlopen = urllib.request.urlopen
urllib.request.urlopen = urlopen
try:
    voice._http_download('https://x/model.bin', dest, len(body),
                         opts=voice.DownloadOpts(notify=notes.append,
                                                 desc='model.bin'))
finally:
    urllib.request.urlopen = orig_urlopen
    voice._CHUNK = orig_chunk
assert dest.read_bytes() == body, 'тело собрано неверно'
assert calls == ['bytes=0-1023', 'bytes=1024-2047',
                 'bytes=2048-2559'], calls
assert len(notes) == 3 and notes[0].startswith('model.bin: 40%'), notes

# 3. дозакачка: частичный файл — продолжаем с его размера
dest = Path(tmp) / 'resume.bin'
dest.write_bytes(body[:1024])
urlopen, calls = _range_server(body)
voice._CHUNK = 1024
urllib.request.urlopen = urlopen
try:
    voice._http_download('https://x/r.bin', dest, len(body))
finally:
    urllib.request.urlopen = orig_urlopen
    voice._CHUNK = orig_chunk
assert calls[0] == 'bytes=1024-2047', calls       # не с нуля
assert dest.read_bytes() == body

# 4. сбой чанка → повтор → успех (таймаут сети на первом запросе)
dest = Path(tmp) / 'retry.bin'
small = b'hello world'                            # один чанк
state = {'n': 0}
srv, calls = _range_server(small)


def _flaky(req, timeout=None):
    state['n'] += 1
    if state['n'] <= 2:
        raise OSError('timeout')
    return srv(req, timeout)


urllib.request.urlopen = _flaky
try:
    _with_sleep_silenced(lambda: voice._http_download(
        'https://x/r.bin', dest, len(small)))
finally:
    urllib.request.urlopen = orig_urlopen
assert dest.read_bytes() == small
assert state['n'] == 3, state                     # 2 сбоя + успех

# 5. повторы исчерпаны → VoiceError (попыток ровно _RETRIES + 1)
dest = Path(tmp) / 'fail.bin'
orig_retries = voice._RETRIES
voice._RETRIES = 2
state = {'n': 0}


def _always_fail(req, timeout=None):
    state['n'] += 1
    raise OSError('timeout')


urllib.request.urlopen = _always_fail
err = None
try:
    _with_sleep_silenced(lambda: voice._http_download(
        'https://x/f.bin', dest, 100,
        opts=voice.DownloadOpts(desc='f.bin')))
except voice.VoiceError as e:
    err = e
finally:
    urllib.request.urlopen = orig_urlopen
    voice._RETRIES = orig_retries
assert err is not None and '2 повторов' in str(err), err
assert state['n'] == 3, state

# 6. пустой чанк — тоже сбой: повтор, затем успех
dest = Path(tmp) / 'empty.bin'
state = {'n': 0}
srv, calls = _range_server(small)


def _empty_once(req, timeout=None):
    state['n'] += 1
    if state['n'] == 1:
        return _Resp(b'')
    return srv(req, timeout)


urllib.request.urlopen = _empty_once
try:
    _with_sleep_silenced(lambda: voice._http_download(
        'https://x/e.bin', dest, len(small)))
finally:
    urllib.request.urlopen = orig_urlopen
assert dest.read_bytes() == small
assert state['n'] == 2, state                     # пустой → повтор

# 7. sha256: несовпадение → VoiceError + файл удалён; совпадение → ок
urlopen7, _ = _range_server(small)
urllib.request.urlopen = urlopen7
try:
    bad = Path(tmp) / 'bad.bin'
    try:
        voice._http_download('https://x/b.bin', bad, len(small),
                             opts=voice.DownloadOpts(
                                 sha256=hashlib.sha256(b'wrong').hexdigest()))
        raise AssertionError('sha256 не проверен')
    except voice.VoiceError as e:
        assert 'контрольная сумма' in str(e), e
    assert not bad.exists(), 'файл с неверной суммой должен быть удалён'
    good = Path(tmp) / 'good.bin'
    voice._http_download('https://x/g.bin', good, len(small),
                         opts=voice.DownloadOpts(
                             sha256=hashlib.sha256(small).hexdigest()))
    assert good.read_bytes() == small
finally:
    urllib.request.urlopen = orig_urlopen

# 8. сервер проигнорировал Range (200 + весь файл) → перезапись с нуля
dest = Path(tmp) / 'full200.bin'
dest.write_bytes(b'stale partial data')           # мусор прошлой попытки


def _full_200(req, timeout=None):
    return _Resp(body, status=200)


urllib.request.urlopen = _full_200
try:
    voice._http_download('https://x/f2.bin', dest, len(body))
finally:
    urllib.request.urlopen = orig_urlopen
assert dest.read_bytes() == body, '200 должен перезаписать файл'

# 9. пустой файл (size=0) — создан, запросов нет
dest = Path(tmp) / 'zero.bin'


def _no_request(req, timeout=None):
    raise AssertionError('запрос не нужен')


urllib.request.urlopen = _no_request
try:
    voice._http_download('https://x/z.bin', dest, 0)
finally:
    urllib.request.urlopen = orig_urlopen
assert dest.is_file() and dest.stat().st_size == 0

# 10. _ensure_model_files: идемпотентность (верный размер — пропуск),
#     качаются только недостающие; ошибки API — VoiceError
tmp2 = tempfile.mkdtemp(prefix='tgcli_vdl2_')
cfg = _Cfg(tmp2)
mdir = Path(tmp2) / 'models' / 'small'
mdir.mkdir(parents=True)
(mdir / 'config.json').write_bytes(b'x' * 5)      # уже на месте
files = [{'path': 'config.json', 'size': 5, 'sha256': None},
         {'path': 'model.bin', 'size': 10, 'sha256': 'aa'}]
got_dl = []
orig_rf, orig_dl = voice._repo_files, voice._http_download


def _fake_dl(url, dest, size, opts=None):
    # п155: хвост — холдер DownloadOpts (реальная сигнатура
    # _http_download); фейк использует только sha256
    sha256 = opts.sha256 if opts is not None else None
    got_dl.append((url, str(dest), size, sha256))
    dest.write_bytes(b'y' * size)


voice._repo_files = lambda repo: files
voice._http_download = _fake_dl
try:
    d = voice._ensure_model_files(cfg, 'small')
    assert d == mdir
    assert got_dl == [('https://huggingface.co/Systran/'
                       'faster-whisper-small/resolve/main/model.bin',
                       str(mdir / 'model.bin'), 10, 'aa')], got_dl
    # список файлов недоступен → понятная ошибка
    def _boom(repo):
        raise OSError('network down')
    voice._repo_files = _boom
    try:
        voice._ensure_model_files(cfg, 'small')
        raise AssertionError('ошибка API не превратилась в VoiceError')
    except voice.VoiceError as e:
        assert 'список файлов недоступен' in str(e), e
    # репозиторий без файлов модели → VoiceError
    voice._repo_files = lambda repo: []
    try:
        voice._ensure_model_files(cfg, 'small')
        raise AssertionError('пустой список не вызвал VoiceError')
    except voice.VoiceError as e:
        assert 'не найдено файлов' in str(e), e
finally:
    voice._repo_files, voice._http_download = orig_rf, orig_dl

# 11. setup: маркер установки + результат (движок уже стоит)
tmp3 = tempfile.mkdtemp(prefix='tgcli_vdl3_')
cfg3 = _Cfg(tmp3)
orig_ei, orig_emf = voice.engine_installed, voice._ensure_model_files
setup_calls = []


def _fake_emf(config, m, notify=None):
    setup_calls.append(m)
    return Path(tmp3) / 'models' / m


voice.engine_installed = lambda: True
voice._ensure_model_files = _fake_emf
try:
    res = voice.setup(cfg3, notify=lambda t: None)
    assert res == {'engine': voice.ENGINE_PIP, 'model': 'small',
                   'dir': str(Path(tmp3) / 'models' / 'small')}, res
    assert setup_calls == ['small']
    marker = json.loads((Path(tmp3) / 'models' / 'installed.json')
                        .read_text(encoding='utf-8'))
    assert marker['model'] == 'small' and 'installed_at' in marker
    res = voice.setup(cfg3, 'medium')             # явная модель
    assert setup_calls[-1] == 'medium' and res['model'] == 'medium'
    marker = json.loads((Path(tmp3) / 'models' / 'installed.json')
                        .read_text(encoding='utf-8'))
    assert marker['model'] == 'medium'
finally:
    voice.engine_installed, voice._ensure_model_files = orig_ei, orig_emf

# 12. _model: каталог <models>/<m>/ приоритетнее; без него — прежний
#     путь (download_root — старая раскладка HF-кэша)
orig_fw = sys.modules.get('faster_whisper')
fake_fw = types.ModuleType('faster_whisper')
wm_calls = []


class _FakeWM:
    def __init__(self, path, **kw):
        wm_calls.append((path, kw))


fake_fw.WhisperModel = _FakeWM
sys.modules['faster_whisper'] = fake_fw
try:
    root = Path(tmp)
    local = root / 'models' / 'small'
    local.mkdir(parents=True, exist_ok=True)
    (local / 'config.json').write_text('{}')
    voice._WM_CACHE.clear()
    wm, m = voice._model(_Cfg(root))
    assert m == 'small'
    assert wm_calls[-1][0] == str(local), wm_calls
    assert 'download_root' not in wm_calls[-1][1], wm_calls
    # без локального каталога — прежний путь с download_root
    voice._WM_CACHE.clear()
    wm_calls.clear()
    other = root / 'other'
    wm, m = voice._model(_Cfg(other))
    assert wm_calls[-1][0] == 'small', wm_calls
    assert wm_calls[-1][1].get('download_root') == str(other / 'models'), \
        wm_calls
finally:
    voice._WM_CACHE.clear()
    if orig_fw is not None:
        sys.modules['faster_whisper'] = orig_fw
    else:
        sys.modules.pop('faster_whisper', None)

print('п131 OK: собственный загрузчик voice-модели — чанки Range '
      '(дозакачка), таймаут/повторы с backoff, пустой чанк, sha256 '
      '(несовпадение — файл удалён), игнор Range сервером, белый '
      'список файлов, идемпотентный setup с маркером, _model '
      'приоритизирует <models>/<m>/')
print('ВСЕ ПРОВЕРКИ ПРОШЛИ')

# -*- coding: utf-8 -*-
"""Юнит-тесты выбора устройства разбора голоса (п212): ключ
voice_regognition_device — GPU/GPUX/CPU/CPUX (регистр не важен,
X — номер устройства); устройства нет в системе — запуск на том,
что есть; не задан/не распознан — CPU (дефолт — прежнее поведение);
сбой CUDA «в бою» при живом устройстве — один повтор на CPU
(решения владельца 2027-01-02).

Движок/модель/аудио — стабы: сети нет, faster-whisper не зовётся
(фейковый модуль в sys.modules). Запуск: python test_voice_device.py
(cwd не важен).
"""
import os
import sys
import tempfile
from pathlib import Path

os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import voice
from tg_cli import secrets_store
from tg_cli.config import Config


class _Cfg:
    """Минимальный конфиг: путь к файлу + данные."""

    def __init__(self, root):
        self.path = str(Path(root) / 'config.jsonc')
        self.data = {}


# 1. Парсер значения: регистр не важен, X — номер устройства
assert voice._parse_device_spec('GPU') == ('gpu', None)
assert voice._parse_device_spec('gpu0') == ('gpu', 0)
assert voice._parse_device_spec('Gpu2') == ('gpu', 2)
assert voice._parse_device_spec(' CPU1 ') == ('cpu', 1)
assert voice._parse_device_spec('cpu') == ('cpu', None)
assert voice._parse_device_spec('xpu0') is None
assert voice._parse_device_spec('gpu-1') is None
assert voice._parse_device_spec('gpu1x') is None
assert voice._parse_device_spec('') is None
assert voice._parse_device_spec(None) is None

# 2. Резолвинг устройства: правило «нет устройства — то, что есть»
def _resolve(cfg_data, cuda_count):
    orig = voice._cuda_device_count
    voice._cuda_device_count = lambda: cuda_count
    try:
        with tempfile.TemporaryDirectory(prefix='tgcli_vdev_') as tmp:
            cfg = _Cfg(tmp)
            cfg.data.update(cfg_data)
            return voice._resolve_device(cfg, announce=False)
    finally:
        voice._cuda_device_count = orig


assert _resolve({}, 2) == ('cpu', None, 'int8')          # ключ не задан
assert _resolve({'voice_regognition_device': ''}, 2) == ('cpu', None, 'int8')
assert _resolve({'voice_regognition_device': 'GPU'}, 2) == ('cuda', 0, 'float16')
assert _resolve({'voice_regognition_device': 'gpu1'}, 2) == ('cuda', 1, 'float16')
assert _resolve({'voice_regognition_device': 'GPU1'}, 1) == ('cuda', 0, 'float16')
assert _resolve({'voice_regognition_device': 'GPU'}, 0) == ('cpu', None, 'int8')
assert _resolve({'voice_regognition_device': 'CPU'}, 2) == ('cpu', None, 'int8')
assert _resolve({'voice_regognition_device': 'CPU2'}, 0) == ('cpu', None, 'int8')
assert _resolve({'voice_regognition_device': 'xpu'}, 2) == ('cpu', None, 'int8')

# 3. Ключ живёт в схеме Config (load/save roundtrip — как п137)
with tempfile.TemporaryDirectory(prefix='tgcli_vdevcfg_') as tmp:
    cfg0 = Config(path=str(Path(tmp) / 'нет.jsonc'),
                  secrets=secrets_store.MemoryStore())
    assert 'voice_regognition_device' in cfg0.data
    assert cfg0.data['voice_regognition_device'] is None
    p = Path(tmp) / 'config.jsonc'
    p.write_text('{\n  "voice_regognition_device": "GPU0"\n}\n',
                 encoding='utf-8')
    cfg = Config(path=str(p), secrets=secrets_store.MemoryStore())
    assert cfg.data.get('voice_regognition_device') == 'GPU0'

# 4. _load/_model: kwargs WhisperModel по устройству; ключ кэша —
#    (модель, устройство, индекс) (фейковый faster_whisper)
class _FakeFW:
    def __init__(self):
        self.calls = []

    def WhisperModel(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return object()


fake_fw = _FakeFW()
orig_fw = sys.modules.get('faster_whisper')
orig_cuda = voice._cuda_device_count
sys.modules['faster_whisper'] = fake_fw
voice._cuda_device_count = lambda: 2
try:
    with tempfile.TemporaryDirectory(prefix='tgcli_vload_') as tmp:
        cfg = _Cfg(tmp)
        cfg.data['voice_regognition_device'] = 'GPU1'
        voice._WM_CACHE.clear()
        voice._model(cfg)                    # модели нет локально — путь HF
        args, kwargs = fake_fw.calls[-1]
        assert args == ('small',), args
        assert kwargs == {'device': 'cuda', 'device_index': 1,
                          'compute_type': 'float16',
                          'download_root': str(Path(tmp) / 'models')}, kwargs
        n = len(fake_fw.calls)
        voice._model(cfg)                    # кэш — повторной загрузки нет
        assert len(fake_fw.calls) == n, fake_fw.calls
        voice._WM_CACHE.clear()
        (Path(tmp) / 'models' / 'small').mkdir(parents=True)
        (Path(tmp) / 'models' / 'small' / 'config.json').write_text('{}')
        voice._model(cfg)                    # локальная модель — без download_root
        args, kwargs = fake_fw.calls[-1]
        assert args == (str(Path(tmp) / 'models' / 'small'),), args
        assert 'download_root' not in kwargs, kwargs
finally:
    voice._WM_CACHE.clear()
    voice._cuda_device_count = orig_cuda
    if orig_fw is not None:
        sys.modules['faster_whisper'] = orig_fw
    else:
        sys.modules.pop('faster_whisper', None)

# 5. Сбой CUDA «в бою» (решение 2): падение загрузки или транскрипции —
#    один повтор на CPU; CPU-конфиг — повтор не делается (VoiceError)
class _Seg:
    def __init__(self, text):
        self.text = text


class _Info:
    language = 'ru'


class _BadWM:
    def transcribe(self, audio, **kw):
        raise RuntimeError('CUDA failure')


class _GoodWM:
    def transcribe(self, audio, **kw):
        return ([_Seg('ок')], _Info())


def _scenario(device_value, load_fails):
    """(результат или VoiceError, вызовы _load): device_value — значение
    ключа в конфиге (None — ключ не задан); load_fails — _model падает
    на загрузке (иначе падает транскрипция _BadWM)."""
    load_calls = []

    def _fake_load(cfg, model, device, index, compute):
        load_calls.append((device, index, compute))
        return _GoodWM()

    def _model_stub(c, m=None):
        if load_fails:
            raise RuntimeError('CUDA initialization failure')
        return (_BadWM(), m or voice.DEFAULT_MODEL)

    orig = (voice.engine_installed, voice.model_installed, voice._model,
            voice._decode_audio, voice._load, voice._cuda_device_count)
    voice.engine_installed = lambda: True
    voice.model_installed = lambda c, m=None: True
    voice._decode_audio = lambda path: None
    voice._cuda_device_count = lambda: 2
    voice._model = _model_stub
    voice._load = _fake_load
    voice._WM_CACHE.clear()
    try:
        with tempfile.TemporaryDirectory(prefix='tgcli_vfb_') as tmp:
            cfg = _Cfg(tmp)
            if device_value is not None:
                cfg.data['voice_regognition_device'] = device_value
            p = Path(tmp) / 'a.oga'
            p.write_bytes(b'fake')
            try:
                return voice.transcribe(cfg, p), load_calls
            except voice.VoiceError as exc:
                return exc, load_calls
    finally:
        (voice.engine_installed, voice.model_installed, voice._model,
         voice._decode_audio, voice._load,
         voice._cuda_device_count) = orig
        voice._WM_CACHE.clear()


res, calls = _scenario('GPU0', True)          # сбой загрузки — повтор
assert isinstance(res, dict) and res['text'] == 'ок', res
assert res['model'] == 'small' and res['language'] == 'ru', res
assert calls == [('cpu', None, 'int8')], calls

res, calls = _scenario('GPU0', False)         # сбой транскрипции — повтор
assert isinstance(res, dict) and res['text'] == 'ок', res
assert calls == [('cpu', None, 'int8')], calls

exc, calls = _scenario('CPU', False)          # CPU — повтор не нужен
assert isinstance(exc, voice.VoiceError) and calls == [], (exc, calls)

exc, calls = _scenario(None, False)           # ключ не задан — CPU
assert isinstance(exc, voice.VoiceError) and calls == [], (exc, calls)

print('п212 OK: voice_regognition_device — разбор GPU/GPUX/CPU/CPUX '
      '(регистр не важен), устройства нет — то, что есть (GPU без '
      'индекса/вне диапазона — GPU 0, CUDA нет — CPU), не задан/'
      'не распознан — CPU; ключ в схеме Config (load roundtrip); '
      'kwargs WhisperModel и ключ кэша по устройству; сбой CUDA '
      '«в бою» — один повтор на CPU')
print('ВСЕ ПРОВЕРКИ ПРОШЛИ')
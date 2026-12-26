# -*- coding: utf-8 -*-
"""Юнит-тесты явного языка распознавания речи (п133) и чтения
voice-ключей через настоящий Config (п137).

Живой кейс владельца (2026-12-26): короткая русская фраза — small
распознал её как польскую («Testowe Sąsienie»): wm.transcribe
вызывался без языка, модель угадывает его сама. п133: язык — явный,
voice_language из конфига (по умолчанию 'ru'); пустая строка —
авто-определение (старое поведение). Движок/модель/аудио — стабы:
сети нет, faster-whisper не зовётся.
п137: voice_model/voice_language добавлены в схему дефолтов Config —
раньше load() отбрасывал их из файла как «неизвестные ключи» и
конфиг-значения до voice.py не доходили (секция 6 — через реальный
Config.load/save, не через стаб).

Запуск: python test_voice_language.py (cwd не важен).
"""
import os
import sys
import tempfile
from pathlib import Path

os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import voice
from tg_cli import config as config_mod  # noqa: E402
from tg_cli import secrets_store  # noqa: E402
from tg_cli.config import Config  # noqa: E402


class _Cfg:
    """Минимальный конфиг: путь к файлу + данные."""

    def __init__(self, root):
        self.path = str(Path(root) / 'config.jsonc')
        self.data = {}


class _Seg:
    def __init__(self, text):
        self.text = text


class _Info:
    def __init__(self, language):
        self.language = language


class _FakeWM:
    """Стаб движка: ловит kwargs вызова transcribe."""

    def __init__(self):
        self.calls = []

    def transcribe(self, audio, **kw):
        self.calls.append(kw)
        return ([_Seg('ок')], _Info(kw.get('language')))


def _run(data):
    """transcribe со стабами (движок/модель/аудио) → (результат, вызовы)."""
    with tempfile.TemporaryDirectory(prefix='tgcli_vlang_') as tmp:
        cfg = _Cfg(tmp)
        cfg.data.update(data)
        p = Path(tmp) / 'a.oga'
        p.write_bytes(b'fake')
        wm = _FakeWM()
        orig = (voice.engine_installed, voice.model_installed,
                voice._model, voice._decode_audio)
        voice.engine_installed = lambda: True
        voice.model_installed = lambda c, m=None: True
        voice._model = lambda c, m=None: (
            wm, m or str(c.data.get('voice_model') or voice.DEFAULT_MODEL))
        voice._decode_audio = lambda path: None
        try:
            res = voice.transcribe(cfg, p)
        finally:
            (voice.engine_installed, voice.model_installed,
             voice._model, voice._decode_audio) = orig
        return res, wm.calls


# 1. Не задан — дефолт кода 'ru' (явное указание по умолчанию)
res, calls = _run({})
assert len(calls) == 1 and calls[0].get('language') == 'ru', calls
assert res['language'] == 'ru' and res['text'] == 'ок', res
assert res['model'] == voice.DEFAULT_MODEL, res

# 2. Задан другой язык — проходите как есть
res, calls = _run({'voice_language': 'en'})
assert calls[0].get('language') == 'en', calls
assert res['language'] == 'en', res

# 3. Пустая строка — авто-определение (language=None, старое поведение)
res, calls = _run({'voice_language': ''})
assert calls[0].get('language') is None, calls
assert 'language' in calls[0], calls    # ключ передаётся явно
assert res['language'] is None, res

# 4. Нормализация: пробелы/регистр
res, calls = _run({'voice_language': ' RU '})
assert calls[0].get('language') == 'ru', calls

# 5. Только пробелы — то же, что пусто (авто-определение)
res, calls = _run({'voice_language': '   '})
assert calls[0].get('language') is None, calls

# 6. п137: настоящие ключи voice_model/voice_language доходят до
#    voice.py через реальный Config.load() — раньше schema-фильтр
#    ('ключи вне схемы отбрасываются') молча выбрасывал их из файла
with tempfile.TemporaryDirectory(prefix='tgcli_vcfg_') as tmp:
    # 6a. ключи в схеме по умолчанию — None (файла нет)
    cfg0 = Config(path=str(Path(tmp) / 'нет.jsonc'),
                  secrets=secrets_store.MemoryStore())
    assert 'voice_model' in cfg0.data and \
        cfg0.data['voice_model'] is None, cfg0.data.get('voice_model')
    assert 'voice_language' in cfg0.data and \
        cfg0.data['voice_language'] is None, cfg0.data.get('voice_language')
    # 6b. файл → данные: значения из JSONC переживают load()
    p = Path(tmp) / 'config.jsonc'
    p.write_text('{\n  // модель и язык (п137)\n'
                 '  "voice_model": "medium",\n'
                 '  "voice_language": "en",\n'
                 '  "tts_voice": null\n'
                 '}\n', encoding='utf-8')
    cfg = Config(path=str(p), secrets=secrets_store.MemoryStore())
    assert cfg.data.get('voice_model') == 'medium', \
        cfg.data.get('voice_model')
    assert cfg.data.get('voice_language') == 'en', \
        cfg.data.get('voice_language')
    # 6c. roundtrip save → load: хирургическая запись значения бережёт
    cfg.data['voice_model'] = 'large-v3-turbo'
    cfg.save()
    cfg2 = Config(path=str(p), secrets=secrets_store.MemoryStore())
    assert cfg2.data.get('voice_model') == 'large-v3-turbo', \
        cfg2.data.get('voice_model')
    assert cfg2.data.get('voice_language') == 'en', \
        cfg2.data.get('voice_language')
    # 6d. значение доходит до transcribe (сквозняк: Config → voice.py)
    res, calls = _run({'voice_model': cfg2.data['voice_model'],
                       'voice_language': cfg2.data['voice_language']})
    assert calls[0].get('language') == 'en', calls
    assert res['model'] == 'large-v3-turbo', res

print('п133+п137 OK: язык явный — дефолт ru, конфиг переопределяет, '
      'нормализация strip/lower, пусто/пробелы — авто-определение; '
      'voice-ключи живут в схеме Config (load/save roundtrip)')

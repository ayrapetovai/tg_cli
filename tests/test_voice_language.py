# -*- coding: utf-8 -*-
"""Юнит-тесты явного языка распознавания речи (п133).

Живой кейс владельца (2026-12-26): короткая русская фраза — small
распознал её как польскую («Testowe Sąsienie»): wm.transcribe
вызывался без языка, модель угадывает его сама. п133: язык — явный,
voice_language из конфига (по умолчанию 'ru'); пустая строка —
авто-определение (старое поведение). Движок/модель/аудио — стабы:
сети нет, faster-whisper не зовётся.

Запуск: python test_voice_language.py (cwd не важен).
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import voice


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
        voice._model = lambda c, m=None: (wm, m or voice.DEFAULT_MODEL)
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

print('п133 OK: язык явный — дефолт ru, конфиг переопределяет, '
      'нормализация strip/lower, пусто/пробелы — авто-определение')

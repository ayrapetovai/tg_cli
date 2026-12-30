# -*- coding: utf-8 -*-
"""Юнит-тесты _send_media_kind (п176: agent send-file --type —
новые типы медиа из п175; решение владельца 2026-12-30, вариант A;
п177: --type audio → честный kind audio/sendAudio).

Проверяет маппинг субкоманда/--type → kind send_media:
существующие (photo/voice/sticker/document; п177: audio →
audio — музыкальный трек, голосовые доступны через send-voice),
п176 (video/animation/video_note — kind совпадает со значением
--type); неизвестный тип — CommandError с полным списком;
стикер — проверка источника (локальный файл; эмодзи — отказ;
user-режим — только файл).

Запуск: python test_send_media_kind.py (cwd не важен).
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.commands_agent_send import CommandError, _send_media_kind

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# 1. Существующие маппинги — не изменились
check('send-photo → photo',
      _send_media_kind('send-photo', 'x.jpg', False, None) == 'photo')
check('send-voice → voice',
      _send_media_kind('send-voice', 'x.ogg', False, None) == 'voice')

# стикер: локальный файл — ок (оба режима); эмодзи — отказ;
# user-режим без файла — отказ
TMP = tempfile.mkdtemp(prefix='tgcli_smk_')
WEBP = os.path.join(TMP, 's.webp')
Path(WEBP).write_bytes(b'RIFFdemo')
check('send-sticker: локальный файл → sticker',
      _send_media_kind('send-sticker', WEBP, False, None) == 'sticker')
try:
    _send_media_kind('send-sticker', '\U0001F600', False, None)
    check('send-sticker: эмодзи — ошибка', False)
except CommandError as e:
    check('send-sticker: эмодзи — ошибка (file_id/путь .webp)',
          'file_id' in str(e) and '.webp' in str(e))
try:
    _send_media_kind('send-sticker', 'CAADAgOD', True, None)
    check('send-sticker: user-режим без файла — ошибка', False)
except CommandError as e:
    check('send-sticker: user-режим без файла — ошибка (путь .webp)',
          '.webp' in str(e))

# 2. send-file: существующие --type
for m in (None, '', 'doc', 'document'):
    check(f'send-file --type {m!r} → document',
          _send_media_kind('send-file', 'x.bin', False, m) == 'document')
check('send-file --type audio → audio (п177: честный sendAudio)',
      _send_media_kind('send-file', 'a.mp3', False, 'audio') == 'audio')

# 3. п176: новые --type — kind совпадает со значением
for m in ('video', 'animation', 'video_note'):
    check(f'send-file --type {m} → {m}',
          _send_media_kind('send-file', f'x.{m}', False, m) == m)

# 4. Неизвестный тип — CommandError с полным списком доступных
try:
    _send_media_kind('send-file', 'x', False, 'gif')
    check('send-file --type bogus — ошибка', False)
except CommandError as e:
    check('send-file --type bogus — ошибка со списком',
          'doc, audio, video, animation, video_note' in str(e))

shutil.rmtree(TMP, ignore_errors=True)

print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}: {FAILED}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ ({TOTAL})')
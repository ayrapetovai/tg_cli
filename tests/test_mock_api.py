# -*- coding: utf-8 -*-
"""Юнит-тесты MockApi (демо-режим): хвост п55.6 — шумный отказ.

Решение владельца 2026-12-26: неизвестный метод _fake — ошибка
(опечатка сценария или метод Bot API без демо-покрытия), а не
молчаливый «успех» True. Методы обёрток TelegramApi покрыты явно:
в т.ч. editMessageCaption, editMessageReplyMarkup, copyMessage,
unpinAllChatMessages — ранее проваливавшихся в хвостовой return True.

Запуск: python test_mock_api.py (cwd не важен).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.api import MockApi, TelegramError

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


api = MockApi()

# 1. Покрытые методы — правдоподобные данные (демо живое)
r = api.call('sendMessage', chat_id=111111111, text='привет')
check('sendMessage: dict с message_id и text',
      isinstance(r, dict) and r.get('text') == 'привет'
      and isinstance(r.get('message_id'), int))
r = api.call('getMe')
check('getMe: dict', isinstance(r, dict) and r.get('is_bot') is True)
r = api.call('editMessageCaption', chat_id=111111111, message_id=1,
             caption='подпись')
check('editMessageCaption: dict с caption (был провал в хвост True)',
      isinstance(r, dict) and r.get('caption') == 'подпись')
r = api.call('editMessageReplyMarkup', chat_id=111111111, message_id=1,
             reply_markup='{}')
check('editMessageReplyMarkup: dict (был провал в хвост True)',
      isinstance(r, dict) and 'message_id' in r)
r = api.call('copyMessage', from_chat_id=111111111, chat_id=222,
             message_id=1)
check('copyMessage: dict с message_id (был провал в хвост True)',
      isinstance(r, dict) and isinstance(r.get('message_id'), int))
r = api.call('unpinAllChatMessages', chat_id=111111111)
check('unpinAllChatMessages: True (в явном списке)', r is True)

# 1b. п175: видео/аудио/анимация/видеокружок — демо-покрытие
for m, field in (('sendVideo', 'video'), ('sendAudio', 'audio'),
                 ('sendAnimation', 'animation'),
                 ('sendVideoNote', 'video_note')):
    r = api.call(m, chat_id=222222222, **{field: 'DEMOFILE'})
    check(f'{m}: dict с message_id и полем {field}',
          isinstance(r, dict) and isinstance(r.get('message_id'), int)
          and field in r)
check('sendVideoNote: без caption (Bot API sendVideoNote)',
      'caption' not in api.call('sendVideoNote', chat_id=1,
                                video_note='X'))
check('sendVideo: caption присутствует',
      api.call('sendVideo', chat_id=1, video='X',
               caption='подп').get('caption') == 'подп')

# 2. Шумный отказ: неизвестный метод — TelegramError с именем метода
#    (п175: sendVideo покрыт демо — из списка убран)
for bad in ('getChatMember', 'опечатка-метода'):
    try:
        api.call(bad, chat_id=1)
        check(f'неизвестный метод {bad}: отказ', False)
    except TelegramError as e:
        check(f'неизвестный метод {bad}: TelegramError с именем',
              bad in str(e))

# 3. getFile-путь (download_file/fetch_file) — не сломан шумным отказом
r = api.call('getFile', file_id='x')
check('getFile: dict (download_file/fetch_file живут)',
      isinstance(r, dict) and r.get('file_id') == 'x')

print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}: {FAILED}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ ({TOTAL})')

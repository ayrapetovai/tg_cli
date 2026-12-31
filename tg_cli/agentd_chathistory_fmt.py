"""Формат выдачи chat_history для модели (п82.1, вынесено из
agentd.py 2026-12-21).

HARNESS.md «Персистентная история чата»: кап текста записи,
подсказка пустой выдачи, метки типов медиа и значимых полей
regex-поиска; форматтеры записей. Реэкспорт из agentd.py сохранён.
"""

import re
import time

from . import chathistory


# ---- chat_history: формат выдачи (HARNESS.md «Персистентная
# история чата», решение владельца 2026-12-19) ----------------------------------

# Кап текста записи в выдаче поиска (символы; с маркером усечения)
CHATHISTORY_TEXT_CAP = 1000

# Подсказка при пустой выдаче с явным chat: модель якорится на чат
# прошлого хода и уверенно отвечает не туда (инцидент 2026-12-20:
# «в каком чате это сообщение» → ответ про группу). Решение
# владельца 2026-12-20: поиск по всем чатам — стор локальный
# (chat_history.db), сетевых запросов не добавляет.
CHATHISTORY_NO_MATCH_HINT = ('Попробуй поиск без chat (по всем чатам) — '
                             'сообщение может быть в другом чате.')

# Метки типов медиа (для записей без текста/транскрипта)
_CHATHISTORY_MEDIA_LABELS = {
    'photo': 'фото', 'document': 'документ', 'video': 'видео',
    'video_note': 'видеосообщение', 'voice': 'голосовое сообщение',
    'audio': 'аудио', 'animation': 'анимация', 'sticker': 'стикер',
    'poll': 'опрос',
}

# Значения фильтра media поиска истории (LLM-ревью 2026-12-20):
# типы записей + 'any' (любое медиа). Валидация — на вызывающем
# (конвенция: ясный отказ, а не тихий игнор).
CHAT_HISTORY_MEDIA_TYPES = tuple(_CHATHISTORY_MEDIA_LABELS) + ('any',)

# Метки значимых полей записи в выдаче regex-поиска (LLM-ревью
# #1082: помечать, какое поле сматчилось, — иначе тихий матч по
# автору/цитате был бы unexpected). Порядок — как chathistory.
# REGEX_FIELDS.
_REGEX_FIELD_LABELS = {
    'text': 'текст', 'transcript': 'транскрипт',
    'reply_text': 'цитата', 'author': 'автор',
}


def _regex_matched_fields(rec, pattern):
    """Какие значимые поля записи сматчил regex (для метки в выдаче
    тула). Возврат: список меток (_REGEX_FIELD_LABELS); битый
    record/паттерн — []."""
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error:
        return []
    out = []
    for key in chathistory.REGEX_FIELDS:
        value = rec.get(key)
        if isinstance(value, str) and rx.search(value):
            out.append(_REGEX_FIELD_LABELS.get(key, key))
    return out


def _fmt_unix(ts):
    """Unix-время → человекочитаемый «YYYY-MM-DD HH:MM» (местное);
    None/0/мусор — «—»."""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return '—'
    if ts <= 0:
        return '—'
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))


def _chathistory_text(rec):
    """Отображаемый текст записи истории: текст сообщения, иначе
    транскрипт голосового, иначе метка медиа; кап
    CHATHISTORY_TEXT_CAP символов (с маркером усечения). п119:
    нажатие кнопки (type=callback) — метка «[нажатие кнопки «N» на
    сообщении #M]» вместо дубля текста сообщения-контекста."""
    rec = rec if isinstance(rec, dict) else {}
    if rec.get('type') == 'callback':
        data = str(rec.get('data') or '').strip()
        mid = rec.get('message_id')
        if mid is not None:
            return (f'[нажатие кнопки «{data}» на сообщении #{mid}]'
                    if data else
                    f'[нажатие кнопки на сообщении #{mid}]')
        return '[нажатие кнопки]'
    text = str(rec.get('text') or '').strip()
    if not text:
        text = str(rec.get('transcript') or '').strip()
    if not text:
        media = rec.get('media')
        if media:
            label = _CHATHISTORY_MEDIA_LABELS.get(media, str(media))
            name = str(rec.get('file_name') or '').strip()
            text = f'[{label}: {name}]' if name else f'[{label}]'
    if len(text) > CHATHISTORY_TEXT_CAP:
        text = text[:CHATHISTORY_TEXT_CAP] + '…'
    return text

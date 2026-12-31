# -*- coding: utf-8 -*-
"""Форматтеры хода харнеса (п168, C0302): маркеры и метки сообщения
для модели — чистые функции от записи d (перенос дословный из
agentd_harness_turn.py; модуль перешагнул 1000 строк после п168 —
разделение по прецеденту п152). Вызовы — из HarnessTurnMixin."""


def forward_marker(update):
    """Маркер пересылки для модели (запрос владельца 2026-12-22):
    «[переслано: ...]». С источником — «[переслано: оригинал —
    чат C, сообщение #M, от <имя>]» (forward_chat/forward_mid — из
    Bot API для каналов, из зеркала для личного чата — фикс
    v1.48.180; автор — решение владельца 2026-12-22: из записи
    зеркала, автор ОРИГИНАЛА); без источника — честное
    «[переслано: источник оригинала не определён]» — модель не
    спутает копию с оригиналом."""
    if not update.get('forwarded'):
        return ''
    if (update.get('forward_chat') is not None
            and update.get('forward_mid') is not None):
        src = (f'[переслано: оригинал — чат {update["forward_chat"]}, '
               f'сообщение #{update["forward_mid"]}')
        author = update.get('forward_author')
        if author:
            src += f', от {author}'
        return src + '] '
    return '[переслано: источник оригинала не определён] '


def author_tag(update):
    """Автор в маркере сообщения (п101, слой идентичности —
    решение владельца 2026-12-22): в ГРУППОВЫХ чатах модель
    должна видеть, чьи слова — команды даёт только владелец
    (пометка «владелец»; авторитет — в правиле промпта).
    Личный чат — '' (один участник: метка была бы шумом).
    author_id — из Telegram (подделать нельзя); имя —
    отображаемое имя записи (_agent_msg); когда имя совпало с
    id (фолбэк _agent_msg) — только id без кавычек."""
    if update.get('chat_type') not in ('group', 'supergroup'):
        return ''
    aid = update.get('author_id')
    aid_s = str(aid) if aid is not None else None
    name = update.get('author')
    owner = ', владелец' if update.get('admin') else ''
    if aid_s and name and name != aid_s:
        return f' — автор «{name}» ({aid_s}{owner})'
    if aid_s:
        return f' — автор {aid_s}{owner}'
    if name:
        return f' — автор «{name}»'
    return ' — автор неизвестен'


def media_label(update):
    """Метка медиа без текста («[видео: IMG_1885.mp4]») — для
    пересланных медиа-сообщений: модель должна видеть, что за
    сообщение (запрос владельца 2026-12-22); п168 — метка также
    для текстовых сообщений с не-картинковым вложением (тул
    download). Ключи — как в записи (Bot API); метки русские
    (как _REPLY_TYPE_LABELS, п63); неизвестный тип — сырое
    значение."""
    media = update.get('media')
    if not media:
        return ''
    labels = {'photo': 'изображение', 'document': 'документ',
              'video_note': 'видеосообщение',
              'voice': 'голосовое сообщение', 'audio': 'аудио',
              'animation': 'анимация', 'video': 'видео',
              'sticker': 'стикер'}
    label = labels.get(media, media)
    name = update.get('file_name')
    return f'[{label}: {name}]' if name else f'[{label}]'


def reaction_text(update):
    """п110 (решение владельца 2026-12-25): реакция — строка для
    модели (кто на какое сообщение какую реакцию поставил);
    перенос дословный из _harness_input_text."""
    mid = update.get('message_id')
    who = update.get('author')
    aid = update.get('author_id')
    if who and aid:
        who_s = f'«{who}» ({aid})'
    elif who:
        who_s = f'«{who}»'
    elif aid:
        who_s = str(aid)
    else:
        who_s = '?'
    head = f'[сообщение #{mid}: ' if mid is not None else '['
    emo = (update.get('reaction') or '').strip()
    if emo:
        return f'{head}реакция от {who_s} — {emo}]'
    return f'{head}{who_s} убрал реакцию]'

"""Зеркало исходящих бота демона в raw_ring (п190).

Вызов — из _log_sent (agentd_interaction), паттерн общего хелпера
с демоном аргументом (_harness_offer_common, agentd_util): Bot API
НЕ возвращает боту его собственные сообщения — в getUpdates их нет,
поэтому без этой записи лента REPL в bot-режиме никогда не показала
бы ответ бота (находка владельца 2026-12-30; решение п190:
зеркалить исходящие бота с явной меткой «Бот:»). Запись отправки
rec (_log_sent: chat_id/message_id/date/origin/account) — источник
полей синтетики; текст — полный, не усечённый SENT_TEXT_CAP.
account='user' НЕ зеркалируется (user-зона — своё зеркало, п186).
update_id — синтетика (BOT_MIRROR_ID_BASE + счётчик процесса): без
коллизий с настоящими update_id; приёмник REPL курсор по синтетике
не двигает (commands_chatting)."""

import time
from itertools import count

from .agentd_util import BOT_MIRROR_ID_BASE

# Счётчик синтетических update_id: монотонен в пределах процесса
# (демон — один процесс; кольцо и счётчик живут и умирают вместе)
_MIRROR_SEQ = count(1)


def mirror_bot_out(daemon, rec, full, *, extra=None):
    """Исходящее бота → синтетический апдейт в raw_ring демона
    (форма — апдейт Bot API: out: True + маркер bot_send — метка
    «Бот:» в ленте; origin='edit' — edited_message; медиа — маркер
    типа + caption; reply_to — reply_to_message). account='user' —
    пропуск; голый демон тестов (без кольца/cond) — пропуск."""
    if rec.get('account') == 'user':
        return
    counters = getattr(daemon, '_counters', None)
    cond = getattr(daemon, 'cond', None)
    if counters is None or cond is None:
        return
    full = str(full or '')
    msg = {'message_id': rec.get('message_id'),
           'date': rec.get('date') or int(time.time()),
           'out': True, 'bot_send': True,
           'chat': {'id': rec.get('chat_id')}}
    media = extra.media if extra else None
    if media == 'photo':
        msg['photo'] = [{'file_id': None}]
        if full:
            msg['caption'] = full
    elif media:
        msg[media] = {}
        if full:
            msg['caption'] = full
    else:
        msg['text'] = full
    if extra is not None and extra.reply_to is not None:
        msg['reply_to_message'] = {'message_id': extra.reply_to}
    me = getattr(getattr(daemon, '_core', None), '_bot_me', None) or {}
    if me.get('id') is not None:
        msg['from'] = {'id': me['id'], 'is_bot': True,
                       'first_name': me.get('first_name') or ''}
    with daemon.lock:
        counters.raw_ring.append(
            {'update_id': BOT_MIRROR_ID_BASE + next(_MIRROR_SEQ),
             'date': msg['date'],
             'edited_message' if rec.get('origin') == 'edit'
             else 'message': msg})
        cond.notify_all()   # разбудить long-pull REPL (п185.5)

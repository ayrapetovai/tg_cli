"""Дренаж очереди user-апдейтов (п200, C0302 — перенос дословный из
agentd.py; демон аргументом — паттерн п190 (mirror_bot_out)).

Три хелпера витка дренажа (_user_drain_once остаётся в agentd.py —
тесты зовут его методом): служебные события → журнал, зеркало
user-чатов в историю, метки удалений (п174). _drain_mirror_items/
_drain_deletions имеют тонкие обёртки-методы в AgentDaemon (тесты
зовут через d); _drain_log_actions вызывается только из
_user_drain_once — обёртка не нужна."""

from .agentd_updates import _agent_msg, _chat_action_log
from .user_api import SAVED_MESSAGES_CHAT_ID


def drain_log_actions(demon, items):
    """п102 (решение владельца 2026-12-25): служебные события
    (ChatAction — участник пришёл/вышел/исключён, чат создан) →
    журнал, НЕЗАВИСИМО от chat_history: в историю служебные не
    пишем (решение владельца), но журнал пишется и при выключен
    зеркале. Свой аккаунт покинул чат — WARNING (владелец должен
    узнать, почему чат молчит). Перенос дословный из
    _user_drain_once."""
    for raw in items:
        if isinstance(raw, dict) and raw.get('chat_action') is not None:
            with demon.lock:
                uid = (getattr(demon._user, '_user_info', None)
                       or {}).get('id')
            rec = _chat_action_log(raw['chat_action'], uid)
            if rec is not None:
                if rec[0] == 'warning':
                    demon.log.warning(rec[1])
                else:
                    demon.log.info(rec[1])


def drain_mirror_items(demon, items, ch):
    """Зеркало user-чатов в историю (ch) — перенос дословный из
    _user_drain_once. Гейт (_chathistory + mirror-флаг) — у
    вызывающей стороны."""
    with demon.lock:
        uid = (getattr(demon._user, '_user_info', None)
               or {}).get('id')
    for raw in items:
        if not isinstance(raw, dict):
            continue
        if 'chat_action' in raw:
            continue   # п102: служебное — только журнал
        try:
            update = _agent_msg(raw, allow_out=True)
        except Exception:
            continue
        if update is None or update.get('ttl'):
            continue
        # п171: self-peer (id чата == id владельца) — «Избранное»
        # (Saved Messages): под синтетическим SAVED_MESSAGES_CHAT_ID,
        # чтобы зеркало не сливалось с личным чатом бота с
        # владельцем (тот же числовой id). До подстановки —
        # дедуп-проверка ниже должна видеть тот же ключ, что и
        # запись, поэтому замена до has().
        if (uid is not None
                and str(update.get('chat_id')) == str(uid)):
            update['chat_id'] = str(SAVED_MESSAGES_CHAT_ID)
        # исходящее (телефон владельца): отправка самого
        # демона уже записана (_chathistory_record_out) —
        # зеркальная запись того же сообщения была бы
        # дублем; правки пишем всегда (аудит, как у входящих)
        if (update.get('out') and not update.get('edited')
                and ch.has(update.get('chat_id'),
                           update.get('message_id'))):
            continue
        update['account'] = 'user'
        ch.record(update)


def drain_deletions(demon, items, ch):
    """п174 (решение владельца 2026-12-30): события удаления из
    аккаунт-клиента (Telethon MessageDeleted → 'message_deleted'
    в очереди) → метка deleted_at в записях истории (mark_deleted
    — запись ФИЗИЧЕСКИ не удаляется). Источник — только аккаунт:
    Bot API событий об удалениях чужих сообщений не даёт
    (сверено с чейнджлогом). chat_id события — peer в контуре
    аккаунта; self-peer (id == id аккаунта) разворачивается в
    SAVED_MESSAGES_CHAT_ID ('0') — та же подстановка, что у
    зеркала (drain_mirror_items, п171). Метка по
    (chat_id, message_id): в группах id общие для контуров —
    помечаются и зеркальные, и бот-записи; в личке с ботом
    только зеркальная (id-пространства различаются — бот-запись
    того же сообщения не сматчится, ограничение принято).
    Возврат: число помеченных записей."""
    with demon.lock:
        uid = (getattr(demon._user, '_user_info', None)
               or {}).get('id')
    total = 0
    for raw in items:
        if not isinstance(raw, dict):
            continue
        ev = raw.get('message_deleted')
        if not isinstance(ev, dict):
            continue
        cid = ev.get('chat_id')
        mids = ev.get('message_ids') or []
        if cid is None or not mids:
            continue
        cid = (str(SAVED_MESSAGES_CHAT_ID)
               if uid is not None and str(cid) == str(uid)
               else str(cid))
        count = sum(ch.mark_deleted(cid, mid) for mid in mids)
        if count:
            demon.log.info('удаление: история — помечено записей: '
                           '%s (чат=%s)', count, cid)
        total += count
    return total

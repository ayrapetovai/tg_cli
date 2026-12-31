"""Резолв источника пересылки (п200, C0302 — перенос дословный из
agentd_lifecycle.py; демон аргументом — паттерн п190
(mirror_bot_out)).

Личный чат — локальное зеркало (ноль API: текст+дата в chat_history),
группы/каналы — user-сессия (resolve_forward, MTProto видит полный
заголовок). Метод _resolve_forward_source у LifecycleMixin — тонкая
обёртка (места вызова _process_updates и тесты зовут через self./d29
без изменений); _resolve_forward_private_mirror внешних вызывающих
не имеет — стал модульной функцией."""

from . import chathistory
from .agentd_util import (FORWARD_MIRROR_SEARCH_LIMIT,
                          FORWARD_MIRROR_WINDOW_SEC, _mirror_cands)


def resolve_forward_source(demon, update):
    """Источник пересылки (запрос владельца 2026-12-22; фикс
    v1.48.180 — живой кейс: Bot API нумерует сообщения личного
    чата иначе, чем user-сессия, и поиск по id в личке всегда
    пуст).

    Личный чат — локальное зеркало, ноль API: оригинал ищется в
    chat_history по тексту и дате (resolve_forward_private_mirror);
    заголовок user-сессии для user-пересылок чат/номер оригинала
    не несёт (только автор — схема MessageFwdHeader).

    Группы/каналы — user-сессия (Bot API id == MTProto peer id):
    messageFwdHeader (user_api.resolve_forward; каналы Bot API
    часто отдаёт сразу — forward_origin type=channel, их _agent_msg
    берёт без резолва).

    Итог — в полях записи: forward_chat/forward_mid при успехе;
    forward_source='не определён' при неудаче — честная пометка
    для модели, чтобы она не приняла копию за оригинал.
    Вызывается из _process_updates (главный поток опроса)."""
    if update.get('chat_type') == 'private':
        resolve_forward_private_mirror(demon, update)
        return
    api = demon._user.user_api
    if api is None:
        update['forward_source'] = 'не определён'
        return
    chat_id = update.get('chat_id')
    try:
        res = api.resolve_forward(chat_id, update.get('message_id'))
    except Exception as e:
        demon.log.warning('пересылка: резолв источника не удался '
                          'чат=%s сообщение=%s: %s',
                          update.get('chat_id'), update.get('message_id'), e)
        res = None
    if res is None:
        update['forward_source'] = 'не определён'
        demon.log.info('пересылка: источник не определён чат=%s '
                       'сообщение=%s (запрос не выполнен)',
                       update.get('chat_id'), update.get('message_id'))
        return
    # структура заголовка — в лог (пересылки редки; диагностика
    # маппинга источников — фикс извлечения 2026-12-22)
    demon.log.info('пересылка: заголовок чат=%s сообщение=%s: %s',
                   update.get('chat_id'), update.get('message_id'),
                   res.get('detail'))
    if res.get('chat_id') is not None \
            and res.get('message_id') is not None:
        update['forward_chat'] = res['chat_id']
        update['forward_mid'] = res['message_id']
        demon.log.info('пересылка: источник определён чат=%s '
                       'сообщение=%s — оригинал чат=%s сообщение=%s',
                       update.get('chat_id'), update.get('message_id'),
                       res['chat_id'], res['message_id'])
    else:
        update['forward_source'] = 'не определён'
        demon.log.info('пересылка: источник не определён чат=%s '
                       'сообщение=%s', update.get('chat_id'),
                       update.get('message_id'))


def resolve_forward_private_mirror(demon, update):
    """Оригинал пересылки личного чата — через локальное зеркало
    (ноль API; фикс v1.48.180, решение владельца 2026-12-22).

    Bot API нумерует сообщения личного чата иначе, чем user-сессия
    (живой кейс 2026-12-22: 4 пары одних сообщений #1783 ↔ #183974,
    #1788 ↔ #184011) — поиск в user-сессии по id Bot API всегда
    пуст. Оригинал — в зеркале (chat_history): в записи есть
    forward_date — дата оригинала (проверено на живых тестах:
    Δt=0 сек). Поиск: точное совпадение текста + дата в ±окне сек +
    исключить чат, где пересылка + account='user' (MTProto id —
    реакция идёт через user-сессию) + не удалённое. Медиа без
    текста — совпадение по типу медиа. Строгая уникальность:
    ровно одно совпадение — иначе честная «не определён» (демон не
    угадывает). Успех: forward_chat/forward_mid; автор — из записи
    зеркала (автор ОРИГИНАЛА; Bot API forward_author при hidden_user
    недостоверен — показывал имя переславшего), перезаписывает его."""
    store = getattr(demon._store, '_chathistory', None)
    fdate = update.get('forward_date')
    text = update.get('text')
    media = update.get('media')
    if store is None or fdate is None or (not text and not media):
        update['forward_source'] = 'не определён'
        demon.log.info('пересылка: зеркало — поиск не выполнен '
                       'чат=%s сообщение=%s (нет зеркала/даты/'
                       'контента)', update.get('chat_id'),
                       update.get('message_id'))
        return
    try:
        rows = store.search(
            chathistory.SearchFilter(
                query=text or None,
                since=int(fdate) - FORWARD_MIRROR_WINDOW_SEC,
                until=int(fdate) + FORWARD_MIRROR_WINDOW_SEC),
            limit=FORWARD_MIRROR_SEARCH_LIMIT)
    except Exception as e:
        demon.log.warning('пересылка: зеркало — поиск не удался '
                          'чат=%s сообщение=%s: %s',
                          update.get('chat_id'), update.get('message_id'), e)
        rows = None
    cands = _mirror_cands(rows, text, media, update.get('chat_id'))
    if len(cands) != 1:
        update['forward_source'] = 'не определён'
        demon.log.info('пересылка: зеркало — оригинал не найден '
                       'чат=%s сообщение=%s (совпадений=%d)',
                       update.get('chat_id'), update.get('message_id'),
                       len(cands))
        return
    cid, mid, author = cands[0]
    update['forward_chat'] = str(cid)
    update['forward_mid'] = int(mid)
    update['forward_author'] = author or None
    demon.log.info('пересылка: зеркало — оригинал найден чат=%s '
                   'сообщение=%s автор=%s', cid, mid, author)

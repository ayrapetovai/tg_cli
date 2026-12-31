"""Детали сообщения для /info в режиме chatting (п189).

Вынесено из commands_chatting.py (модуль на потолке C0302): карточка
сообщения из буфера сессии — заголовок (id, автор, время), ответ
(текст цитируемого — из апдейта либо из буфера, решение 2),
пересылка, реакции (снимок при приёме — решение владельца), правка,
просмотры/счётчик пересылок, via-бот, закреп, вложение, текст.
Источник — ТОЛЬКО буфер текущей сессии: запросов к Telegram/демону
нет (решение владельца п189: сообщение есть в чате — запросы не
нужны; API сообщение по id не отдаёт: Bot API не умеет, user-кольцо
— только события сессии).

Нормализация полей — из апдейта в стиле Bot API и user-стиля
message_to_dict (п189: user-путь дополнен edit_date/views/forwards/
pinned/via_bot/reactions/forward_* — см. user_api_base)."""

import time

from .commands_common import CommandError, _int_arg, _sender_name


def _buf_info(msg):
    """п189: детали сообщения для /info — нормализация апдейта (Bot
    API и user-стиль message_to_dict в одном виде): ответ (id + текст
    цитируемого, если принёс апдейт), пересылка (автор + дата),
    реакции (снимок при приёме), правка, просмотры, счётчик
    пересылок, via-бот, закреп. Пустой словарь — деталей нет (обычное
    текстовое сообщение)."""
    info = {}
    rt = msg.get('reply_to_message') or {}
    rid = rt.get('message_id')
    if rid:
        info['reply_to'] = int(rid)
        rtxt = rt.get('text') or rt.get('caption')
        if rtxt:
            info['reply_text'] = str(rtxt)[:120]
    fwd_name = msg.get('forward_sender_name')
    fwd_from = msg.get('forward_from') or {}
    if fwd_name:
        info['fwd'] = str(fwd_name)
    elif fwd_from.get('id'):
        info['fwd'] = _sender_name(fwd_from) or f"#{fwd_from['id']}"
    fdate = msg.get('forward_date')
    if fdate:
        info['fwd_date'] = int(fdate)
    rl = []
    for reaction in (msg.get('reactions') or []):
        if isinstance(reaction, dict) and reaction.get('emoji'):
            rl.append({'emoji': str(reaction['emoji']),
                       'count': reaction.get('total_count', reaction.get('count'))})
    if rl:
        info['reactions'] = rl
    for key in ('edit_date', 'views', 'forwards'):
        val = msg.get(key)
        if val:
            info[key] = int(val)
    vb = msg.get('via_bot')
    if isinstance(vb, dict):
        info['via_bot'] = vb.get('id') or vb.get('username')
    if msg.get('pinned'):
        info['pinned'] = True
    return info


def _inchat_info(flow, args, ui):
    """/info <message_id>: карточка сообщения из буфера сессии (п189).

    Источник — ТОЛЬКО буфер текущей сессии: запросов к Telegram/демону
    нет (решение владельца п189). Не в буфере — ошибка с подсказкой."""
    if not args:
        raise CommandError('Использование: /info <message_id>')
    mid = _int_arg(args, 0, 'message_id')
    entry = next((e for e in flow.buf if e.get('mid') == mid), None)
    if entry is None:
        raise CommandError(f'Сообщение #{mid} не в буфере сессии — '
                           'id берите из ленты или /history')
    _inchat_info_card(entry, flow, ui)
    _inchat_info_details(entry, ui)


def _inchat_info_card(entry, flow, ui):
    """п189: заголовок карточки — id, автор/Вы, время; ответ (решение
    2: текст цитируемого — из апдейта либо из буфера по id);
    пересылка (автор + дата); реакции (снимок при приёме — решение
    владельца п189: message_reaction-события отдельно не отслеживаем).
    """
    info = entry.get('info') or {}
    who = ('Вы' if entry.get('out')
           else (entry.get('who') or 'автор неизвестен'))
    head = f'Сообщение #{entry.get("mid")} · {who}'
    ts = entry.get('date')
    if ts:
        head += (' · '
                 + time.strftime('%Y-%m-%d %H:%M:%S',
                                 time.localtime(ts)))
    ui.print(head)
    rid = info.get('reply_to')
    if rid:
        rtxt = info.get('reply_text')
        if rtxt is None:
            src = next((e for e in flow.buf if e.get('mid') == rid), None)
            rtxt = ((src.get('text') or '')[:120]) if src else ''
        ui.print(f'  Ответ: на #{rid}'
                 + (f' — «{rtxt}»' if rtxt else ' (текста нет)'))
    if info.get('fwd'):
        fwd = f'  Пересылка: от {info["fwd"]}'
        fdate = info.get('fwd_date')
        if fdate:
            fwd += (' · '
                    + time.strftime('%Y-%m-%d %H:%M',
                                    time.localtime(fdate)))
        ui.print(fwd)
    rl = info.get('reactions')
    if rl:
        parts = [x['emoji']
                 + (f' ×{x["count"]}' if x.get('count') else '')
                 for x in rl]
        ui.print('  Реакции: ' + ', '.join(parts))


def _inchat_info_details(entry, ui):
    """п189: детали карточки — правка, просмотры/счётчик пересылок,
    via-бот, закреп; вложение (тип + имя файла); текст (обрезка
    200 символов, переводы строк — пробелами)."""
    info = entry.get('info') or {}
    lines = []
    if info.get('edit_date'):
        lines.append('Правка: '
                     + time.strftime('%Y-%m-%d %H:%M:%S',
                                     time.localtime(info['edit_date'])))
    extra = []
    if info.get('views'):
        extra.append(f'просмотров: {info["views"]}')
    if info.get('forwards'):
        extra.append(f'переслано: {info["forwards"]}')
    if info.get('via_bot'):
        extra.append(f'через бота: {info["via_bot"]}')
    if info.get('pinned'):
        extra.append('закреплено')
    if extra:
        lines.append(' · '.join(extra))
    kind = entry.get('kind')
    if kind:
        fname = (entry.get('file') or (None, None))[1]
        label = {'doc': 'документ', 'photo': 'фото'}.get(kind, kind)
        lines.append(f'Вложение: {fname or label}')
    text = entry.get('text')
    if text:
        prev = text if len(text) <= 200 else text[:200] + '…'
        lines.append('Текст: ' + prev.replace('\n', ' '))
    for ln in lines:
        ui.print('  ' + ln)

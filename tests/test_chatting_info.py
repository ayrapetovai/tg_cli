# -*- coding: utf-8 -*-
"""Юнит-тест п189: /info <message_id> — карточка сообщения chatting.

Проверяет: нормализацию деталей буфера (_buf_info: Bot API и
user-стиль message_to_dict — ответ/пересылка/реакции/правка/
просмотры/via-бот/закреп); расширение message_to_dict (user-путь:
edit_date/views/forwards/pinned/via_bot/reactions/forward_*; моки без
полей не ломают — getattr-дефолты); карточку /info (заголовок, ответ
с текстом цитируемого из буфера — решение 2, пересылка, реакции —
снимок при приёме — решение владельца); источник ТОЛЬКО буфер
(решение владельца: запросов к демону нет — API в тесте отсутствует
в принципе); интеграцию команды (INCHAT_COMMANDS, резолв префикса /i,
спека режима набора, TAB id — все сообщения)."""

import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_chatting_args
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.chatting_collect import (_INCHAT_ARG_SPECS,
                                     _collect_id_completer)
from tg_cli.chatting_info import _buf_info, _inchat_info
from tg_cli.commands_chatting import (INCHAT_COMMANDS, _buf_entry,
                                      _inchat_resolve)
from tg_cli.commands_common import CommandError
from tg_cli.user_api_base import message_to_dict

_printed = []


class _Ui:
    """UI-стаб: журнал строк + render_chat_message (лента)."""

    def render_chat_message(self, update):
        m = update.get('message') or {}
        who = 'Вы' if m.get('out') else 'Соб'
        return f"[т] {who} #{m.get('message_id')}: {m.get('text') or ''}"

    def print(self, s):
        _printed.append(s)

    def paint(self, s, color=None, msg_color=False):
        return s


def _upd(mid, text='текст', out=False, chat=42, **extra):
    m = {'message_id': mid, 'date': 1790000000 + mid,
         'chat': {'id': chat}, 'text': text, 'out': out,
         'from': {'id': 7 if not out else 99, 'first_name': 'Соб'}}
    m.update(extra)
    return {'update_id': mid, 'date': m['date'], 'message': m}


# 1. _buf_info — Bot API стиль: все детали нормализованы
m1 = _upd(7, 'привет', reply_to_message={'message_id': 3,
                                         'text': 'цитата'},
          forward_from={'id': 5, 'first_name': 'Келя'},
          forward_date=1789999000,
          reactions=[{'type': 'emoji', 'emoji': '👍', 'total_count': 3},
                     {'type': 'emoji', 'emoji': '🔥', 'total_count': 1}],
          edit_date=1790000100, views=42, forwards=2,
          via_bot={'id': 9, 'username': 'bot'}, pinned=True)
info1 = _buf_info(m1['message'])
assert info1['reply_to'] == 3 and info1['reply_text'] == 'цитата'
assert info1['fwd'] == 'Келя' and info1['fwd_date'] == 1789999000
assert info1['reactions'] == [{'emoji': '👍', 'count': 3},
                              {'emoji': '🔥', 'count': 1}]
assert info1['edit_date'] == 1790000100
assert info1['views'] == 42 and info1['forwards'] == 2
assert info1['via_bot'] == 9 and info1['pinned'] is True
# анонимная пересылка — forward_sender_name
info1b = _buf_info({'forward_sender_name': 'Аноним'})
assert info1b['fwd'] == 'Аноним'
# обычное сообщение — деталей нет
assert _buf_info(_upd(8, 'обычный')['message']) == {}
print('1. п189 OK: _buf_info — Bot API стиль (ответ/пересылка/реакции/'
      'правка/просмотры/via-бот/закреп); аноним; пусто — {}')

# 2. _buf_info — user-стиль (message_to_dict п189): имя автора нет —
#    id-строка; реакции без счётчика (MTProto: набор без чисел)
info2 = _buf_info({'forward_from': {'id': 5},
                   'reactions': [{'emoji': '👍'}]})
assert info2['fwd'] == '#5'
assert info2['reactions'] == [{'emoji': '👍', 'count': None}]
print('2. п189 OK: _buf_info — user-стиль (fwd id-строка; реакции без '
      'count — снимок MTProto)')

# 3. message_to_dict (user-путь): новые поля из Telethon-мока
_dt = datetime(2026, 12, 30, 12, 0, 0)


class _Fwd3:
    date = _dt
    sender = SimpleNamespace(id=5, first_name='Келя')
    from_name = None
    post_author = None


m3 = SimpleNamespace(
    id=30, date=_dt, message='текст', out=False, sender=None,
    sender_id=42, reply_to_msg_id=None, photo=None, document=None,
    sticker=None, voice=None, video_note=None, video=None, audio=None,
    animation=None, geo=None, poll=None, ttl_period=None, chat_id=42,
    post=False,
    edit_date=_dt, views=10, forwards=2, pinned=True, via_bot_id=9,
    reactions=[SimpleNamespace(emoticon='👍')], forward=_Fwd3())
d3 = message_to_dict(m3)
assert d3['edit_date'] == int(_dt.timestamp())
assert d3['views'] == 10 and d3['forwards'] == 2
assert d3['pinned'] is True and d3['via_bot'] == {'id': 9}
assert d3['reactions'] == [{'emoji': '👍'}]
assert d3['forward_date'] == int(_dt.timestamp())
assert d3['forward_from'] == {'id': 5, 'first_name': 'Келя'}
# мок без новых полей (прежние тесты/«голые» апдейты) — не ломается
m3b = SimpleNamespace(
    id=31, date=None, message='голый', out=False, sender=None,
    sender_id=42, reply_to_msg_id=None, photo=None, document=None,
    sticker=None, voice=None, video_note=None, video=None, audio=None,
    animation=None, geo=None, poll=None, ttl_period=None,
    chat_id=42, post=False)
d3b = message_to_dict(m3b)
for key in ('edit_date', 'views', 'forwards', 'pinned', 'via_bot',
            'reactions', 'forward_from', 'forward_date'):
    assert key not in d3b, key
print('3. п189 OK: message_to_dict — детали user-пути (правка/'
      'просмотры/закреп/via-бот/реакции/пересылка); мок без полей цел')

# 4. Карточка /info: заголовок, ответ с текстом цитируемого ИЗ БУФЕРА
#    (решение 2: апдейт текста цитаты не принёс — ищем в буфере),
#    пересылка, реакции; источник — только буфер (API в flow нет)
ui4 = _Ui()
_printed.clear()
flow4 = SimpleNamespace(buf=[])
flow4.buf.append(_buf_entry(ui4, _upd(3, 'цитата-исходник'),
                            _upd(3, 'цитата-исходник')['message']))
flow4.buf.append(_buf_entry(
    ui4,
    _upd(7, 'привет', out=True,
         reply_to_message={'message_id': 3}),   # текста цитаты нет
    _upd(7, 'привет', out=True,
         reply_to_message={'message_id': 3})['message']))
flow4.buf.append(_buf_entry(
    ui4,
    _upd(9, 'переслан',
         forward_sender_name='Аноним',
         reactions=[{'type': 'emoji', 'emoji': '👍', 'total_count': 2}],
         views=5),
    _upd(9, 'переслан',
         forward_sender_name='Аноним',
         reactions=[{'type': 'emoji', 'emoji': '👍', 'total_count': 2}],
         views=5)['message']))
_inchat_info(flow4, ['7'], ui4)
card4 = '\n'.join(_printed)
assert 'Сообщение #7 · Вы' in card4
assert 'Ответ: на #3 — «цитата-исходник»' in card4   # текст из буфера
_inchat_info(flow4, ['9'], ui4)
card4b = '\n'.join(_printed)
assert 'Пересылка: от Аноним' in card4b
assert 'Реакции: 👍 ×2' in card4b
assert 'просмотров: 5' in card4b
# нет в буфере / нет аргумента / не-целое — CommandError
for bad in (['999'], [], ['abc']):
    try:
        _inchat_info(flow4, bad, ui4)
        raise AssertionError(f'ожидался CommandError: {bad}')
    except CommandError:
        pass
print('4. п189 OK: карточка — заголовок/ответ из буфера (решение 2)/'
      'пересылка/реакции; ошибки — нет в буфере, нет аргумента, не-целое')

# 5. Интеграция команды: список, резолв префикса /i, спека режима
#    набора, TAB id — все сообщения (решение 3)
assert 'info' in INCHAT_COMMANDS
assert _inchat_resolve('i') == ('info', [])
assert _inchat_resolve('info') == ('info', [])
assert _INCHAT_ARG_SPECS['info'] == (('message_id', 'id', None),)
buf5 = SimpleNamespace(buf=[{'mid': 1, 'out': True},
                            {'mid': 2, 'out': False}])
comp5 = _collect_id_completer(buf5, 'info')
got5 = comp5(before='', word='')
assert sorted(got5) == ['1', '2'], got5     # все, не только свои
comp5e = _collect_id_completer(buf5, 'edit')
assert comp5e(before='', word='') == ['1']  # /edit — только свои
print('5. п189 OK: интеграция — INCHAT_COMMANDS/резолв /i/спека TAB;'
      ' TAB id для /info — все сообщения (решение 3)')

print('п189 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

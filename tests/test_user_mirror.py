# -*- coding: utf-8 -*-
"""Юнит-тесты зеркала входящих user-чатов в историю чата (решение
владельца 2026-12-20, отмена прежнего 5.1 «не зеркалируются»):
UserApi.drain_queue возвращает список апдейтов, AgentDaemon._user_drain_once
зеркалит входящие в персистентный стор (chat_history) с сырым chat_id +
маркером account:'user'.

Покрытие: drain_queue (список); зеркало входящего (маркер, сырой chat_id,
автор/текст); TTL не персистится; исходящие (out) и служебные отсеиваются;
правка (edited) и медиа (photo/caption) зеркалятся; гейты (нет стора /
флаг выключен / нет клиента / пустая очередь); не-словарные элементы
пропускаются без падения; счётчик дренажа; «голые» апдейты
(event.chat=None — Telethon без доп. массивов сущностей): fallback
chat_id из peer (личка/супергруппа/канал/базовая группа) и end-to-end
зеркало голого апдейта (решение владельца 2026-12-20).

Запуск: python test_user_mirror.py (cwd не важен).
"""
import logging
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.user_api import UserApi, message_to_dict

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


_LOG = logging.getLogger('tgcli.test_user_mirror')
_LOG.setLevel(logging.INFO)
_LOG.propagate = False          # не шуметь в вывод тестов


class FakeStore:
    """chathistory: record — captura записей; mark_deleted — журнал."""

    def __init__(self):
        self.records = []
        self.deleted = []

    def record(self, d):
        self.records.append(d)

    def mark_deleted(self, chat, mid):
        self.deleted.append((chat, mid))


class FakeDrain:
    """UserApi: drain_queue отдаёт заготовленный список апдейтов (одноразово)."""

    def __init__(self, items=None):
        self._items = list(items or [])
        self.calls = 0

    def drain_queue(self):
        self.calls += 1
        out = self._items
        self._items = []
        return out


def make_daemon(store=None, user=None, mirror=True):
    """Голый демон (__new__): только атрибуты, которые трогает _user_drain_once."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    d.user_api = user
    d._chathistory = store
    d.lock = threading.RLock()
    d._user_drained = 0
    d.cfg = SimpleNamespace(harness_mirror_user_chats=mirror)
    d.log = _LOG
    return d


def upd(mid=1, chat_id=716828753, title='Принц Кель',
        from_id=716828753, from_name='Принц Кель',
        text='Ок', ttl=None, out=False):
    """User-апдейт (стиль message_to_dict): входящее личное сообщение."""
    msg = {'message_id': mid, 'date': 1700000000 + mid,
           'chat': {'id': chat_id, 'type': 'private',
                    'first_name': title},
           'from': {'id': from_id, 'first_name': from_name},
           'out': out}
    if text:
        msg['text'] = text
    if ttl:
        msg['ttl'] = ttl
    return {'update_id': mid, 'date': msg['date'], 'message': msg}


# 1. drain_queue возвращает список (реальный UserApi) ---------------------------

api = UserApi.__new__(UserApi)
import queue as _queue
api._queue = _queue.Queue()
check('drain_queue: пустая — список []', api.drain_queue() == [])
api._queue.put({'update_id': 1, 'message': {}})
api._queue.put({'update_id': 2, 'message': {}})
_drained = api.drain_queue()
check('drain_queue: вычерпал — список из 2',
      isinstance(_drained, list) and len(_drained) == 2)
check('drain_queue: очередь пуста после дренажа', api._queue.empty())


# 2. Зеркало входящего ------------------------------------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([upd()]))
n = d._user_drain_once()
check('зеркало: возвращает число вычерпанного', n == 1)
check('зеркало: одна запись в сторе', len(store.records) == 1)
rec = store.records[0] if store.records else {}
check("зеркало: маркер account='user'", rec.get('account') == 'user')
check('зеркало: chat_id сырой строкой (без неймспейса)',
      rec.get('chat_id') == '716828753')
check('зеркало: автор — собеседник', rec.get('author') == 'Принц Кель'
      and rec.get('author_id') == '716828753')
check('зеркало: текст входящего', rec.get('text') == 'Ок')
check('зеркало: входящее без метки out', not rec.get('out'))
check('зеркало: message_id сохранён', rec.get('message_id') == 1)
check('зеркало: счётчик дренажа накоплен', d._user_drained == 1)


# 3. TTL не персистится (условия API 1.4, п73.2) -----------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([upd(mid=2, ttl=30)]))
n = d._user_drain_once()
check('TTL: записей нет (не персистим)', len(store.records) == 0)
check('TTL: вычерпанное всё равно посчитано', n == 1 and d._user_drained == 1)


# 4. Исходящие (out) и служебные отсеиваются ---------------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([
    upd(mid=3, out=True, text='моё исходящее'),       # out — не входящее
    upd(mid=4, text=''),                              # без текста/медиа — служебное
]))
n = d._user_drain_once()
check('out/служебное: записей нет', len(store.records) == 0)
check('out/служебное: число вычерпанного = 2', n == 2)


# 5. Смешанная пачка: зеркалятся только входящие с контентом ----------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([
    upd(mid=5, text='привет'),                        # входящее — зеркалируется
    upd(mid=6, ttl=10, text='секретно'),              # TTL — нет
    upd(mid=7, out=True, text='исх'),                 # исходящее — нет
]))
n = d._user_drain_once()
check('пачка: записана одна (только входящее без TTL)',
      len(store.records) == 1 and store.records[0].get('text') == 'привет')
check('пачка: число вычерпанного = 3', n == 3)


# 6. Правка (edited_message) зеркалится с меткой -----------------------------------

store = FakeStore()
edited = {'update_id': 8, 'date': 1700000008, 'edited_message': {
    'message_id': 8, 'date': 1700000008,
    'chat': {'id': 716828753, 'type': 'private', 'first_name': 'Принц Кель'},
    'from': {'id': 716828753, 'first_name': 'Принц Кель'},
    'out': False, 'text': 'опечатка → правка'}}
d = make_daemon(store=store, user=FakeDrain([edited]))
d._user_drain_once()
check('правка: записана с меткой edited',
      len(store.records) == 1 and store.records[0].get('edited') is True
      and store.records[0].get('account') == 'user')


# 7. Медиа (photo + caption) зеркалится --------------------------------------------

store = FakeStore()
photo_upd = {'update_id': 9, 'date': 1700000009, 'message': {
    'message_id': 9, 'date': 1700000009,
    'chat': {'id': 555, 'type': 'private', 'first_name': 'Друг'},
    'from': {'id': 555, 'first_name': 'Друг'},
    'out': False, 'photo': [{'file_id': None}], 'caption': 'Смотри фото'}}
d = make_daemon(store=store, user=FakeDrain([photo_upd]))
d._user_drain_once()
check('медиа: записано с media=photo и caption в тексте',
      len(store.records) == 1 and store.records[0].get('media') == 'photo'
      and store.records[0].get('text') == 'Смотри фото'
      and store.records[0].get('account') == 'user')


# 8. Гейт: стор выключен (_chathistory None) ---------------------------------------

d = make_daemon(store=None, user=FakeDrain([upd()]))
n = d._user_drain_once()
check('гейт стор=None: записей нет, но счётчик и число — есть',
      n == 1 and d._user_drained == 1)


# 9. Гейт: флаг mirror_user_chats выключен -----------------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([upd()]), mirror=False)
n = d._user_drain_once()
check('гейт флаг=False: записей нет (прежнее поведение)',
      len(store.records) == 0 and n == 1 and d._user_drained == 1)


# 10. Нет клиента / пустая очередь -------------------------------------------------

d = make_daemon(store=FakeStore(), user=None)
check('нет user_api: 0', d._user_drain_once() == 0)
d = make_daemon(store=FakeStore(), user=FakeDrain([]))
check('пустая очередь: 0', d._user_drain_once() == 0)


# 11. Не-словарные элементы пропускаются без падения -------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain(['x', 'y', upd(mid=10)]))
n = d._user_drain_once()
check('не-словарные: пропущены, зеркалируется только валидный апдейт',
      n == 3 and len(store.records) == 1
      and store.records[0].get('message_id') == 10)


# 12. Счётчик накапливается между витками ------------------------------------------

store = FakeStore()
drain = FakeDrain([upd(mid=11), upd(mid=12)])
d = make_daemon(store=store, user=drain)
d._user_drain_once()
drain._items = [upd(mid=13)]
d._user_drain_once()
check('счётчик: накоплен за два витка = 3', d._user_drained == 3)
check('счётчик: записей двух витков = 3', len(store.records) == 3)


# 13. «Голые» апдейты (event.chat=None): fallback chat_id из peer ----------
# Telethon наполняет словарь сущностей события только доп. массивами
# (users/chats) контейнерных апдейтов; у голого пуша (личка —
# UpdateShortMessage) массивов нет → event.chat=None. Без fallback
# лички молча терялись: chat_id=None → record() пропускает запись
# (решение владельца 2026-12-20).


def bare_msg(mid=20, chat_id=716828753, post=False, text='голый входящий'):
    """Сообщение «голового» апдейта: чат-сущности нет, chat_id из peer."""
    return SimpleNamespace(
        id=mid, date=None, message=text,
        out=False, sender=None, sender_id=chat_id, reply_to_msg_id=None,
        photo=None, document=None, sticker=None, voice=None,
        video_note=None, video=None, audio=None, animation=None,
        geo=None, poll=None, ttl_period=None,
        chat_id=chat_id, post=post)


d_priv = message_to_dict(bare_msg())
check('голая личка: chat_id сырой, type private',
      d_priv.get('chat') == {'id': 716828753, 'type': 'private'})

d_sg = message_to_dict(bare_msg(mid=21, chat_id=-1001464748383))
check('голая супергруппа: id снят с «-100»-префикса',
      d_sg.get('chat') == {'id': 1464748383, 'type': 'supergroup'})

d_ch = message_to_dict(bare_msg(mid=22, chat_id=-1001464748383, post=True))
check('голый канал (post): type channel',
      d_ch.get('chat') == {'id': 1464748383, 'type': 'channel'})

d_gr = message_to_dict(bare_msg(mid=23, chat_id=-123456))
check('голая базовая группа: type group',
      d_gr.get('chat') == {'id': 123456, 'type': 'group'})

d_no = message_to_dict(bare_msg(mid=24, chat_id=None))
check('без chat_id: ключа chat нет (обратная совместимость)',
      'chat' not in d_no)

# end-to-end: голый апдейт → очередь → зеркало → запись с сырым chat_id
store = FakeStore()
bare_upd = {'update_id': 25, 'date': 1700000025,
            'message': message_to_dict(bare_msg(mid=25))}
d = make_daemon(store=store, user=FakeDrain([bare_upd]))
n = d._user_drain_once()
rec25 = store.records[0] if store.records else {}
check('e2e голого апдейта: запись с сырым chat_id и маркером',
      n == 1 and rec25.get('chat_id') == '716828753'
      and rec25.get('account') == 'user'
      and rec25.get('author') == '716828753'
      and rec25.get('text') == 'голый входящий')


# --- итог -----------------------------------------------------------------------------

print(f'\nвсего: {TOTAL}, провалов: {len(FAILED)}')
if FAILED:
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
# -*- coding: utf-8 -*-
"""Юнит-тесты зеркала входящих user-чатов в историю чата (решение
владельца 2026-12-20, отмена прежнего 5.1 «не зеркалируются»):
UserApi.drain_queue возвращает список апдейтов, AgentDaemon._user_drain_once
зеркалит сообщения (входящие и, с 2026-12-22, исходящие владельца) в
персистентный стор (chat_history) с сырым chat_id + маркером
account:'user'.

Покрытие: drain_queue (список); зеркало входящего (маркер, сырой chat_id,
автор/текст); TTL не персистится; исходящие владельца с телефона тоже
зеркалятся (решение 2026-12-22: маркер out, дедуп с путём отправки
has(), правки — всегда); служебные без контента отсеиваются;
правка (edited) и медиа (photo/caption) зеркалятся; гейты (нет стора /
флаг выключен / нет клиента / пустая очередь); не-словарные элементы
пропускаются без падения; счётчик дренажа; «голые» апдейты
(event.chat=None — Telethon без доп. массивов сущностей): fallback
chat_id из peer (личка/супергруппа/канал/базовая группа) и end-to-end
зеркало голого апдейта; имена для «голых» апдейтов: сессия (entities) →
кэш (bootstrap + пополнение из событий), автор/чат зеркала — имена
(решение владельца 2026-12-20); п186 — финальный дренаж при shutdown
(событие из очереди зеркалится до uapi.close; порядок drain→close;
сбой дренажа/зеркала остановку не роняет; нет user_api — работает).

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

# telethon (п77): message_to_dict используется по всему файлу — без
# Telethon файл пропускается, регрессия не краснеет целиком (полный
# прогон: pip install -r requirements-dev.txt)
try:
    import telethon  # noqa: F401
except ImportError:
    print('SKIP: telethon не установлен — тесты пропущены '
          '(pip install -r requirements-dev.txt)')
    sys.exit(0)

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
    """chathistory: record — captura записей; mark_deleted — журнал;
    has — проверка (чат, сообщение) по записям (зеркало
    ChatHistoryStore.has)."""

    def __init__(self):
        self.records = []
        self.deleted = []

    def record(self, d):
        self.records.append(d)

    def mark_deleted(self, chat, mid):
        self.deleted.append((chat, mid))

    def has(self, chat, mid):
        return any(r.get('chat_id') == str(chat)
                   and r.get('message_id') == mid for r in self.records)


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
    agentd._init_state(d)
    d._user.user_api = user
    d._store._chathistory = store
    d.lock = threading.RLock()
    d._user._user_drained = 0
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
api._rt = SimpleNamespace(queue=_queue.Queue())
check('drain_queue: пустая — список []', api.drain_queue() == [])
api._rt.queue.put({'update_id': 1, 'message': {}})
api._rt.queue.put({'update_id': 2, 'message': {}})
_drained = api.drain_queue()
check('drain_queue: вычерпал — список из 2',
      isinstance(_drained, list) and len(_drained) == 2)
check('drain_queue: очередь пуста после дренажа', api._rt.queue.empty())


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
check('зеркало: счётчик дренажа накоплен', d._user._user_drained == 1)


# 3. TTL не персистится (условия API 1.4, п73.2) -----------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([upd(mid=2, ttl=30)]))
n = d._user_drain_once()
check('TTL: записей нет (не персистим)', len(store.records) == 0)
check('TTL: вычерпанное всё равно посчитано', n == 1 and d._user._user_drained == 1)


# 4. Исходящие зеркалятся (решение владельца 2026-12-22); служебные — нет ---------
# Кейс «3д принтер» 2026-12-22: пересылка своего сообщения с телефона —
# оригинала в зеркале нет (исходящие отсеивались), резолв отвечал
# «не определён». Теперь исходящие владельца пишутся (маркер out,
# автор — владелец); без контента — по-прежнему не пишем.

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([
    upd(mid=3, out=True, text='моё исходящее',
        from_id=473734258, from_name='Артем'),       # исходящее — зеркалируется
    upd(mid=4, text=''),                              # без текста/медиа — служебное
]))
n = d._user_drain_once()
check('out/служебное: записано одно (исходящее, без служебного)',
      len(store.records) == 1)
rec3 = store.records[0] if store.records else {}
check("out: маркер account='user' + out",
      rec3.get('account') == 'user' and rec3.get('out') is True)
check('out: автор — владелец (не собеседник)',
      rec3.get('author') == 'Артем'
      and rec3.get('author_id') == '473734258')
check('out/служебное: число вычерпанного = 2', n == 2)


# 4b. Дедуп исходящих: отправка демона уже записана — зеркало пропускает -----------

store = FakeStore()
store.record({'chat_id': '716828753', 'message_id': 40,
              'author': 'Артем', 'out': True, 'origin': 'send',
              'account': 'user', 'text': 'отправка демона'})
d = make_daemon(store=store, user=FakeDrain([
    upd(mid=40, out=True, text='отправка демона',
        from_id=473734258, from_name='Артем'),       # дубль — пропуск
    upd(mid=41, out=True, text='новое исходящее',
        from_id=473734258, from_name='Артем'),       # записи нет — зеркало
]))
d._user_drain_once()
check('дедуп out: дубль пропущен, новое записано',
      len(store.records) == 2
      and store.records[1].get('message_id') == 41
      and store.records[1].get('out') is True)


# 4c. Правка исходящего: пишется с меткой edited (дедуп не мешает — аудит) ---------

store = FakeStore()
edited_out = {'update_id': 42, 'date': 1700000042, 'edited_message': {
    'message_id': 42, 'date': 1700000042,
    'chat': {'id': 716828753, 'type': 'private', 'first_name': 'Принц Кель'},
    'from': {'id': 473734258, 'first_name': 'Артем'},
    'out': True, 'text': 'исходящее с правкой'}}
d = make_daemon(store=store, user=FakeDrain([edited_out]))
d._user_drain_once()
check('правка исходящего: записана с edited + out',
      len(store.records) == 1
      and store.records[0].get('edited') is True
      and store.records[0].get('out') is True
      and store.records[0].get('account') == 'user')


# 5. Смешанная пачка: входящие + исходящие, TTL — нет -------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([
    upd(mid=5, text='привет'),                        # входящее — зеркалируется
    upd(mid=6, ttl=10, text='секретно'),              # TTL — нет
    upd(mid=7, out=True, text='исх'),                 # исходящее — да (2026-12-22)
]))
n = d._user_drain_once()
check('пачка: записаны два (входящее + исходящее, без TTL)',
      len(store.records) == 2
      and store.records[0].get('text') == 'привет'
      and store.records[1].get('out') is True)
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
      n == 1 and d._user._user_drained == 1)


# 9. Гейт: флаг mirror_user_chats выключен -----------------------------------------

store = FakeStore()
d = make_daemon(store=store, user=FakeDrain([upd()]), mirror=False)
n = d._user_drain_once()
check('гейт флаг=False: записей нет (прежнее поведение)',
      len(store.records) == 0 and n == 1 and d._user._user_drained == 1)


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
check('счётчик: накоплен за два витка = 3', d._user._user_drained == 3)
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


# 14. Имена для «голых» апдейтов: сессия (entities) → кэш → словарь -------
# Файл сессии хранит полные сущности с именами (таблица entities
# Telethon); ключи — marked peer id, совпадающие с chat_id/sender_id
# апдейтов. _load_entity_names читает его один раз, _remember_names
# пополняет из контейнерных событий; _bare_chat_dict/message_to_dict
# подмешивают имя (решение владельца 2026-12-20).

import os as _os
import shutil as _shutil
import sqlite3 as _sqlite3
import tempfile as _tempfile

from tg_cli.user_api import _load_entity_names

_tmpdir = _tempfile.mkdtemp(prefix='tgcli_names_')
_sess = _os.path.join(_tmpdir, 'names.session')
_conn = _sqlite3.connect(_sess)
_conn.execute('CREATE TABLE entities (id integer primary key,'
              ' hash integer, username text, phone integer,'
              ' name text, date integer)')
_conn.executemany('INSERT INTO entities VALUES (?,?,?,?,?,?)', [
    (716828753, 1, 'elqelinho', None, 'Принц Кель', 1700000000),
    (-1001464748383, 2, None, None, 'ergohaven community', 1700000000),
    (-4625216592, 3, None, None, 'Николая Озерова-7 Составление ТЗ',
     1700000000),
    (0, 4, None, None, None, 1700000000),  # NULL name — пропускается
])
_conn.commit()
_conn.close()

_names = _load_entity_names(_sess)
check('bootstrap: marked id → имя (NULL пропущен)',
      _names == {716828753: 'Принц Кель',
                 -1001464748383: 'ergohaven community',
                 -4625216592: 'Николая Озерова-7 Составление ТЗ'})

check('bootstrap: нет файла → пустой кэш',
      _load_entity_names(_os.path.join(_tmpdir, 'net.session')) == {})

d_priv = message_to_dict(bare_msg(mid=30), names=_names)
check('голая личка с именем: first_name в chat и from',
      d_priv.get('chat') == {'id': 716828753, 'type': 'private',
                             'first_name': 'Принц Кель'}
      and d_priv.get('from') == {'id': 716828753,
                                 'first_name': 'Принц Кель'})

d_sg = message_to_dict(bare_msg(mid=31, chat_id=-1001464748383),
                       names=_names)
check('голая супергруппа с именем: title',
      d_sg.get('chat') == {'id': 1464748383, 'type': 'supergroup',
                           'title': 'ergohaven community'})

d_gr = message_to_dict(bare_msg(mid=32, chat_id=-4625216592),
                       names=_names)
check('голая базовая группа с именем: title',
      d_gr.get('chat') == {'id': 4625216592, 'type': 'group',
                           'title': 'Николая Озерова-7 Составление ТЗ'})

d_unk = message_to_dict(bare_msg(mid=33, chat_id=555555), names=_names)
check('неизвестный id: без имени (обратная совместимость)',
      d_unk.get('chat') == {'id': 555555, 'type': 'private'}
      and d_unk.get('from') == {'id': 555555})

# UserApi: bootstrap кэша в __init__
api_n = UserApi(_sess, 1, 'hash')
check('UserApi: __init__ загружает кэш из сессии',
      api_n._rt.entity_names == _names)


# _remember_names: пополнение из сущностей (имена классов — как у Telethon)
class User:
    id = 123456789
    first_name = 'Новый'
    last_name = 'Контакт'


class Channel:
    id = 555
    title = 'Канал'


class Chat:
    id = 777
    title = 'Базовая группа'


class ChatForbidden:
    id = 888


api_n._remember_names(User(), Channel(), Chat(), ChatForbidden(), None)
check('_remember_names: user/channel/чат — marked id → имя',
      api_n._rt.entity_names.get(123456789) == 'Новый Контакт'
      and api_n._rt.entity_names.get(-(1000000000000 + 555)) == 'Канал'
      and api_n._rt.entity_names.get(-777) == 'Базовая группа'
      and 888 not in api_n._rt.entity_names)

# e2e: голое событие (chat=None) → _on_message → очередь → зеркало → имя
ev = SimpleNamespace(message=bare_msg(mid=35, chat_id=716828753),
                     chat=None)
api_n._on_message(ev)
_q = api_n.drain_queue()
check('_on_message: голое событие → словарь с именем',
      len(_q) == 1
      and _q[0]['message'].get('chat', {}).get('first_name')
      == 'Принц Кель')

store = FakeStore()
d14 = make_daemon(store=store, user=FakeDrain(_q))
d14._user_drain_once()
rec35 = store.records[0] if store.records else {}
check('e2e зеркало: автор и чат — имена',
      rec35.get('author') == 'Принц Кель'
      and rec35.get('chat') == 'Принц Кель'
      and rec35.get('chat_id') == '716828753'
      and rec35.get('account') == 'user')

_shutil.rmtree(_tmpdir, ignore_errors=True)


# 15. п186: финальный дренаж при shutdown — событие, пришедшее после
#     последнего тика дренажа (USER_UPDATES_DRAIN_SEC), зеркалится ДО
#     uapi.close(): очередь исчезает вместе с клиентом, а Telethon не
#     передоставит (pts сессии уже сдвинут — апдейт был получен).
#     Живой кейс 2026-12-30: сообщение 188506 (Принц Кель, чат
#     716828753) потеряно в окне перезапуска.


class _JournalDrain(FakeDrain):
    """drain_queue + close — общий журнал вызовов (порядок: дренаж
    перед close)."""

    def __init__(self, items=None, journal=None):
        super().__init__(items)
        self._journal = journal if journal is not None else []

    def drain_queue(self):
        self._journal.append('drain')
        return super().drain_queue()

    def close(self):
        self._journal.append('close')


def make_shutdown_daemon(store, user):
    """Голый демон для shutdown(): атрибуты, которые трогает shutdown
    + _user_drain_once (стаб-паттерн _init_state; дефолты холдеров:
    offset=None → _persist_offset выходит рано, _server=None)."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.stop_event = threading.Event()
    d.log = _LOG
    d.lock = threading.RLock()
    d.cfg = SimpleNamespace(harness_mirror_user_chats=True, runtime=None)
    d._user.user_api = user
    d._store._chathistory = store
    return d


journal15 = []
store15 = FakeStore()
user15 = _JournalDrain([upd(mid=188506, text='пропущенное сообщение')],
                       journal=journal15)
d15 = make_shutdown_daemon(store15, user15)
d15.shutdown('test')
check('п186 shutdown: дренаж ПЕРЕД close (порядок)',
      journal15 == ['drain', 'close'])
check('п186 shutdown: событие из очереди зеркальнуто',
      len(store15.records) == 1
      and store15.records[0].get('message_id') == 188506
      and store15.records[0].get('chat_id') == '716828753'
      and store15.records[0].get('account') == 'user')
check('п186 shutdown: счётчик дренажа вырос',
      d15._user._user_drained == 1)
check('п186 shutdown: stop_event установлен', d15.stop_event.is_set())

# пустая очередь — close без записей
journal15b = []
store15b = FakeStore()
d15b = make_shutdown_daemon(store15b, _JournalDrain([], journal=journal15b))
d15b.shutdown('test')
check('п186 shutdown: пустая очередь — drain+close, без записей',
      journal15b == ['drain', 'close'] and store15b.records == [])


# сбой дренажа (drain_queue) — остановка живёт, close состоялся
class _BoomDrain:
    def __init__(self):
        self.journal = []

    def drain_queue(self):
        self.journal.append('drain')
        raise RuntimeError('boom')

    def close(self):
        self.journal.append('close')


user15c = _BoomDrain()
d15c = make_shutdown_daemon(FakeStore(), user15c)
d15c.shutdown('test')
check('п186 shutdown: сбой drain_queue — остановка живёт, close был',
      user15c.journal == ['drain', 'close'])


# сбой зеркала (record) — остановка живёт, close состоялся
class _BoomStore(FakeStore):
    def record(self, d):
        raise RuntimeError('boom store')


user15d = _JournalDrain([upd(mid=1)], journal=[])
d15d = make_shutdown_daemon(_BoomStore(), user15d)
d15d.shutdown('test')
check('п186 shutdown: сбой record — остановка живёт, close был',
      user15d._journal == ['drain', 'close'])

# нет user-клиента — shutdown работает (без дренажа/close)
d15e = make_shutdown_daemon(FakeStore(), None)
d15e.shutdown('test')
check('п186 shutdown: нет user_api — работает',
      d15e.stop_event.is_set())


# --- итог -----------------------------------------------------------------------------

print(f'\nвсего: {TOTAL}, провалов: {len(FAILED)}')
if FAILED:
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
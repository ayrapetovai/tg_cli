# -*- coding: utf-8 -*-
"""Юнит-тесты маршрутизации тулз (USER_ASISTANCE.md §5.2 rev + п165,
решение владельца 2026-12-28): одни и те же тулзы для одних и тех же
действий — аккаунт выбирает демон ВНУТРИ инструмента по чату
назначения (параметр «account» у тулз УБРАН).

Правила п165: чат владельца с кем-либо (зеркальные user-записи) — от
аккаунта владельца; чат бота с другим человеком (бот-записи есть, у
владельца такого чата нет), личка бота с владельцем и группы, куда
бот добавлен — от бота; демон о чате ничего не знает — старая
авто-маршрутизация (бот первый). Фолбэк на аккаунт — только при
ТОЧНЫХ ошибках бота (403/400 — действие не выполнено, повтор
безопасен); сеть/таймаут/429 — фолбэка нет (риск двойной отправки);
@username/+телефон — предмаршрутизация на аккаунт (Bot API так не
адресует); клиент не подключён — честная ошибка. Квитанция — поле
account; карточка подтверждения — пометка «Отправка: ...» (_route_note);
аудит — journal.log; журнал sent — метка account.

Покрытие: _bot_cannot (классификация), _send_route (зоны чата по
сторонам стора), send/send_media (бот-первым, фолбэк,
предмаршрутизация), edit/delete/react/pin/unpin/forward,
chats (стор + диалоги аккаунта), chat_history (live-ветка,
подсказка при нуле),
UserApi/MockUserApi.get_dialogs, авторство исходящих от аккаунта
в истории чата.

Запуск: python test_dual_routing.py (cwd не важен).
"""
import logging
import sys
import tempfile
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.api import TelegramError
from tg_cli.user_api import MockUserApi, UserApiError

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


TMP = Path(tempfile.gettempdir()) / 'tgcli_unit_dual_routing'
if TMP.exists():
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)


# ---- фейки --------------------------------------------------------------------

class FakeBot:
    """Bot API: записывает вызовы; exc_queue — исключения по очереди
    (пусто — успех). Возврат — dict в стиле Bot API."""

    def __init__(self):
        self.calls = []
        self.exc_queue = []

    def _call(self, name, *args):
        self.calls.append((name,) + args)
        if self.exc_queue:
            raise self.exc_queue.pop(0)
        return {'message_id': 500 + len(self.calls),
                'date': 1700000000, 'text': 'ок'}

    def send_message(self, chat, text, **kw):
        return self._call('send_message', chat, text)

    def send_photo(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_photo', chat, src)

    def send_document(self, chat, src, caption=None, reply_to=None,
                      silent=False):
        return self._call('send_document', chat, src)

    def send_voice(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_voice', chat, src)

    def send_sticker(self, chat, src, reply_to=None, silent=False):
        return self._call('send_sticker', chat, src)

    # п175: видео/аудио/анимация/видеокружок
    def send_video(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_video', chat, src)

    def send_audio(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_audio', chat, src)

    def send_animation(self, chat, src, caption=None, reply_to=None,
                       silent=False):
        return self._call('send_animation', chat, src)

    def send_video_note(self, chat, src, reply_to=None, silent=False):
        return self._call('send_video_note', chat, src)

    def edit_message_text(self, chat, mid, text, **kw):
        return self._call('edit_message_text', chat, mid, text)

    def edit_message_caption(self, chat, mid, text, **kw):
        return self._call('edit_message_caption', chat, mid, text)

    def delete_message(self, chat, mid):
        return self._call('delete_message', chat, mid)

    def set_message_reaction(self, chat, mid, emoji):
        return self._call('set_message_reaction', chat, mid, emoji)

    def pin_chat_message(self, chat, mid, silent=False):
        return self._call('pin_chat_message', chat, mid, silent)

    def unpin_chat_message(self, chat, mid=None):
        return self._call('unpin_chat_message', chat, mid)

    def unpin_all_chat_messages(self, chat):
        return self._call('unpin_all_chat_messages', chat)

    def forward_message(self, frm, to, mid):
        return self._call('forward_message', frm, to, mid)

    def copy_message(self, frm, to, mid):
        return self._call('copy_message', frm, to, mid)


class FakeUser:
    """UserApi: записывает вызовы; exc_queue — исключения по очереди."""

    def __init__(self):
        self.calls = []
        self.exc_queue = []

    def _call(self, name, *args):
        self.calls.append((name,) + args)
        if self.exc_queue:
            raise self.exc_queue.pop(0)
        return {'message_id': 900 + len(self.calls),
                'date': 1700000001, 'text': 'ок'}

    def send_message(self, chat, text, **kw):
        return self._call('send_message', chat, text)

    def send_photo(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_photo', chat, src)

    def send_document(self, chat, src, caption=None, reply_to=None,
                      silent=False):
        return self._call('send_document', chat, src)

    def send_voice(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_voice', chat, src)

    def send_sticker(self, chat, src, reply_to=None, silent=False):
        return self._call('send_sticker', chat, src)

    # п175: видео/аудио/анимация/видеокружок
    def send_video(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_video', chat, src)

    def send_audio(self, chat, src, caption=None, reply_to=None,
                   silent=False):
        return self._call('send_audio', chat, src)

    def send_animation(self, chat, src, caption=None, reply_to=None,
                       silent=False):
        return self._call('send_animation', chat, src)

    def send_video_note(self, chat, src, reply_to=None, silent=False):
        return self._call('send_video_note', chat, src)

    def edit_message_text(self, chat, mid, text, **kw):
        return self._call('edit_message_text', chat, mid, text)

    def edit_message_caption(self, chat, mid, caption, **kw):
        return self._call('edit_message_caption', chat, mid, caption)

    def delete_message(self, chat, mid):
        return self._call('delete_message', chat, mid)

    def set_message_reaction(self, chat, mid, emoji):
        return self._call('set_message_reaction', chat, mid, emoji)

    def pin_chat_message(self, chat, mid):
        return self._call('pin_chat_message', chat, mid)

    def unpin_chat_message(self, chat, mid=None):
        return self._call('unpin_chat_message', chat, mid)

    def forward_message(self, frm, to, mid):
        return self._call('forward_message', frm, to, mid)

    def copy_message(self, frm, to, mid, silent=False):
        raise UserApiError('копия в user-режиме недоступна')

    def get_dialogs(self, limit=50):
        self.calls.append(('get_dialogs', limit))
        if self.exc_queue:
            raise self.exc_queue.pop(0)
        return [{'id': 333, 'title': 'Друг', 'type': 'private',
                 'username': 'friend', 'unread': 2}]

    def export_history(self, chat, limit=None):
        self.calls.append(('export_history', chat, limit))
        if self.exc_queue:
            raise self.exc_queue.pop(0)
        return [
            {'message_id': 1, 'date': 1699990000, 'out': False,
             'author': 'Друг', 'author_id': 333,
             'text': 'первое сообщение', 'media': None,
             'file_name': None, 'reply_to': None},
            {'message_id': 2, 'date': 1699990100, 'out': True,
             'author': 'Тест', 'author_id': 777,
             'text': 'ответ про встречу', 'media': None,
             'file_name': None, 'reply_to': 1},
            {'message_id': 3, 'date': 1699990200, 'out': False,
             'author': 'Друг', 'author_id': 333,
             'text': '', 'media': 'photo', 'file_name': None,
             'reply_to': None},
        ]

    def get_me_quiet(self):
        return {'id': 777, 'first_name': 'Тест'}

    def send_chat_action(self, chat, action='typing'):
        return self._call('send_chat_action', chat, action)


class FakeStore:
    """chathistory: search — заготовленные строки; record — captura
    исходящих записей; mark_deleted — журнал удалений; sides — зоны
    чата для маршрутизации (sides_map: chat_id → (bot, mirror);
    нет записи — (False, False))."""

    def __init__(self, rows=None, sides_map=None):
        self.rows = list(rows or [])
        self.records = []
        self.deleted = []
        self.sides_map = dict(sides_map or {})

    def search(self, filt=None, extra=None, limit=50):
        return list(self.rows)

    def record(self, d):
        self.records.append(d)

    def mark_deleted(self, chat, mid):
        self.deleted.append((chat, mid))

    def sides(self, chat_id):
        return self.sides_map.get(str(chat_id), (False, False))


class _LogCap(logging.Handler):
    def __init__(self):
        super().__init__()
        self.msgs = []

    def emit(self, record):
        try:
            self.msgs.append(record.getMessage())
        except Exception:
            pass


# Перехват логов демона: аудит маршрутизации ('маршрутизация — бот не
# может — аккаунт владельца') проверяется по нему
_LOG = logging.getLogger('tgcli.test_dual_routing')
_LOG.setLevel(logging.INFO)
_LOG.propagate = False          # не шуметь в вывод тестов
_LOGCAP = _LogCap()
_LOG.addHandler(_LOGCAP)


def make_daemon(bot=None, user=None, user_state='disabled', inbox=None,
                cursor=0, store=None, owner_id=None):
    """Голый демон (__new__ — паттерн test_agentd/test_scheduler):
    только атрибуты, которые трогает маршрутизация."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d.api = bot if bot is not None else FakeBot()
    d._user.user_api = user
    d._user._user_state = user_state
    d._user._user_me = None
    d.lock = threading.RLock()
    d._inbox.inbox = list(inbox or [])
    d._inbox.cursor = cursor
    d._store.sent_log = deque(maxlen=agentd.SENT_LOG_CAP)
    d._store._chathistory = store
    d._run.owner_id = owner_id
    d.cfg = SimpleNamespace(send_md=True)
    d._core._bot_me = {'id': 555000, 'first_name': 'ТестБот'}
    d.log = _LOG
    return d


# 1. Классификация ошибок (_bot_cannot) -----------------------------------------

check('_bot_cannot: 403 forbidden — фолбэк',
      agentd._bot_cannot(TelegramError('Forbidden: bot was blocked', 403)))
check('_bot_cannot: 400 chat not found — фолбэк',
      agentd._bot_cannot(
          TelegramError('Bad Request: chat not found', 400)))
check('_bot_cannot: 429 — БЕЗ фолбэка (состояние неизвестно)',
      not agentd._bot_cannot(TelegramError('Too Many Requests', 429)))
_e_timeout = TelegramError('timeout')
_e_timeout.is_timeout = True
check('_bot_cannot: таймаут — БЕЗ фолбэка',
      not agentd._bot_cannot(_e_timeout))
check('_bot_cannot: 500 — БЕЗ фолбэка',
      not agentd._bot_cannot(TelegramError('Internal Server Error', 500)))


# 2. _route_user_api --------------------------------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected')
check('_route_user_api: connected — клиент',
      d._route_user_api() is d._user.user_api)
d._user._user_state = 'error'
check('_route_user_api: error — None', d._route_user_api() is None)
d._user._user_state = 'connected'
d._user.user_api = None
check('_route_user_api: клиент None — None', d._route_user_api() is None)


# 3. send: бот-первым + фолбэк -----------------------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected')
d.api.exc_queue = []
r = d.op_send({'chat': 42, 'text': 'привет'})
check('send: бот успешен — вызов бота, account=bot',
      d.api.calls[0][0] == 'send_message'
      and r['account'] == 'bot' and r['message_id'] == 501
      and not d._user.user_api.calls)
rec = d._store.sent_log[-1]
check('send: журнал sent — метка account=bot', rec.get('account') == 'bot')

d.api.exc_queue = [TelegramError('Forbidden: bot was blocked', 403)]
r = d.op_send({'chat': 42, 'text': 'привет'})
check('send: 403 бота — фолбэк на аккаунт (account=user)',
      r['account'] == 'user' and r['message_id'] == 901
      and d._user.user_api.calls[0][0] == 'send_message')
check('send: фолбэк — аудит «маршрутизация» в логе',
      any('маршрутизация' in m for m in _LOGCAP.msgs))

d.api.exc_queue = [TelegramError('Bad Request: chat not found', 400)]
r = d.op_send({'chat': 42, 'text': 'привет'})
check('send: 400 (чат не найден) — фолбэк на аккаунт',
      r['account'] == 'user')
rec = d._store.sent_log[-1]
check('send: журнал sent — метка account=user', rec.get('account') == 'user')

d.api.exc_queue = [TelegramError('Too Many Requests', 429)]
n_user = len(d._user.user_api.calls)
try:
    d.op_send({'chat': 42, 'text': 'привет'})
    check('send: 429 — ошибка наверх, БЕЗ фолбэка', False)
except TelegramError:
    check('send: 429 — ошибка наверх, БЕЗ фолбэка',
          len(d._user.user_api.calls) == n_user)

d.api.exc_queue = [TelegramError('Forbidden', 403)]
d._user._user_state = 'error'
try:
    d.op_send({'chat': 42, 'text': 'привет'})
    check('send: клиент не подключён — ошибка бота наверх', False)
except TelegramError:
    check('send: клиент не подключён — ошибка бота наверх', True)
d._user._user_state = 'connected'


# 4. send: предмаршрутизация @username/+телефон ------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected')
r = d.op_send({'chat': '@someone', 'text': 'привет'})
check('send: @username — сразу аккаунт (бот не дёргался)',
      not d.api.calls and d._user.user_api.calls[0] == ('send_message',
                                                  '@someone', 'привет')
      and r['account'] == 'user')
r = d.op_send({'chat': '+79001234567', 'text': 'привет'})
check('send: +телефон — сразу аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][1] == '+79001234567')

d._user.user_api = None
try:
    d.op_send({'chat': '@someone', 'text': 'привет'})
    check('send: @username без клиента — честная ошибка', False)
except agentd.CommandError as e:
    check('send: @username без клиента — честная ошибка',
          '@username' in str(e) and 'не подключён' in str(e))


# 5. send_media: фолбэк и предмаршрутизация ----------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected')
r = d.op_send_media({'kind': 'photo', 'chat': 42, 'source': '/tmp/a.jpg',
                     'caption': 'подпись'})
check('send_media: бот успешен — account=bot',
      r['account'] == 'bot' and d.api.calls[0][0] == 'send_photo')
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_send_media({'kind': 'photo', 'chat': 42, 'source': '/tmp/a.jpg'})
check('send_media: 403 — фолбэк send_photo на аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'send_photo')
r = d.op_send_media({'kind': 'sticker', 'chat': '@someone',
                     'source': 'CAADAgOD'})
check('send_media: sticker + @username — предмаршрутизация',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'send_sticker')
rec = d._store.sent_log[-1]
check('send_media: журнал — метка account и media-тип',
      rec.get('account') == 'user' and rec.get('origin') == 'media')
# п175: новые kind'и — диспетч бота (имена методов обёрток)
for k in ('video', 'audio', 'animation'):
    d.op_send_media({'kind': k, 'chat': 42, 'source': f'x.{k}'})
    check(f'send_media: {k} — бот успешен (send_{k})',
          d.api.calls[-1] == ('send_' + k, 42, f'x.{k}'))
d.op_send_media({'kind': 'video_note', 'chat': 42, 'source': 'c.mp4'})
check('send_media: video_note — бот, подпись не передаётся',
      d.api.calls[-1] == ('send_video_note', 42, 'c.mp4'))
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_send_media({'kind': 'audio', 'chat': 42, 'source': 'a.mp3'})
check('send_media: audio 403 — фолбэк send_audio на аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'send_audio')
try:
    d.op_send_media({'kind': 'gif', 'chat': 42, 'source': 'x'})
    check('send_media: неизвестный тип — ошибка', False)
except agentd.CommandError:
    check('send_media: неизвестный тип — ошибка', True)


# 6. edit/delete/react/pin/unpin/forward -------------------------------------------

d = make_daemon(user=FakeUser(), user_state='connected')
r = d.op_edit({'chat': 42, 'mid': 7, 'text': 'правка'})
check('edit: бот успешен — account=bot',
      d.api.calls[0][0] == 'edit_message_text' and r['account'] == 'bot')
# медиа-сообщение: текст-правка отвергнута — caption-ветка БОТА (без фолбэка)
d.api.exc_queue = [TelegramError("message can't be edited", 400)]
r = d.op_edit({'chat': 42, 'mid': 8, 'text': 'правка'})
check('edit: caption-ошибка — edit_message_caption бота, account=bot',
      d.api.calls[-1][0] == 'edit_message_caption' and r['account'] == 'bot'
      and not any(c[0] == 'edit_message_text'
                  for c in d._user.user_api.calls))
# чужое сообщение бот не правит (403) — фолбэк на аккаунт
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_edit({'chat': 42, 'mid': 9, 'text': 'правка'})
check('edit: 403 — фолбэк edit_message_text на аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'edit_message_text')

d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_delete({'chat': 42, 'mid': 7})
check('delete: 403 — фолбэк delete_message на аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'delete_message')
d.api.exc_queue = []
r = d.op_delete({'chat': 42, 'mid': 8})
check('delete: бот успешен — account=bot, mark_deleted',
      r['account'] == 'bot')

r = d.op_react({'chat': 42, 'mid': 7, 'emoji': '👍'})
check('react: бот успешен — account=bot',
      d.api.calls[-1][0] == 'set_message_reaction' and r['account'] == 'bot')
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_react({'chat': 42, 'mid': 7, 'emoji': '👍'})
check('react: 403 — фолбэк на аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'set_message_reaction')
# react-аудит (запрос владельца 2026-12-22): строка в логе при
# КАЖДОЙ реакции — раньше успешная реакция ботом не оставляла
# следа в journal.log (виден был только фолбэк-маршрутизация)
_LOGCAP.msgs.clear()
d.api.exc_queue = []
r = d.op_react({'chat': 42, 'mid': 7, 'emoji': '👍'})
check('react: аудит — успех ботом залогирован',
      any('react: чат=42 сообщение=7 эмодзи=👍 аккаунт=bot' in m
          for m in _LOGCAP.msgs))
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_react({'chat': 42, 'mid': 8, 'emoji': '🔥'})
check('react: аудит — фолбэк на аккаунт залогирован',
      any('react: чат=42 сообщение=8 эмодзи=🔥 аккаунт=user' in m
          for m in _LOGCAP.msgs))

d.api.exc_queue = [TelegramError('Not enough rights', 403)]
r = d.op_pin({'chat': 42, 'mid': 7})
check('pin: 403 (нет прав) — фолбэк pin на аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('pin_chat_message', 42, 7))
r = d.op_unpin({'chat': 42, 'mid': 7})
check('unpin mid: бот успешен — account=bot',
      r['account'] == 'bot' and d.api.calls[-1][0] == 'unpin_chat_message')
r = d.op_unpin({'chat': 42, 'all': True})
check('unpin all: бот-метод, квитанция all=True',
      r.get('all') is True and d.api.calls[-1][0] == 'unpin_all_chat_messages')

d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_forward({'mode': 'forward', 'to': 43, 'from': 42, 'mid': 5})
check('forward: 403 — фолбэк forward_message на аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('forward_message', 42, 43, 5))
r = d.op_forward({'mode': 'forward', 'to': '@someone', 'from': 42,
                  'mid': 5})
check('forward: @username — предмаршрутизация (бот не дёргался)',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('forward_message', 42, '@someone', 5))
n_bot = len([c for c in d.api.calls if c[0] == 'copy_message'])
try:
    d.op_forward({'mode': 'copy', 'to': '@someone', 'from': 42, 'mid': 5})
    check('forward copy: @username — ошибка (copyMessage — Bot API)',
          False)
except agentd.CommandError as e:
    check('forward copy: @username — ошибка (copyMessage — Bot API)',
          'copyMessage' in str(e)
          and len([c for c in d.api.calls
                   if c[0] == 'copy_message']) == n_bot)


# 7. chats: единый список объектов чата + параметры поиска (п163/п164) -------------

inbox = [
    {'chat_id': 111, 'chat': 'Чат один', 'text': 'а'},
    {'chat_id': 111, 'chat': 'Чат один', 'text': 'б'},
    {'chat_id': 222, 'chat': 'Чат два', 'text': 'в'},
]
# cursor=2: непрочитано — 111:0, 222:1 (бот-стор); диалог 333:2


class OverlapUser(FakeUser):
    """Диалоги с чужим id (111) — дубликат бот-стора."""

    def get_dialogs(self, limit=50):
        self.calls.append(('get_dialogs', limit))
        return [{'id': 111, 'title': 'Чат один (аккаунт)',
                 'type': 'supergroup', 'unread': 5}]


d = make_daemon(user=FakeUser(), user_state='connected', inbox=inbox,
                cursor=2)
r = d.op_chats({})
by_id = {c['chat_id']: c for c in r['chats']}
check('chats: единый список — объекты с chat_id, сортировка по имени',
      [c['chat_id'] for c in r['chats']] == [333, 222, 111])
check('chats: source — бот-стор = bot, диалоги = user',
      by_id[111]['source'] == 'bot' and by_id[333]['source'] == 'user'
      and d._user.user_api.calls[-1][0] == 'get_dialogs')
check('chats: объект диалога — title/type/username',
      by_id[333]['title'] == 'Друг' and by_id[333]['type'] == 'private'
      and by_id[333]['username'] == 'friend'
      and by_id[111]['title'] == 'Чат один')
check('chats: unread — из диалога и сверх cursor бот-стора',
      by_id[333]['unread'] == 2 and by_id[222]['unread'] == 1
      and by_id[111]['unread'] == 0)
check('chats: query — подстрока в title (регистр не важен)',
      [c['chat_id'] for c in d.op_chats(
          {'query': 'ДРУГ'})['chats']] == [333])
check('chats: query — подстрока в username',
      [c['chat_id'] for c in d.op_chats(
          {'query': 'FRIEND'})['chats']] == [333])
check('chats: query — подстрока в chat_id',
      [c['chat_id'] for c in d.op_chats({'query': '33'})['chats']]
      == [333])
check('chats: query — несколько совпадений (title «чат»)',
      [c['chat_id'] for c in d.op_chats(
          {'query': 'чат'})['chats']] == [222, 111])
check('chats: type — фильтр по типу (объекты без типа отсеиваются)',
      [c['chat_id'] for c in d.op_chats(
          {'type': 'private'})['chats']] == [333])
check('chats: unread_only — только с непрочитанными',
      [c['chat_id'] for c in d.op_chats(
          {'unread_only': True})['chats']] == [333, 222])
check('chats: sort=unread — сначала непрочитанные',
      [c['chat_id'] for c in d.op_chats(
          {'sort': 'unread'})['chats']] == [333, 222, 111])
check('chats: sort=id — по chat_id возр.',
      [c['chat_id'] for c in d.op_chats({'sort': 'id'})['chats']]
      == [111, 222, 333])
check('chats: limit — потолок выдачи после сортировки',
      [c['chat_id'] for c in d.op_chats({'limit': 2})['chats']]
      == [333, 222])
for bad, kw in (('type', {'type': 'xyz'}), ('sort', {'sort': 'xyz'}),
                ('limit-строка', {'limit': 'abc'}),
                ('limit>200', {'limit': 300})):
    try:
        d.op_chats(kw)
        check(f'chats: некорректный {bad} — CommandError', False)
    except agentd.CommandError:
        check(f'chats: некорректный {bad} — CommandError', True)
d._user.user_api = None
r = d.op_chats({})
check('chats: без аккаунта — список только из бот-стора (source=bot)',
      [c['chat_id'] for c in r['chats']] == [222, 111]
      and all(c['source'] == 'bot' for c in r['chats']))
d2 = make_daemon(user=FakeUser(), user_state='connected', inbox=inbox,
                 cursor=2)
d2._user.user_api.exc_queue = [UserApiError('нет сети')]
r = d2.op_chats({})
check('chats: аккаунт недоступен — бот-часть честная, без диалогов',
      [c['chat_id'] for c in r['chats']] == [222, 111]
      and all(c['source'] == 'bot' for c in r['chats']))
d3 = make_daemon(user=OverlapUser(), user_state='connected', inbox=inbox,
                 cursor=2)
r = d3.op_chats({})
by_id = {c['chat_id']: c for c in r['chats']}
check('chats: дубликат схлопнут — source bot+user, title/type/unread '
      'из диалогов',
      len(r['chats']) == 2 and by_id[111]['source'] == 'bot+user'
      and by_id[111]['title'] == 'Чат один (аккаунт)'
      and by_id[111]['type'] == 'supergroup'
      and by_id[111]['unread'] == 5)


# 8. chat_history: live-ветка с аккаунта -------------------------------------------

store = FakeStore(rows=[])
d = make_daemon(user=FakeUser(), user_state='connected', store=store)
out = d.op_chat_history({'chat': 555, 'query': 'встречу'})
check('chat_history: чат вне стора — live-выгрузка с аккаунта',
      'источник: аккаунт владельца' in out
      and 'ответ про встречу' in out
      and d._user.user_api.calls[0] == ('export_history', 555, 200))
out = d.op_chat_history({'chat': 555})
check('chat_history: live без фильтров — окно = limit (50)',
      d._user.user_api.calls[-1] == ('export_history', 555, 50)
      and 'первое сообщение' in out)
out = d.op_chat_history({'chat': 555, 'author': '777'})
check('chat_history: live-фильтр author по ID',
      'ответ про встречу' in out and 'первое сообщение' not in out)
n_calls = len(d._user.user_api.calls)
out = d.op_chat_history({'chat': 555, 'media': 'any'})
check('chat_history: media-фильтр — live НЕ подключаем (стор-концепт)',
      'Ничего не найдено' in out
      and len(d._user.user_api.calls) == n_calls)
out = d.op_chat_history({'chat': 555, 'query': 'такой-фразы-нет'})
check('chat_history: live 0 — подсказка про поиск без chat',
      'Ничего не найдено' in out
      and 'без chat' in out and 'по всем чатам' in out)
out = d.op_chat_history({'query': 'встречу'})
check('chat_history: глобальный поиск 0 — подсказки нет (уже глобально)',
      'Ничего не найдено' in out and 'без chat' not in out)
d._user.user_api = None
out = d.op_chat_history({'chat': 555})
check('chat_history: без аккаунта — пустой стор-результат с подсказкой',
      'Ничего не найдено' in out and 'аккаунт владельца' not in out
      and 'без chat' in out)
d._user.user_api = FakeUser()
d._user.user_api.exc_queue = [UserApiError('Чат 555 не найден или недоступен')]
try:
    d.op_chat_history({'chat': 555})
    check('chat_history: ошибка выгрузки — CommandError честным текстом',
          False)
except agentd.CommandError as e:
    check('chat_history: ошибка выгрузки — CommandError честным текстом',
          'не найден' in str(e))


# 9. История чата: авторство исходящих ОТ АККАУНТА ----------------------------------

store = FakeStore(rows=[])
d = make_daemon(user=FakeUser(), user_state='connected', store=store)
d.api.exc_queue = [TelegramError('Forbidden', 403)]
d.op_send({'chat': 42, 'text': 'из аккаунта'})
recs = [r for r in store.records]
check('история: исходящее от аккаунта — автор владелец (не бот)',
      len(recs) == 1 and recs[0].get('author') == 'Тест'
      and recs[0].get('author_id') == '777'
      and recs[0].get('account') == 'user')
d.api.exc_queue = []
d.op_send({'chat': 42, 'text': 'от бота'})
recs = store.records
check('история: исходящее от бота — автор бот, без поля account',
      recs[-1].get('author') == 'ТестБот'
      and 'account' not in recs[-1])


# 10. get_dialogs: демо-клиент ------------------------------------------------------

m = MockUserApi()
check('MockUserApi.get_dialogs: демо-диалоги',
      len(m.get_dialogs()) == 2
      and m.get_dialogs()[0]['id'] == 333333333
      and m.get_dialogs(limit=1)[0]['unread'] == 2)


# 11. Внутренний выбор аккаунта по чату назначения (п165,
#     решение владельца 2026-12-28: параметр account УБРАН) ---------

_schemas = {t['function']['name']: t['function']['parameters']['properties']
            for t in agentd.HARNESS_TOOL_SCHEMAS}
check('схема: account больше нет у send/send_media/forward',
      all('account' not in _schemas.get(n, {})
          for n in ('send', 'send_media', 'forward')))

# Личка бота с владельцем — от бота
d = make_daemon(user=FakeUser(), user_state='connected', owner_id=42)
r = d.op_send({'chat': 42, 'text': 'привет'})
check('маршрут: личка владельца — от бота',
      d.api.calls[-1][0] == 'send_message' and r['account'] == 'bot'
      and not d._user.user_api.calls)

# Группы: бот состоит — от бота; не состоит — от аккаунта
store = FakeStore(sides_map={'-1001111': (True, True),    # бот состоит
                             '-1002222': (False, True)})  # бота нет
d = make_daemon(user=FakeUser(), user_state='connected', store=store)
r = d.op_send({'chat': -1001111, 'text': 'в группу'})
check('маршрут: группа, куда бот добавлен — от бота',
      d.api.calls[-1][0] == 'send_message' and r['account'] == 'bot')
r = d.op_send({'chat': -1002222, 'text': 'в группу'})
check('маршрут: группа не из бот-зоны — от аккаунта',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'send_message')

# Личный чат: чат владельца приоритетнее чата бота (Prince-кейс:
# одно число — два разговора: бот↔Принц и владелец↔Принц)
store = FakeStore(sides_map={'555': (True, True),     # оба знают
                             '666': (True, False),    # только бот
                             '777': (False, False)})  # демон не знает
d = make_daemon(user=FakeUser(), user_state='connected', store=store)
r = d.op_send({'chat': 555, 'text': 'Принцу'})
check('маршрут: чат владельца с человеком — от аккаунта (приоритет '
      'над чатом бота)',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'send_message')
r = d.op_send({'chat': 666, 'text': 'незнакомцу'})
check('маршрут: чат бота с человеком (у владельца нет) — от бота',
      r['account'] == 'bot' and d.api.calls[-1][0] == 'send_message')
r = d.op_send({'chat': 777, 'text': 'незнакомый чат'})
check('маршрут: демон о чате не знает — бот первый (auto)',
      r['account'] == 'bot')
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_send({'chat': 777, 'text': 'незнакомый чат'})
check('маршрут: auto — 403 бота фолбэк на аккаунт (как §5.2)',
      r['account'] == 'user')

# Зона аккаунта без клиента — честная ошибка
d = make_daemon(user=None, user_state='disabled', store=store)
try:
    d.op_send({'chat': 555, 'text': 'Принцу'})
    check('маршрут: зона аккаунта без клиента — честная ошибка', False)
except agentd.CommandError as e:
    check('маршрут: зона аккаунта без клиента — честная ошибка',
          'не подключён' in str(e))

# send_media/forward — та же маршрутизация
d = make_daemon(user=FakeUser(), user_state='connected', store=store)
r = d.op_send_media({'kind': 'photo', 'chat': 555,
                     'source': '/tmp/a.jpg'})
check('send_media: чат владельца — от аккаунта',
      r['account'] == 'user'
      and d._user.user_api.calls[-1][0] == 'send_photo')
r = d.op_send_media({'kind': 'photo', 'chat': 666,
                     'source': '/tmp/a.jpg'})
check('send_media: чат бота — от бота',
      r['account'] == 'bot' and d.api.calls[-1][0] == 'send_photo')
r = d.op_forward({'mode': 'forward', 'to': 555, 'from': 666, 'mid': 5})
check('forward: чат владельца — от аккаунта',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('forward_message', 666, 555, 5))
try:
    d.op_forward({'mode': 'copy', 'to': 555, 'from': 666, 'mid': 5})
    check('forward copy: чат зоны аккаунта — ошибка (copy только бот)',
          False)
except agentd.CommandError as e:
    check('forward copy: чат зоны аккаунта — ошибка (copy только бот)',
          'copyMessage' in str(e))

# Кнопки: зона аккаунта — ошибка; бот-зона — отправка ботом
try:
    d.op_send({'chat': 555, 'text': '1) Да', 'buttons': ['1']})
    check('send: кнопки в чат зоны аккаунта — ошибка', False)
except agentd.CommandError as e:
    check('send: кнопки в чат зоны аккаунта — ошибка',
          'только от бота' in str(e))
r = d.op_send({'chat': 666, 'text': '1) Да 2) Нет',
               'buttons': ['1', '2']})
check('send: кнопки в чат бота — отправлено ботом',
      r['account'] == 'bot' and d.api.calls[-1][0] == 'send_message')

# Фолбэк-страховка бот-зоны: бот выбит из группы (400) — аккаунт
d = make_daemon(user=FakeUser(), user_state='connected',
                store=FakeStore(sides_map={'-1003333': (True, False)}))
d.api.exc_queue = [TelegramError('Bad Request: chat not found', 400)]
r = d.op_send({'chat': -1003333, 'text': 'проверка'})
check('маршрут: бот-зона, бот не может (400) — фолбэк на аккаунт',
      r['account'] == 'user')

# Пометка аккаунта в карточке подтверждения (_route_note)
check('пометка: бот — «от бота»',
      agentd.AgentDaemon._route_note('bot') == 'от бота')
check('пометка: аккаунт — «от аккаунта владельца»',
      agentd.AgentDaemon._route_note('user')
      == 'от аккаунта владельца')
check('пометка: auto — бот первый с фолбэком',
      'при недоступности' in agentd.AgentDaemon._route_note('auto'))


# 12. п172: «Избранное» (chat_id 0) во тулах + перевод назначения -------------------
#      Живой кейс 2026-12-30: forward из Избранного в личку бота с
#      владельцем — фолбэк на аккаунт получал тот же id и пересылал
#      в свой self-чат вместо диалога с ботом. п172: from=0 — сразу
#      аккаунт (бот не дёргается); назначение лички бота с владельцем
#      переводится в контур аккаунта (peer = id бота); остальные тулы
#      чат 0 обрабатывают без round-tripa к боту.

# 12.1 _bot_else_user: chat 0 — сразу аккаунт, бот не дёргается
d = make_daemon(user=FakeUser(), user_state='connected', owner_id=42)
r = d.op_react({'chat': 0, 'mid': 7, 'emoji': '👍'})
check('react: chat 0 — сразу аккаунт (бот не вызывался)',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('set_message_reaction', 0, 7,
                                         '👍')
      and not d.api.calls)
# строка '0' (модель шлёт строкой) — то же
r = d.op_react({'chat': '0', 'mid': 8, 'emoji': '🔥'})
check('react: chat "0" (строка) — сразу аккаунт',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('set_message_reaction', '0', 8,
                                         '🔥'))
# нет аккаунта — честная ошибка
d = make_daemon(user=None, user_state='disabled', owner_id=42)
try:
    d.op_react({'chat': 0, 'mid': 7, 'emoji': '👍'})
    check('react: chat 0, нет аккаунта — ошибка', False)
except agentd.CommandError as e:
    check('react: chat 0, нет аккаунта — ошибка',
          'Избранное' in str(e) and not d.api.calls)

# 12.2 forward: from=0 — сразу аккаунт + перевод назначения
d = make_daemon(user=FakeUser(), user_state='connected', owner_id=42)
# to=42 — личка бота с владельцем: в контуре аккаунта это self-чат,
# цель — диалог аккаунта с ботом (peer = id бота; _bot_me в
# make_daemon: id 555000)
r = d.op_forward({'mode': 'forward', 'to': 42, 'from': 0,
                  'mid': 188385})
check('forward: from=0, to=личка владельца — цель на id бота, бот не '
      'дёргался',
      r['account'] == 'user' and r['chat_id'] == 42
      and d._user.user_api.calls[-1] == ('forward_message', 0, 555000,
                                         188385)
      and not d.api.calls)
# to — не личка владельца: перевод не нужен
r = d.op_forward({'mode': 'forward', 'to': 43, 'from': '0', 'mid': 5})
check('forward: from=0, to=43 — цель как есть',
      d._user.user_api.calls[-1] == ('forward_message', '0', 43, 5))
# to — @username: как есть (Bot API так не адресует, аккаунт — да)
r = d.op_forward({'mode': 'forward', 'to': '@someone', 'from': 0,
                  'mid': 5})
check('forward: from=0, to=@username — как есть',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('forward_message', 0, '@someone',
                                         5))
# нет аккаунта — честная ошибка
d = make_daemon(user=None, user_state='disabled', owner_id=42)
try:
    d.op_forward({'mode': 'forward', 'to': 43, 'from': 0, 'mid': 5})
    check('forward: from=0, нет аккаунта — ошибка', False)
except agentd.CommandError as e:
    check('forward: from=0, нет аккаунта — ошибка',
          'Избранное' in str(e) and not d.api.calls)
# copy + from=0 — ошибка (у аккаунта аналога copyMessage нет)
d = make_daemon(user=FakeUser(), user_state='connected', owner_id=42)
try:
    d.op_forward({'mode': 'copy', 'to': 43, 'from': 0, 'mid': 5})
    check('forward copy: from=0 — ошибка (аналога у аккаунта нет)',
          False)
except agentd.CommandError as e:
    check('forward copy: from=0 — ошибка (аналога у аккаунта нет)',
          'аналога' in str(e) or 'copyMessage' in str(e))

# 12.3 forward: фолбэк на аккаунт (бот 403) — назначение переводится
d = make_daemon(user=FakeUser(), user_state='connected', owner_id=42)
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_forward({'mode': 'forward', 'to': 42, 'from': 43, 'mid': 5})
check('forward: фолбэк, to=личка владельца — цель на id бота',
      r['account'] == 'user'
      and d.api.calls[0] == ('forward_message', 43, 42, 5)
      and d._user.user_api.calls[-1] == ('forward_message', 43, 555000,
                                         5))
# фолбэк, to — не личка: перевод не нужен (существующие тесты §6
# покрыты owner_id=None — там перевод не срабатывает)
d = make_daemon(user=FakeUser(), user_state='connected')
d.api.exc_queue = [TelegramError('Forbidden', 403)]
r = d.op_forward({'mode': 'forward', 'to': 43, 'from': 42, 'mid': 5})
check('forward: фолбэк, чужой чат — цель как есть',
      d._user.user_api.calls[-1] == ('forward_message', 42, 43, 5))

# 12.4 _account_dst
d = make_daemon(owner_id=42)
check('_account_dst: личка владельца — id бота',
      d._account_dst(42, 'x') == 555000)
check('_account_dst: строка "42" — id бота',
      d._account_dst('42', 'x') == 555000)
check('_account_dst: чужой чат — как есть',
      d._account_dst(43, 'x') == 43)
check('_account_dst: группа — как есть',
      d._account_dst(-100123, 'x') == -100123)
check('_account_dst: @username — как есть',
      d._account_dst('@someone', 'x') == '@someone')
check('_account_dst: нет owner_id — как есть',
      make_daemon()._account_dst(42, 'x') == 42)

# 12.5 typing: chat 0 — индикатор от аккаунта
d = make_daemon(user=FakeUser(), user_state='connected')
r = d.op_typing({'chat': 0})
check('typing: chat 0 — индикатор от аккаунта (бот не вызывался)',
      r.get('account') == 'user'
      and d._user.user_api.calls[-1] == ('send_chat_action', 0, 'typing')
      and not d.api.calls)
d = make_daemon(user=None, user_state='disabled')
try:
    d.op_typing({'chat': '0'})
    check('typing: chat 0, нет аккаунта — ошибка', False)
except agentd.CommandError as e:
    check('typing: chat 0, нет аккаунта — ошибка',
          'Избранное' in str(e))

# 12.6 chat_members/pinned/unpin-all: chat 0 — честные ошибки;
#      unpin mid — через аккаунт (_bot_else_user)
d = make_daemon(user=FakeUser(), user_state='connected')
try:
    d.op_chat_members({'chat': 0})
    check('chat_members: chat 0 — ошибка (self-чат)', False)
except agentd.CommandError as e:
    check('chat_members: chat 0 — ошибка (self-чат)',
          'участников' in str(e))
try:
    d.op_pinned({'chat': 0})
    check('pinned: chat 0 — ошибка', False)
except agentd.CommandError as e:
    check('pinned: chat 0 — ошибка', 'Избранное' in str(e))
try:
    d.op_unpin({'chat': 0, 'all': True})
    check('unpin all: chat 0 — ошибка', False)
except agentd.CommandError as e:
    check('unpin all: chat 0 — ошибка', 'Избранное' in str(e))
r = d.op_unpin({'chat': 0, 'mid': 7})
check('unpin mid: chat 0 — от аккаунта (бот не вызывался)',
      r['account'] == 'user'
      and d._user.user_api.calls[-1] == ('unpin_chat_message', 0, 7)
      and not d.api.calls)

# 12.7 очередь (send_later): chat 0 — доставка от аккаунта
class _FakeSched:
    """Планировщик: заготовленные сработавшие задания + журнал
    confirm_delivered."""

    def __init__(self, jobs):
        self.jobs = list(jobs)
        self.confirmed = []

    def tick(self):
        jobs, self.jobs = self.jobs, []
        return jobs

    def confirm_delivered(self, jid, ok):
        self.confirmed.append((jid, ok))


d = make_daemon(user=FakeUser(), user_state='connected')
d._rt_save_queue = lambda: None
rec = {'chat': '0', 'text': 'заметка', 'send_at': 0, 'tries': 0}
d._run.queue = [rec]
d._queue_tick()
check('очередь: chat 0 — доставка от аккаунта (бот не вызывался)',
      d._user.user_api.calls[-1][:2] == ('send_message', '0')
      and not d._run.queue and not d.api.calls)
# нет аккаунта — попытка засчитана, запись осталась (повтор)
d = make_daemon(user=None, user_state='disabled')
d._rt_save_queue = lambda: None
rec = {'chat': 0, 'text': 'заметка', 'send_at': 0, 'tries': 0}
d._run.queue = [rec]
d._queue_tick()
check('очередь: chat 0, нет аккаунта — tries+=1, запись осталась',
      rec.get('tries') == 1 and len(d._run.queue) == 1)

# 12.8 планировщик (schedule text): chat 0 — доставка от аккаунта
d = make_daemon(user=FakeUser(), user_state='connected')
sched = _FakeSched([{'id': 1, 'type': 'text', 'chat': '0',
                     'text': 'напоминание'}])
d._store.scheduler = sched
d._schedule_tick()
check('планировщик: chat 0 — доставка от аккаунта, подтверждено',
      d._user.user_api.calls[-1][0] == 'send_message'
      and d._user.user_api.calls[-1][1] == '0'
      and sched.confirmed == [(1, True)] and not d.api.calls)
# нет аккаунта — задание осталось активным (confirm False)
d = make_daemon(user=None, user_state='disabled')
sched = _FakeSched([{'id': 2, 'type': 'text', 'chat': 0,
                     'text': 'напоминание'}])
d._store.scheduler = sched
d._schedule_tick()
check('планировщик: chat 0, нет аккаунта — confirm(False)',
      sched.confirmed == [(2, False)] and not d.api.calls)


# --- итог ------------------------------------------------------------------------

print(f'\nвсего: {TOTAL}, провалов: {len(FAILED)}')
if FAILED:
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

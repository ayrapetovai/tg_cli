# -*- coding: utf-8 -*-
"""Юнит-тесты логирования служебных событий жизни чатов (п102,
решения владельца 2026-12-25).

Решения владельца: охват — все режимы (bot — апдейты Bot API, user —
Telethon ChatAction); служебные сообщения в chat_history НЕ писать;
lifecycle-блок в agent status не нужен; «chat not found» при
отправке — отдельная пометка в журнале.

Покрытие (стабы, без сети и Telethon-клиента):
  * _service_event (bot): my_chat_member (добавлен/исключён/
    ограничен/вышел/создан/права; без смены статуса — None);
    message со служебными полями (состав, миграция, создание
    группы); обычный текст и прочие апдейты — None;
  * _process_updates: служебные события → журнал (INFO/WARNING),
    inbox и конвейер не затрагиваются; обычный поток сообщений
    не сломан;
  * user-режим: _on_chat_action пушит только события состава/
    создания; _user_drain_once логирует chat_action НЕЗАВИСИМО от
    chat_history (в историю не пишет — решение владельца);
    _chat_action_log: свой аккаунт (WARNING) vs прочие участники
    (INFO), создание, не-составные события — None;
  * «chat not found»: _chat_not_found; _send_answer — пометка один
    раз; _queue_tick — пометка один раз на запись; _schedule_tick —
    пометка.

Запуск: python tests/test_service_events.py (cwd не важен).
"""
import json
import logging
import os
import queue as _queue
import shutil
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (прецедент test_harness_send_retry.py):
# MemoryStore вместо keyring ОС; токен демона — инъекция в хранилище
# процесса (plaintext в config.json не читается, п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli import secrets_store
from tg_cli.agentd_updates import _chat_action_log, _service_event
from tg_cli.api import TelegramError
from tg_cli.config import Config
from tg_cli.user_api import UserApi

secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_service_events'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# ---- захват журнала (демоны пишут в логгер _get_log()) --------------

_LOGG = agentd._get_log()
_OLD_LEVEL = _LOGG.level


class _LogCap(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


class _capture:
    """Контекст захвата: уровень INFO (в тест-процессе setup_logging
    не вызывался — уровень WARNING отсёк бы INFO до хендлеров)."""

    def __enter__(self):
        self.cap = _LogCap()
        _LOGG.addHandler(self.cap)
        _LOGG.setLevel(logging.INFO)
        return self.cap

    def __exit__(self, *a):
        _LOGG.removeHandler(self.cap)
        _LOGG.setLevel(_OLD_LEVEL)


def _msgs(cap, level=None):
    return [r.getMessage() for r in cap.records
            if level is None or r.levelno == level]


# ---- 1. _service_event (bot): разбор апдейтов -----------------------

def _mcm(new, old=None, cid=-100111, title='Группа'):
    """Апдейт my_chat_member."""
    return {'update_id': 1, 'my_chat_member': {
        'chat': {'id': cid, 'type': 'supergroup', 'title': title},
        'from': {'id': 999, 'first_name': 'Админ'},
        'date': 1700000000,
        'new_chat_member': {'status': new,
                            'user': {'id': 42, 'first_name': 'Бот'}},
        'old_chat_member': {'status': old}}}


def _msg(**fields):
    """Апдейт message со служебными полями."""
    m = {'message_id': 5, 'date': 1700000000,
         'chat': {'id': -100111, 'type': 'supergroup',
                  'title': 'Группа'}}
    m.update(fields)
    return {'update_id': 2, 'message': m}


r = _service_event(_mcm('member', 'left'))
check('my_chat_member: добавлен — INFO «бот добавлен в чат»',
      r is not None and r[0] == 'info'
      and 'бот добавлен в чат' in r[1] and 'чат=-100111' in r[1]
      and "имя='Группа'" in r[1])
r = _service_event(_mcm('kicked', 'member'))
check('my_chat_member: исключён — WARNING',
      r is not None and r[0] == 'warning' and 'бот исключён из чата'
      in r[1])
r = _service_event(_mcm('restricted', 'member'))
check('my_chat_member: ограничен — WARNING',
      r is not None and r[0] == 'warning' and 'бот ограничен' in r[1])
r = _service_event(_mcm('left', 'member'))
check('my_chat_member: вышел — INFO',
      r is not None and r[0] == 'info' and 'бот вышел из чата' in r[1])
r = _service_event(_mcm('created'))
check('my_chat_member: создан — INFO',
      r is not None and r[0] == 'info' and 'чат создан' in r[1])
r = _service_event(_mcm('administrator', 'member'))
check('my_chat_member: смена прав — INFO «права бота»',
      r is not None and r[0] == 'info'
      and 'права бота: administrator' in r[1])
check('my_chat_member: статус не сменился — None (шум)',
      _service_event(_mcm('member', 'member')) is None)
check('my_chat_member: без статуса — None',
      _service_event(_mcm(None)) is None)

r = _service_event(_msg(new_chat_members=[
    {'id': 555, 'first_name': 'Новый', 'last_name': 'Участник'}]))
check('message: участник пришёл — INFO с именем',
      r is not None and r[0] == 'info'
      and 'участник(и) пришли: Новый Участник' in r[1])
r = _service_event(_msg(left_chat_member={'id': 555,
                                          'first_name': 'Бывший'}))
check('message: участник вышел — INFO с именем',
      r is not None and r[0] == 'info'
      and 'участник вышел: Бывший' in r[1])
r = _service_event(_msg(migrate_to={'id': -100222}))
check('message: миграция на новый чат — INFO',
      r is not None and r[0] == 'info'
      and 'мигрирует на чат=-100222' in r[1])
r = _service_event(_msg(migrate_from={'id': -100111}))
check('message: миграция со старого чата — INFO',
      r is not None and r[0] == 'info'
      and 'мигрировал с чата=-100111' in r[1])
r = _service_event(_msg(supergroup_chat_created=True))
check('message: группа создана — INFO',
      r is not None and r[0] == 'info' and 'группа создана' in r[1])
r = _service_event(_msg(text='обычный текст'))
check('message: обычный текст — None (не служебное)', r is None)
check('прочие апдейты — None',
      _service_event({'update_id': 3}) is None
      and _service_event({'update_id': 4, 'callback_query': {
          'id': '1'}}) is None
      and _service_event({}) is None)

# ---- 2. _process_updates: ветка до фильтра _agent_msg ---------------


def _bare(cap_log):
    """Голый демон (__new__): атрибуты, которые трогает
    _process_updates (служебная ветка + конвейер сообщения)."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d._counters.offset = 0
    d.lock = threading.RLock()
    d._counters.raw_ring = deque()
    d.log = cap_log
    d._guards.banned = set()
    d._run.filt_allow = {'777'}
    d._guards.strangers = {}
    d._run.owner_id = '42'
    d._guards.spam_windows = {}
    d._guards.spam_drops = {}
    d._counters.media_index = {}
    d._inbox.inbox = []
    d._inbox.inbox_bytes = 0
    d._inbox.received = 0
    d._inbox.dropped = 0
    d._inbox.cursor = 0
    d.cond = threading.Condition(d.lock)   # cond делит лок демона
    d._store._chathistory = None
    d._ui._poll_kb = {}          # п119: реестр опросных клавиатур
    d._core.harness = None
    d.cfg = SimpleNamespace(spam_max_per_min=None,
                            inbox_max_messages=0, inbox_max_mb=0)
    return d


with _capture() as cap:
    d = _bare(_LOGG)
    n = d._process_updates([_mcm('kicked', 'member')])
    warns = _msgs(cap, logging.WARNING)
    check('конвейер: исключение бота → WARNING в журнале',
          n == 1 and len(warns) == 1
          and 'событие=бот исключён из чата' in warns[0])
    check('конвейер: служебное не попадает в inbox',
          d._inbox.inbox == [] and d._inbox.received == 0 and d._counters.offset == 2)
    cap.records.clear()
    n = d._process_updates([_msg(new_chat_members=[
        {'id': 555, 'first_name': 'Новый'}])])
    infos = _msgs(cap, logging.INFO)
    check('конвейер: состав → INFO в журнале, inbox не тронут',
          n == 1 and len(infos) == 1
          and 'участник(и) пришли: Новый' in infos[0]
          and d._inbox.inbox == [])
    cap.records.clear()
    n = d._process_updates([{'update_id': 9, 'message': {
        'message_id': 7, 'date': 1700000001,
        'chat': {'id': 777, 'type': 'private', 'first_name': 'Гость'},
        'from': {'id': 777, 'first_name': 'Гость'},
        'text': 'привет'}}])
    check('конвейер: обычный поток не сломан (сообщение в inbox)',
          n == 1 and len(d._inbox.inbox) == 1 and d._inbox.received == 1
          and d._inbox.inbox[0].get('text') == 'привет'
          and not _msgs(cap))

# ---- 3. user-режим: ChatAction → очередь → журнал -------------------


class FakeDrain:
    """UserApi: drain_queue отдаёт заготовленный список (одноразово)."""

    def __init__(self, items=None):
        self._items = list(items or [])

    def drain_queue(self):
        out = self._items
        self._items = []
        return out


# 3a. _on_chat_action: пуш только событий состава/создания
obj = object.__new__(UserApi)
obj._rt = SimpleNamespace(queue=_queue.Queue(), update_id=0,
                          entity_names={-100222: 'Тестовая группа'})


def _ev(**kw):
    base = {'chat_id': -100222, 'user_ids': [], 'user_joined': False,
            'user_added': False, 'user_left': False,
            'user_kicked': False, 'created': False, 'new_title': None}
    base.update(kw)
    return SimpleNamespace(**base)


obj._on_chat_action(_ev(user_kicked=True, user_ids=[473734258]))
items = obj.drain_queue()
check('_on_chat_action: исключение → очередь «chat_action»',
      len(items) == 1 and 'chat_action' in items[0]
      and items[0]['chat_action']['chat_id'] == -100222
      and items[0]['chat_action']['chat'] == 'Тестовая группа'
      and items[0]['chat_action']['kicked'] is True)
obj._on_chat_action(_ev())   # закрепление/тема/фото — не состав
check('_on_chat_action: не-составное событие — не пушится',
      obj.drain_queue() == [])
obj._on_chat_action(SimpleNamespace(chat_id=None))   # крах не допустим
check('_on_chat_action: без chat_id — молча (соединение не роняет)',
      obj.drain_queue() == [])


def _drain_daemon(items, store=None, mirror=True, user_info=None):
    """Голый демон для _user_drain_once (прецедент test_user_mirror)."""
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d._user.user_api = FakeDrain(items)
    d._store._chathistory = store
    d.lock = threading.RLock()
    d._user._user_drained = 0
    d._user._user_info = user_info
    d.cfg = SimpleNamespace(harness_mirror_user_chats=mirror)
    d.log = _LOGG
    return d


class FakeStore:
    def __init__(self):
        self.records = []

    def record(self, d):
        self.records.append(d)

    def has(self, chat, mid):
        return False


def _ca(cid=-100222, title='Тестовая группа', uids=(473734258,),
        **flags):
    p = {'chat_id': cid, 'chat': title, 'user_ids': list(uids),
         'joined': False, 'added': False, 'left': False,
         'kicked': False, 'created': False}
    p.update(flags)
    return {'update_id': 1, 'date': 1700000000, 'chat_action': p}


with _capture() as cap:
    store = FakeStore()
    d = _drain_daemon(
        [_ca(kicked=True),
         _ca(uids=(111, 222), joined=True)],
        store=store,
        user_info={'id': 473734258})
    n = d._user_drain_once()
    warns = _msgs(cap, logging.WARNING)
    infos = _msgs(cap, logging.INFO)
    check('дренаж: свой аккаунт исключён → WARNING',
          n == 2 and len(warns) == 1
          and 'аккаунт исключён из чата' in warns[0]
          and "имя='Тестовая группа'" in warns[0])
    check('дренаж: чужой участник пришёл → INFO',
          len(infos) == 1 and 'участник пришёл сам: 111, 222'
          in infos[0])
    check('дренаж: служебное НЕ пишется в chat_history',
          store.records == [] and d._user._user_drained == 2)
    cap.records.clear()
    d = _drain_daemon([_ca(left=True)], store=None,
                      user_info={'id': 473734258})
    d._user_drain_once()
    check('дренаж: журнал пишется независимо от chat_history',
          len(_msgs(cap, logging.WARNING)) == 1
          and 'покинул чат' in _msgs(cap, logging.WARNING)[0])
    cap.records.clear()
    d = _drain_daemon([_ca(kicked=True)], store=FakeStore(),
                      mirror=False, user_info={'id': 473734258})
    d._user_drain_once()
    check('дренаж: зеркало выключено — журнал всё равно пишется',
          len(_msgs(cap, logging.WARNING)) == 1)

# 3c. _chat_action_log: юнит
r = _chat_action_log({'chat_id': -1, 'user_ids': [42], 'kicked': True},
                     42)
check('_chat_action_log: свой аккаунт исключён — WARNING',
      r is not None and r[0] == 'warning' and 'аккаунт исключён'
      in r[1])
r = _chat_action_log({'chat_id': -1, 'user_ids': [7], 'kicked': True},
                     42)
check('_chat_action_log: чужой исключён — INFO с ids',
      r is not None and r[0] == 'info' and 'участник исключён: 7'
      in r[1])
r = _chat_action_log({'chat_id': -1, 'user_ids': [42], 'left': True},
                     42)
check('_chat_action_log: свой вышел — WARNING (источник не различает)',
      r is not None and r[0] == 'warning'
      and 'вышел или исключён' in r[1])
r = _chat_action_log({'chat_id': -1, 'user_ids': [42], 'joined': True},
                     42)
check('_chat_action_log: свой аккаунт пришёл — INFO',
      r is not None and r[0] == 'info' and 'аккаунт пришёл сам'
      in r[1])
r = _chat_action_log({'chat_id': -1, 'created': True, 'chat': 'Новый'},
                     None)
check('_chat_action_log: чат создан — INFO',
      r is not None and r[0] == 'info' and 'чат создан' in r[1])
check('_chat_action_log: не-составное/пустое — None',
      _chat_action_log({'chat_id': -1}, 42) is None
      and _chat_action_log({'user_ids': [1], 'kicked': True}, 42)
      is None
      and _chat_action_log(None, 42) is None)
r = _chat_action_log({'chat_id': -1, 'user_ids': [42], 'kicked': True},
                     None)
check('_chat_action_log: my_id неизвестен — WARNING не ставится '
      '(INFO чужого)',
      r is not None and r[0] == 'info')

# ---- 4. «chat not found» — отдельная пометка -------------------------

check('_chat_not_found: «chat not found» — True; прочее — False',
      agentd._chat_not_found(TelegramError('Bad Request: chat not found'))
      and not agentd._chat_not_found(
          TelegramError('Bad Request: wrong chat identifier')))

_cfg_n = [0]
_real_sleep = time.sleep
slept = []


def make_daemon(api):
    """Реальный демон на стабах (прецедент test_harness_send_retry):
    свой подкаталог — runtime.db не пересекается между секциями."""
    _cfg_n[0] += 1
    dd = TMP / f'cfg{_cfg_n[0]}'
    dd.mkdir(parents=True, exist_ok=True)
    p = dd / 'cfg.json'
    p.write_text(json.dumps(
        {'token': 'x',
         'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}},
        ensure_ascii=False), encoding='utf-8')
    ctx = SimpleNamespace(config=Config(p), api=api)
    return agentd.AgentDaemon(ctx, None, 'open')


class GoneAPI:
    """send_message всегда падает «chat not found»."""

    def __init__(self):
        self.calls = 0

    def send_message(self, chat, text, **kw):
        self.calls += 1
        raise TelegramError('Bad Request: chat not found')

    def send_chat_action(self, chat):
        return True


time.sleep = lambda s: slept.append(s)
try:
    with _capture() as cap:
        d = make_daemon(GoneAPI())
        ok = d._send_answer('100', 'ответ')
        warns = [m for m in _msgs(cap, logging.WARNING)
                 if 'chat not found' in m]
        errs = [m for m in _msgs(cap, logging.ERROR)
                if 'chat not found' in m]
        check('_send_answer: пометка «chat not found» — один раз '
              '(первая попытка)',
              ok is False and len(warns) == 1
              and 'чат, вероятно, удалён или бот исключён' in warns[0]
              and len(errs) == agentd.HARNESS_SEND_RETRIES)
        check('_send_answer: фолбэк в очередь — запись на месте',
              len(d._run.queue) == 1)

    with _capture() as cap:
        d = make_daemon(GoneAPI())
        d._run.queue.append({'send_at': time.time() - 1, 'chat': '100',
                        'text': 'x', 'kwargs': {}, 'tries': 1})
        d._queue_tick()
        rec = d._run.queue[0]
        warns = [m for m in _msgs(cap, logging.WARNING)
                 if 'chat not found' in m]
        check('_queue_tick: пометка при «chat not found» (tries+1)',
              len(warns) == 1 and rec.get('tries') == 2
              and rec.get('gone') is True and 'очередь' in warns[0])
        d._run.queue[0]['send_at'] = time.time() - 1
        d._queue_tick()
        warns = [m for m in _msgs(cap, logging.WARNING)
                 if 'chat not found' in m]
        check('_queue_tick: повтор — без второй пометки (флаг на записи)',
              len(warns) == 1)

    with _capture() as cap:
        d = make_daemon(GoneAPI())

        class FakeScheduler:
            def __init__(self):
                self.confirmed = []

            def tick(self):
                return [{'id': 'j1', 'type': 'text',
                         'text': 'напоминание', 'chat': '100'}]

            def confirm_delivered(self, job_id, ok):
                self.confirmed.append((job_id, ok))

        d._store.scheduler = FakeScheduler()
        d._schedule_tick()
        warns = [m for m in _msgs(cap, logging.WARNING)
                 if 'chat not found' in m]
        check('_schedule_tick: пометка при «chat not found»',
              len(warns) == 1 and 'планировщик' in warns[0]
              and d._store.scheduler.confirmed == [('j1', False)])
finally:
    time.sleep = _real_sleep

shutil.rmtree(TMP, ignore_errors=True)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
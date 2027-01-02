# -*- coding: utf-8 -*-
"""Юнит-тесты аудита по условиям использования Telegram API
(PROPOSALS.md п73, решение владельца 2026-12-20).

Проверяет:
  * 73.1: дефолт throttle 3/10 (пустой конфиг); явные 0/0 сохраняются;
    warning демона при user-режиме и throttle 0/0 (п135: dual-режим
    тоже; и отсутствие — иначе);
  * 73.2: ttl-метка в message_to_dict (user_api) и проброс в
    _agent_msg; chat_history пропускает ttl-сообщение (решение
    владельца: не персистить, в памяти оставить — для текущего хода
    сообщение видно LLM);
  * 73.3: TelegramError.retry_after — парсится из 429-payload (_parse
    и _open/HTTPError); _fail уважает паузу. Ретрай _send_answer —
    test_harness_send_retry.py секция E.
  * аудит п73: дефолт harness.base_url — локальный endpoint
    (решение владельца 2026-12-20).

Запуск: python test_tos_p73.py (cwd не важен).
"""
import io
import json
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.api import TelegramApi, TelegramError
from tg_cli.config import Config, HARNESS_DEFAULTS
from tg_cli.user_api import message_to_dict
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

# telethon (п77): message_to_dict (секция 6) требует Telethon — без него
# файл пропускается, регрессия не краснеет целиком (полный прогон:
# pip install -r requirements-dev.txt)
try:
    import telethon  # noqa: F401
except ImportError:
    print('SKIP: telethon не установлен — тесты пропущены '
          '(pip install -r requirements-dev.txt)')
    sys.exit(0)

TMP = Path(tempfile.gettempdir()) / 'tgcli_tos_p73'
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


_cfg_n = [0]


def make_cfg(data):
    _cfg_n[0] += 1
    p = TMP / f'cfg{_cfg_n[0]}.json'
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Config(p)


def make_daemon(backend, data=None, api=None):
    base = {'token': 'x',
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}}
    base.update(data or {})
    cfg = make_cfg(base)
    if api:
        # Реквизиты user-режима — только keyring (п103/п106): инъекция
        # в хранилище процесса (MemoryStore-хук — герметично)
        cfg._secrets.set('user_api_id', api[0])
        cfg._secrets.set('user_api_hash', api[1])
    ctx = SimpleNamespace(config=cfg, api=SimpleNamespace(), backend=backend)
    return agentd.AgentDaemon(ctx, None, 'allow')


# 1. 73.1: дефолт throttle — 3/10; явные 0/0 сохраняются
c_def = make_cfg({})
check('73.1: дефолт throttle — 3/10', c_def.throttle == (3.0, 10.0))
c_off = make_cfg({'user_throttle_min': 0, 'user_throttle_max': 0})
check('73.1: явные 0/0 сохраняются', c_off.throttle == (0.0, 0.0))

# 2. 73.1: warning демона (_throttle_warning)
w = make_daemon('user', {'user_throttle_min': 0,
                         'user_throttle_max': 0})._throttle_warning()
check('73.1: user-режим + 0/0 — warning с подсказкой',
      bool(w) and 'user throttle 3 10' in w)
check('73.1: user-режим + 3/10 — без warning',
      make_daemon('user', {'user_throttle_min': 3,
                           'user_throttle_max': 10})._throttle_warning()
      is None)
check('73.1: user-режим, дефолт 3/10 — без warning',
      make_daemon('user')._throttle_warning() is None)
check('73.1: bot-режим + 0/0 — без warning',
      make_daemon('bot', {'user_throttle_min': 0,
                          'user_throttle_max': 0})._throttle_warning()
      is None)
# п135: dual-режим (backend='bot' + user_login_enabled) — user-клиент
# демона шлёт от аккаунта; warning покрывает и этот случай
w_dual = make_daemon('bot', {'user_login_enabled': True,
                             'user_throttle_min': 0,
                             'user_throttle_max': 0},
                     api=('123', 'hash'))._throttle_warning()
check('п135: dual-режим + 0/0 — warning с подсказкой',
      bool(w_dual) and 'dual-режим' in w_dual
      and 'user throttle 3 10' in w_dual)
check('п135: dual-режим + 3/10 — без warning',
      make_daemon('bot', {'user_login_enabled': True,
                          'user_throttle_min': 3,
                          'user_throttle_max': 10},
                  api=('123', 'hash'))._throttle_warning() is None)
check('п135: dual-режим, дефолт 3/10 — без warning',
      make_daemon('bot', {'user_login_enabled': True},
                  api=('123', 'hash'))._throttle_warning() is None)

# 3. 73.3: TelegramApi._parse — 429 с parameters.retry_after
api = TelegramApi('x')
p429 = {'ok': False, 'error_code': 429,
        'description': 'Too Many Requests: retry after 13',
        'parameters': {'retry_after': 13}}
try:
    api._parse(p429)
    err = None
except TelegramError as e:
    err = e
check('73.3: _parse 429 — retry_after=13.0',
      err is not None and err.retry_after == 13.0)
check('73.3: _parse 429 — error_code/description сохранены',
      err is not None and err.error_code == 429
      and 'Too Many Requests' in err.description)
try:
    api._parse({'ok': False, 'error_code': 400, 'description': 'Bad'})
    err = None
except TelegramError as e:
    err = e
check('73.3: _parse без parameters — retry_after None',
      err is not None and err.retry_after is None)
try:
    api._parse({'ok': True, 'result': 1})
    check('73.3: _parse ok — результат', True)
except TelegramError:
    check('73.3: _parse ok — результат', False)

# 4. 73.3: TelegramApi._open — HTTPError 429 (тело с parameters)
body = json.dumps(p429).encode('utf-8')
http_err = urllib.error.HTTPError('https://api.telegram.org', 429,
                                  'Too Many Requests', {}, io.BytesIO(body))
real_urlopen = urllib.request.urlopen


def fake_urlopen(req, timeout=None):
    raise http_err


urllib.request.urlopen = fake_urlopen
try:
    api.call('sendMessage')
    err = None
except TelegramError as e:
    err = e
finally:
    urllib.request.urlopen = real_urlopen
check('73.3: _open HTTP 429 — retry_after=13.0',
      err is not None and err.retry_after == 13.0)

# тело без JSON — ошибка как раньше, retry_after None
http_err2 = urllib.error.HTTPError('https://api.telegram.org', 500,
                                   'oops', {}, io.BytesIO(b'not json'))


def fake_urlopen2(req, timeout=None):
    raise http_err2


urllib.request.urlopen = fake_urlopen2
try:
    api.call('sendMessage')
    err = None
except TelegramError as e:
    err = e
finally:
    urllib.request.urlopen = real_urlopen
check('73.3: _open не-JSON 500 — ошибка как раньше, retry_after None',
      err is not None and err.retry_after is None and 'HTTP 500'
      in err.description)

# 5. 73.3: _fail уважает серверную паузу (sleep — в журнал)
slept = []
real_sleep = time.sleep
time.sleep = lambda s: slept.append(s)
try:
    d8 = make_daemon('bot')
    err429 = TelegramError('Too Many Requests')
    err429.retry_after = 9.0
    d8._fail(err429)
    sum_429 = sum(slept)
    slept.clear()
    d8b = make_daemon('bot')   # свежий демон: fails=1 — база 1.0
    d8b._fail(TelegramError('сеть молчит'))
    sum_plain = sum(slept)
finally:
    time.sleep = real_sleep
check('73.3: _fail 429 — пауза = retry_after (9.0)',
      abs(sum_429 - 9.0) < 1e-9)
check('73.3: _fail без 429 — backoff-база (1.0)',
      abs(sum_plain - agentd.AGENT_BACKOFF_BASE) < 1e-9)

# 6. 73.2: message_to_dict — ttl-метка (Telethon Message.ttl_period)
def fake_msg(ttl=None, text='ttl сообщение'):
    return SimpleNamespace(
        id=42, date=datetime(2026, 12, 20, 12, 0, 0), message=text,
        out=False, sender=None, sender_id=777, reply_to_msg_id=None,
        photo=None, document=None, sticker=None, voice=None,
        video_note=None, video=None, audio=None, animation=None,
        geo=None, poll=None, ttl_period=ttl)


d_ttl = message_to_dict(fake_msg(ttl=30))
check('73.2: message_to_dict — ttl=30 помечен', d_ttl.get('ttl') == 30)
d_no = message_to_dict(fake_msg(ttl=None))
check('73.2: message_to_dict — без ttl метки нет', 'ttl' not in d_no)

# 7. 73.2: _agent_msg — проброс ttl в запись inbox
u_ttl = {'update_id': 1, 'message': {
    'message_id': 42, 'date': 1700000000,
    'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
    'from': {'id': 777, 'first_name': 'Юзер'},
    'text': 'ttl сообщение', 'ttl': 30}}
d_am = agentd._agent_msg(u_ttl)
check('73.2: _agent_msg — ttl проброс в запись',
      d_am is not None and d_am.get('ttl') == 30)
u_plain = {'update_id': 2, 'message': {
    'message_id': 43, 'date': 1700000001,
    'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
    'from': {'id': 777, 'first_name': 'Юзер'}, 'text': 'обычное'}}
d_am2 = agentd._agent_msg(u_plain)
check('73.2: _agent_msg — без ttl метки нет',
      d_am2 is not None and 'ttl' not in d_am2)

# 8. 73.2: chat_history не пишет ttl; inbox (память) — пишет оба
class SpyStore:
    def __init__(self):
        self.records = []

    def record(self, d):
        self.records.append(d)

    def has(self, chat_id, message_id):
        return False  # п214-дедуп: апдейты — новые, не повторная доставка


class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


cfg8 = make_cfg({'token': 'x', 'owner_id': '777',
                 'harness': {'enabled': True, 'model': 'm',
                             'workdir': str(TMP)}})
d9 = agentd.AgentDaemon(SimpleNamespace(config=cfg8, api=FakeAPI()),
                        None, 'allow')
spy = SpyStore()
d9._store._chathistory = spy
d9._process_updates([u_plain, u_ttl])
check('73.2: chat_history — обычное записано, ttl пропущен',
      len(spy.records) == 1 and spy.records[0].get('message_id') == 43)
with d9.lock:
    inbox = list(d9._inbox.inbox)
check('73.2: inbox (память) — оба сообщения, ttl виден',
      len(inbox) == 2
      and any(i.get('ttl') == 30 for i in inbox))

# 9. Аудит п73 (решение владельца 2026-12-20): дефолт base_url —
# локальный endpoint; дефолт не должен уводить данные чатов наружу
check('п73: дефолт base_url — loopback (не внешний endpoint)',
      HARNESS_DEFAULTS['base_url'].startswith(('http://localhost',
                                               'http://127.0.0.1')))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

# -*- coding: utf-8 -*-
"""Юнит-тесты нативных опросов (п138, PROPOSALS.md): Bot API sendPoll —
создание опроса (бот финален, как кнопки п119; от аккаунта владельца —
v2, не реализовано); результаты — через аккаунт владельца в dual-
режиме (Bot API голоса боту не доставляет): user_api.poll_results
(get_messages → Poll.hash → GetPollResultsRequest → PollResults).

Слой за слоем:
1. api.py: send_poll собирает параметры sendPoll (options — JSON-
   строка, транспорт call — urlencode; type/quiz/correct/open_period/
   close_date); MockApi — явное демо-покрытие (хвост п55.6: неизвестный
   метод — шумный отказ).
2. Демон: op_send_poll — жёсткая валидация (вопрос ≤300, 2–10 опций
   по ≤100, дубли, quiz+correct_option 0-based, open_period 5–600),
   гейт «только от бота» (account="user" — ошибка), @username/+телефон
   — бот не адресует; журнал исходящих origin=poll, media=poll.
   op_poll_results — аккаунт не подключён — честная ошибка; иначе
   passthrough user_api.poll_results.
3. user_api.poll_results: разбор ответа GetPollResults — семейство
   Updates НЕ имеет вектора messages, сообщение приезжает в
   updates[].message (UpdateNewMessage/...); фолбэк: в ответе
   сообщения нет — повторный fetch (сервер мог прикрепить results
   после запроса); нет и там — отказ с диагностикой формы ответа.
   Голоса по опциям (PollAnswerVoters.option — bytes, сопоставление
   по опции, не по порядку); результаты ещё недоступны — votes=None
   + note; сообщение не опрос — ошибка; викторина — solution.
4. Харнес: тулы survey/survey_results (имя инструмента — решением
   владельца) в именах/алиасах (survey→send_poll,
   survey_results→poll_results)/схемах; survey — доставочный тул
   (_DELIVERY_TOOLS, _TURN_SUMMARY_DELIVERY, гейт подтверждения п95
   с превью «вопрос + варианты», алиас-резолвинг вызова); chat по
   умолчанию — текущий чат хода (п68/п70); промпт админа ведёт к
   survey (когда опрос, когда кнопки, голоса не приходят — итоги
   через survey_results); закрытие опроса (п139): «закрой» =
   сначала survey_results (итоги), потом delete, честная
   семантика; SENT_ORIGINS/BATCH_OPS — poll/send_poll/poll_results.
5. CLI: agent send-poll — парсинг (--options через «|», --public,
   --quiz/--correct, --period, --close, --reply-to, --silent),
   валидация до отправки, сокет-команда send_poll, квитанция.

Стабы: CaptureApi, FakeAPI, FakeDaemon, SimpleNamespace-клиент
Telethon. Запуск: python test_send_poll.py (cwd не важен).
"""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd  # noqa: E402
from tg_cli import user_api  # noqa: E402
from tg_cli.api import MockApi, TelegramApi  # noqa: E402
from tg_cli.commands import CommandError, _agent_send_poll  # noqa: E402
from tg_cli.config import Config  # noqa: E402
from tg_cli.agentd_ops import OpsMixin  # noqa: E402
from tg_cli.agentd_tools import (HARNESS_TOOL_NAMES,  # noqa: E402
                                 HARNESS_TOOL_OP_ALIAS, HARNESS_TOOL_SCHEMAS)
from tg_cli.agentd_util import BATCH_OPS, SENT_ORIGINS  # noqa: E402
from tg_cli.agentd_harness import _TURN_SUMMARY_DELIVERY  # noqa: E402
from tg_cli.harness import _ADMIN_TOOLS_TAIL, _DELIVERY_TOOLS  # noqa: E402
from tg_cli import secrets_store  # noqa: E402

# telethon (п77): poll_results строит GetPollResultsRequest — без
# Telethon файл пропускается, регрессия не краснеет целиком
try:
    import telethon  # noqa: F401
except ImportError:
    print('SKIP: telethon не установлен — тесты пропущены '
          '(pip install -r requirements-dev.txt)')
    sys.exit(0)

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_poll138_unit'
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


ADMIN_ID = '777'
CFG_N = [0]


# ---- 1. api.py: send_poll ---------------------------------------------------

class CaptureApi(TelegramApi):
    """Перехват call: параметры метода — в список."""

    def __init__(self):
        self.token = 'x:y'
        self.base_url = 'https://demo.invalid'
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        return {'message_id': 42, 'date': 1}


cap = CaptureApi()
msg = cap.send_poll(123, 'Вопрос?', ['A', 'Б'], is_anonymous=False,
                    quiz=True, correct_option=1, open_period=60,
                    close_date=999, reply_to=5, silent=True)
method, params = cap.calls[0]
check('api: send_poll — метод sendPoll', method == 'sendPoll')
check('api: options — JSON-строка (транспорт call)',
      params['options'] == json.dumps(['A', 'Б'], ensure_ascii=False))
check('api: question/chat_id', params['question'] == 'Вопрос?'
      and params['chat_id'] == 123)
check('api: викторина — type/correct_option_id',
      params['type'] == 'quiz' and params['correct_option_id'] == 1)
check('api: is_anonymous/open_period/close_date/reply_to/silent',
      params['is_anonymous'] is False and params['open_period'] == 60
      and params['close_date'] == 999
      and params['reply_to_message_id'] == 5
      and params['disable_notification'] is True)

cap2 = CaptureApi()
cap2.send_poll(1, 'Q?', ['A', 'B'])
p2 = cap2.calls[0][1]
check('api: regular по умолчанию, quiz-полей нет',
      p2['type'] == 'regular' and 'correct_option_id' not in p2
      and p2['is_anonymous'] is True and 'open_period' not in p2)

mock = MockApi()
r = mock.send_poll(111111111, 'Демо-опрос?', ['A', 'B', 'C'])
check('MockApi: sendPoll — эхо вопроса/опций (демо живое)',
      r['poll']['question'] == 'Демо-опрос?'
      and [o['text'] for o in r['poll']['options']] == ['A', 'B', 'C']
      and r['message_id'] > 0)

# ---- 2. Демон: op_send_poll / op_poll_results --------------------------------


class FakeDaemon(OpsMixin):
    """Голый OpsMixin: состояние демона — вручную (реестр —
    _mark_sent/_log_sent из AgentDaemon, здесь — стабы того же
    контракта)."""

    def __init__(self):
        self.api = SimpleNamespace(send_poll=self._send_poll)
        self.polls = []       # (chat, question, options, kwargs)
        self.lock = threading.Lock()
        self.inbox = []
        self.sent_lines = 0
        self.sent_log = []
        self.user_api = None
        self._user_state = ''
        self._chathistory = None

    def _send_poll(self, chat, question, options, **kw):
        self.polls.append((chat, question, options, kw))
        return {'message_id': 77, 'date': 5}

    def _route_user_api(self):
        api = getattr(self, 'user_api', None)
        if (api is not None
                and getattr(self, '_user_state', '') == 'connected'):
            return api
        return None

    def _mark_sent(self):
        with self.lock:
            self.sent_lines = len(self.inbox)

    def _log_sent(self, chat, msg, text, origin, reply_to=None,
                  media=None, account=None):
        rec = {'chat_id': chat,
               'message_id': (msg or {}).get('message_id'),
               'date': (msg or {}).get('date'), 'text': text,
               'origin': origin}
        if account:
            rec['account'] = account
        if media:
            rec['media'] = media
        with self.lock:
            self.sent_log.append(rec)


d = FakeDaemon()
r = d.op_send_poll({'chat': 123, 'question': 'Что выбираем?',
                    'options': ['A', 'Б']})
chat, question, options, kw = d.polls[0]
check('op_send_poll: квитанция (message_id/options/account)',
      r['message_id'] == 77 and r['options'] == 2
      and r['account'] == 'bot' and r['chat_id'] == 123)
check('op_send_poll: параметры ушли в api (анонимно по умолчанию)',
      chat == 123 and question == 'Что выбираем?'
      and options == ['A', 'Б']
      and kw['is_anonymous'] is True and kw['quiz'] is False)
check('op_send_poll: журнал — origin=poll, media=poll, текст [опрос]',
      d.sent_log and d.sent_log[0]['origin'] == 'poll'
      and d.sent_log[0]['media'] == 'poll'
      and d.sent_log[0]['text'].startswith('[опрос]'))

rejects = (
    ({'chat': 1, 'question': '', 'options': ['A', 'B']}, 'не указан вопрос'),
    ({'chat': 1, 'question': 'Q' * 301, 'options': ['A', 'B']},
     'слишком длинный'),
    ({'chat': 1, 'question': 'Q', 'options': ['A']}, '2–10'),
    ({'chat': 1, 'question': 'Q',
      'options': list('АБВГДЕЖЗИКЛ')}, 'не более 10'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'A']}, 'дубль'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', '']}, 'пустая'),
    ({'chat': 1, 'question': 'Q', 'options': 'A|B'}, 'массив строк'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B' * 101]},
     'слишком длинный'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'account': 'user'}, 'только от бота'),
    ({'chat': '@user', 'question': 'Q', 'options': ['A', 'B']},
     'не адресует'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'], 'quiz': True},
     'correct_option'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'], 'quiz': True,
      'correct_option': 5}, 'вне диапазона'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'correct_option': 0}, 'только с quiz'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'open_period': 3}, 'лимит 5..600'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'open_period': 'abc'}, 'целое число'),
)
for req, frag in rejects:
    try:
        d.op_send_poll(req)
        check(f'op_send_poll: отказ «{frag}»', False)
    except CommandError as e:
        check(f'op_send_poll: отказ «{frag}»', frag in str(e))

# викторина корректна
d.polls.clear()
d.op_send_poll({'chat': 1, 'question': 'Столица?', 'options': ['A', 'Б'],
                'quiz': True, 'correct_option': 1})
check('op_send_poll: викторина проходит (correct_option 0-based)',
      d.polls and d.polls[0][3]['quiz'] is True
      and d.polls[0][3]['correct_option'] == 1)

# poll_results: маршрутизация
try:
    d.op_poll_results({'chat': 1, 'message_id': 2})
    check('op_poll_results: аккаунт не подключён — ошибка', False)
except CommandError as e:
    check('op_poll_results: аккаунт не подключён — ошибка',
          'аккаунт владельца' in str(e))
d.user_api = SimpleNamespace(
    poll_results=lambda c, m: {'question': 'Q', 'votes': [1, 2],
                               'mid': m, 'chat': c})
d._user_state = 'connected'
r = d.op_poll_results({'chat': 42, 'message_id': 9})
check('op_poll_results: passthrough user_api (chat/message_id)',
      r['question'] == 'Q' and r['mid'] == 9 and r['chat'] == 42)
for req in ({'message_id': 2}, {'chat': 1}):
    try:
        d.op_poll_results(req)
        check(f'op_poll_results: не указан {list(req)[0]}', False)
    except CommandError as e:
        check(f'op_poll_results: не указан {list(req)[0]}',
              'не указан' in str(e))

# ---- 3. user_api.poll_results: разбор (стабы Telethon) ----------------------


class FakeClient:
    """get_messages + вызов запроса (client(request)) — синхронно.

    msg2 — сообщение повторного fetch (фолбэк poll_results: если в
    ответе GetPollResults сообщения нет, демон перечитывает
    сообщение — сервер мог прикрепить results после запроса)."""

    def __init__(self, msg, resp, msg2=None):
        self._msg = msg
        self._msg2 = msg2
        self._resp = resp
        self.requests = []
        self.gets = 0

    def get_messages(self, entity, ids=None):
        self.gets += 1
        if self._msg2 is not None and self.gets > 1:
            return self._msg2
        return self._msg

    def __call__(self, req):
        self.requests.append(req)
        return self._resp


def make_ua(client):
    ua = user_api.UserApi.__new__(user_api.UserApi)
    ua._entity = lambda chat_id: 'ENT'
    ua._tl_call = lambda fn, **kw: fn()
    ua._client = client
    return ua


def poll_obj(hash=12345, question='Что выбираем?', answers=None,
             closed=False, public_voters=False, quiz=False):
    return SimpleNamespace(hash=hash,
                           question=SimpleNamespace(text=question),
                           answers=answers if answers is not None else [
                               SimpleNamespace(
                                   text=SimpleNamespace(text='A'),
                                   option=b'A'),
                               SimpleNamespace(
                                   text=SimpleNamespace(text='Б'),
                                   option='Б')],
                           closed=closed, public_voters=public_voters,
                           quiz=quiz)


poll = poll_obj()
msg_ns = SimpleNamespace(id=9, media=SimpleNamespace(poll=poll,
                                                     results=None))
# семейство Updates (Updates/UpdatesCombined) НЕ имеет вектора
# messages —
# сообщение приезжает в updates[].message (UpdateNewMessage/
# UpdateEditMessage/...; у Telethon нет отдельного UpdateMessage)
resp_ns = SimpleNamespace(
    messages=[],
    updates=[SimpleNamespace(
        message=SimpleNamespace(id=9, media=SimpleNamespace(poll=poll,
            results=SimpleNamespace(
                results=[SimpleNamespace(option=b'A', voters=3),
                         SimpleNamespace(option='Б'.encode('utf-8'),
                                         voters=2)],
                total_voters=5, solution=None))))])
client = FakeClient(msg_ns, resp_ns)
ua = make_ua(client)
out = ua.poll_results(123, 9)
check('poll_results: вопрос/опции (TypeTextWithEntities → текст)',
      out['question'] == 'Что выбираем?' and out['options'] == ['A', 'Б'])
check('poll_results: голоса по опциям (bytes/str-ключи сопоставлены)',
      out['votes'] == [3, 2] and out['total_voters'] == 5)
check('poll_results: статусы (closed/public_voters/quiz)',
      out['closed'] is False and out['public_voters'] is False
      and out['quiz'] is False and 'note' not in out)
check('poll_results: GetPollResultsRequest(peer, msg_id, hash)',
      len(client.requests) == 1
      and client.requests[0].msg_id == 9
      and client.requests[0].poll_hash == 12345)

# фолбэк: в ответе сообщения нет — сервер прикрепил results к
# сообщению после запроса (повторный fetch: media.results)
msg_res = SimpleNamespace(id=9, media=SimpleNamespace(poll=poll,
    results=SimpleNamespace(
        results=[SimpleNamespace(option=b'A', voters=4)],
        total_voters=4, solution=None)))
resp_empty = SimpleNamespace(messages=[], updates=[])
client_fb = FakeClient(msg_ns, resp_empty, msg2=msg_res)
ua = make_ua(client_fb)
out = ua.poll_results(123, 9)
check('poll_results: фолбэк — повторный fetch (results после запроса)',
      client_fb.gets == 2 and out['votes'] == [4, 0]
      and out['total_voters'] == 4)

# фолбэк не помог (в повторном fetch results нет) — отказ с
# диагностикой формы ответа
client_dg = FakeClient(msg_ns, resp_empty)
try:
    make_ua(client_dg).poll_results(123, 9)
    check('poll_results: пустой ответ — отказ с диагностикой', False)
except user_api.UserApiError as e:
    check('poll_results: пустой ответ — отказ с диагностикой '
          '(форма ответа)',
          'не вернул сообщение' in str(e) and 'updates=0' in str(e))

# результаты ещё недоступны: сообщение в ответе есть, results нет
poll2 = poll_obj(hash=1, question='Q',
                 answers=[SimpleNamespace(text=SimpleNamespace(text='A'),
                                          option=b'A')])
msg2 = SimpleNamespace(id=3, media=SimpleNamespace(poll=poll2,
                                                   results=None))
resp2 = SimpleNamespace(
    messages=[],
    updates=[SimpleNamespace(
        message=SimpleNamespace(id=3, media=SimpleNamespace(poll=poll2,
            results=None)))])
out = make_ua(FakeClient(msg2, resp2)).poll_results(1, 3)
check('poll_results: результаты недоступны — votes=None + note',
      out['votes'] is None and out['total_voters'] is None
      and 'недоступны' in out.get('note', ''))

# сообщение не опрос
msg3 = SimpleNamespace(id=4, media=None)
try:
    make_ua(FakeClient(msg3, resp2)).poll_results(1, 4)
    check('poll_results: сообщение не опрос — ошибка', False)
except user_api.UserApiError as e:
    check('poll_results: сообщение не опрос — ошибка',
          'не опрос' in str(e))

# сообщение не найдено
try:
    make_ua(FakeClient(None, resp2)).poll_results(1, 4)
    check('poll_results: сообщение не найдено — ошибка', False)
except user_api.UserApiError as e:
    check('poll_results: сообщение не найдено — ошибка',
          'не найдено' in str(e))

# викторина — solution
pollq = poll_obj(hash=7, question='Столица?', quiz=True)
msgq = SimpleNamespace(id=5, media=SimpleNamespace(poll=pollq,
                                                   results=None))
respq = SimpleNamespace(
    messages=[],
    updates=[SimpleNamespace(
        message=SimpleNamespace(id=5, media=SimpleNamespace(poll=pollq,
            results=SimpleNamespace(
                results=[SimpleNamespace(option=b'A', voters=1)],
                total_voters=1, solution='Москва'))))])
out = make_ua(FakeClient(msgq, respq)).poll_results(1, 5)
check('poll_results: викторина — quiz + solution',
      out['quiz'] is True and out['solution'] == 'Москва')

# демо-режим user API
demo = user_api.MockUserApi().poll_results(1, 2)
check('MockUserApi: poll_results — демо-данные',
      demo['votes'] == [5, 2, 1] and demo['total_voters'] == 8)

# ---- 4. Харнес: имена/алиасы/схемы/множества/промпт -------------------------

check('HARNESS_TOOL_NAMES: survey/survey_results (имя — решением '
      'владельца)', {'survey', 'survey_results'} <= HARNESS_TOOL_NAMES)
check('HARNESS_TOOL_OP_ALIAS: survey→send_poll, '
      'survey_results→poll_results',
      HARNESS_TOOL_OP_ALIAS.get('survey') == 'send_poll'
      and HARNESS_TOOL_OP_ALIAS.get('survey_results') == 'poll_results')
schemas = {s['function']['name']: s for s in HARNESS_TOOL_SCHEMAS}
sv = schemas.get('survey', {}).get('function', {})
svr = schemas.get('survey_results', {}).get('function', {})
check('схема survey: question/options обязательны',
      set(sv.get('parameters', {}).get('required', []))
      == {'question', 'options'})
check('схема survey: options — массив строк; есть quiz/open_period/'
      'close_date/is_anonymous/reply_to',
      sv['parameters']['properties']['options']['type'] == 'array'
      and sv['parameters']['properties']['options']
          ['items']['type'] == 'string'
      and {'quiz', 'open_period', 'close_date', 'is_anonymous',
           'reply_to', 'correct_option', 'chat'}
      <= set(sv['parameters']['properties']))
check('схема survey_results: message_id обязателен, chat — опционален',
      svr.get('parameters', {}).get('required') == ['message_id']
      and 'chat' in svr['parameters']['properties'])
check('_DELIVERY_TOOLS: survey НЕ здесь — у опроса нет подписи, '
      'финальный текст модели к опросу доставляет демон (п84-гейт '
      'гасил бы его)',
      'survey' not in _DELIVERY_TOOLS)
check('_TURN_SUMMARY_DELIVERY: survey — доставка не работа (п118)',
      'survey' in _TURN_SUMMARY_DELIVERY)
check('SENT_ORIGINS: poll', 'poll' in SENT_ORIGINS)
check('BATCH_OPS: send_poll/poll_results',
      {'send_poll', 'poll_results'} <= BATCH_OPS)
check('промпт админа: survey — когда опрос, голоса не приходят, '
      'итоги через survey_results',
      'survey' in _ADMIN_TOOLS_TAIL
      and 'survey_results' in _ADMIN_TOOLS_TAIL
      and 'NOT delivered' in _ADMIN_TOOLS_TAIL)
check('промпт админа: закрытие опроса (п139) — порядок «сначала '
      'итоги, потом delete», честная семантика «закрыл с удалением», '
      'запрет удалять до чтения',
      'Closing polls' in _ADMIN_TOOLS_TAIL
      and 'survey_results FIRST' in _ADMIN_TOOLS_TAIL
      and 'delete the poll message with delete' in _ADMIN_TOOLS_TAIL
      and 'closed by deletion' in _ADMIN_TOOLS_TAIL
      and 'Never delete before reading' in _ADMIN_TOOLS_TAIL)

# ---- 5. Гейт подтверждения (п95) + инъекция чата (п68/п70) ------------------


class FakeAPI:
    def __init__(self):
        self.sent = []        # (chat, text, kwargs) — уведомления
        self.polls = []       # (chat, question, options, kwargs)
        self.chat_label = {'first_name': 'Цель', 'username': 'target'}

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text, kw))
        return {'message_id': len(self.sent), 'text': text}

    def get_chat(self, chat_id):
        return dict(self.chat_label)

    def send_chat_action(self, chat):
        return True

    def edit_message_reply_markup(self, chat, message_id):
        return True

    def send_poll(self, chat, question, options, **kw):
        self.polls.append((chat, question, options, kw))
        return {'message_id': 501, 'date': 1}


def make_daemon(confirm=True, timeout=30):
    CFG_N[0] += 1
    dd = TMP / f'cfg{CFG_N[0]}'
    dd.mkdir(parents=True, exist_ok=True)
    p = dd / 'cfg.json'
    data = {'token': 'x', 'owner_id': ADMIN_ID,
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                        'merge_window': 0, 'confirm': confirm,
                        'confirm_timeout': timeout}}
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    api = FakeAPI()
    ctx = SimpleNamespace(config=Config(p), api=api)
    return agentd.AgentDaemon(ctx, None, 'allow'), api


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


# флаг выключен — прямой вызов через алиас (тул survey → оп send_poll)
d2, api2 = make_daemon(confirm=False)
r = d2._harness_confirm_dispatch('survey', {'chat': '123',
                                            'question': 'Что выбираем?',
                                            'options': ['A', 'Б']})
check('гейт выкл: survey уходит в op_send_poll (алиас-резолвинг)',
      len(api2.polls) == 1 and api2.polls[0][0] == '123'
      and (r or {}).get('message_id') == 501)

# флаг включён — уведомление с превью «вопрос + варианты», /ok — отправка
d2, api2 = make_daemon()
res = {}


def run_survey():
    res['r'] = d2._harness_confirm_dispatch(
        'survey', {'chat': '123', 'question': 'Что выбираем?',
                   'options': ['A', 'Б']})


t = threading.Thread(target=run_survey, daemon=True)
t.start()
check('гейт: уведомление в чат подтверждения (цель + превью)',
      wait_for(lambda: len(api2.sent) == 1)
      and api2.sent[0][0] == ADMIN_ID
      and 'Задача на подтверждение: survey' in api2.sent[0][1]
      and 'В чат: Цель (@target)' in api2.sent[0][1])
note = api2.sent[0][1] if api2.sent else ''
check('гейт: превью опроса — вопрос + варианты',
      'Опрос:' in note and 'Что выбираем?' in note
      and 'Варианты: A, Б' in note)
check('гейт: /ok резолвит, опрос уходит',
      d2._confirm_resolve({'text': '/ok', 'admin': True}) is True)
t.join(5)
check('гейт: после подтверждения опрос отправлен (квитанция)',
      len(api2.polls) == 1 and api2.polls[0][0] == '123'
      and (res.get('r') or {}).get('message_id') == 501)

# отмена — в целевой чат ничего не уходит
d2, api2 = make_daemon()
res = {}


def run_survey2():
    res['r'] = d2._harness_confirm_dispatch(
        'survey', {'chat': '123', 'question': 'Q?',
                   'options': ['A', 'Б']})


t = threading.Thread(target=run_survey2, daemon=True)
t.start()
wait_for(lambda: len(api2.sent) == 1)
d2._confirm_resolve({'text': '/cancel'})
t.join(5)
check('гейт: отмена — «Отменено владельцем», опрос не отправлен',
      res.get('r') == 'Отменено владельцем' and not api2.polls)

# личка админа — освобождение (доставочный тул, п95)
d2, api2 = make_daemon()
r = d2._harness_confirm_dispatch('survey', {'chat': ADMIN_ID,
                                            'question': 'Q?',
                                            'options': ['A', 'Б']})
check('гейт: личка админа — освобождение (без уведомления)',
      len(api2.polls) == 1 and not api2.sent)

# survey_results — НЕ доставочный (гейт подтверждения не нужен):
# chat по умолчанию — текущий чат хода (п68/п70), маршрутизация на
# аккаунт демона
d2, api2 = make_daemon()
d2._harness_chat = '555'
seen = {}
d2.user_api = SimpleNamespace(
    poll_results=lambda c, m: seen.update(chat=c, mid=m) or {'ok': 1})
d2._user_state = 'connected'
r = d2._harness_tool('survey_results', {'message_id': 9})
check('survey_results: chat по умолчанию — текущий чат хода; '
      'дошёл до аккаунта (chat=555, mid=9)',
      seen.get('chat') == '555' and seen.get('mid') == 9 and r == {'ok': 1})

# survey: инъекция чата текущего хода (chat не указан моделью)
d2, api2 = make_daemon(confirm=False)
d2._harness_chat = '555'
r = d2._harness_tool('survey', {'question': 'Q?',
                                'options': ['A', 'Б']})
check('survey: chat по умолчанию — текущий чат хода',
      api2.polls and api2.polls[0][0] == '555')

# survey без чата и без контекста — честная ошибка
d2, api2 = make_daemon(confirm=False)
d2._harness_chat = None
try:
    d2._harness_tool('survey', {'question': 'Q?', 'options': ['A', 'Б']})
    check('survey: нет chat и контекста — ошибка', False)
except CommandError as e:
    check('survey: нет chat и контекста — ошибка', 'нет chat' in str(e))

# ---- 6. CLI: agent send-poll -------------------------------------------------


def run_cli(args):
    """_agent_send_poll с перехватом stdout и сокет-вызова."""
    captured = {}

    def fake_client_call(config, op, params=None, timeout=15.0):
        captured['op'] = op
        captured['params'] = params
        return {'message_id': 42, 'date': 7,
                'options': len(params.get('options') or [])}

    orig = agentd.client_call
    agentd.client_call = fake_client_call
    buf = io.StringIO()
    try:
        ctx = SimpleNamespace(config=SimpleNamespace(owner_id=None),
                              api=None)
        with redirect_stdout(buf):
            _agent_send_poll(ctx, args, None)
    finally:
        agentd.client_call = orig
    return captured, json.loads(buf.getvalue())


capd, out = run_cli(['123', 'Что', 'выбираем?', '--options', 'A|B|C'])
check('CLI: сокет-команда send_poll (chat/question/options)',
      capd['op'] == 'send_poll'
      and capd['params']['chat'] == '123'
      and capd['params']['question'] == 'Что выбираем?'
      and capd['params']['options'] == ['A', 'B', 'C'])
check('CLI: квитанция (message_id/date/options)',
      out['ok'] is True and out['message_id'] == 42
      and out['options'] == 3)

capd, out = run_cli(['--options', 'A|B', '--public', '--quiz',
                     '--correct', '1', '77', 'Столица?', '--period',
                     '60', '--reply-to', '5', '--silent'])
p = capd['params']
check('CLI: --public → is_anonymous=False; викторина; период; цитата',
      p['is_anonymous'] is False and p['quiz'] is True
      and p['correct_option'] == 1 and p['open_period'] == 60
      and p['reply_to'] == 5 and p['silent'] is True
      and p['question'] == 'Столица?')

cli_rejects = (
    (['123', 'Q?'], '--options'),
    (['123', 'Q?', '--options', 'A'], '2–10'),
    (['123', 'Q?', '--options', 'A|A'], 'дубль'),
    (['123', 'Q?', '--options', 'A|'], 'пустая'),
    (['123', 'Q?', '--options', '|'.join(['x' * 101, 'B'])],
     'слишком длинный'),
    (['123', '--options', 'A|B'], 'не указан вопрос'),
    (['123', 'Q?' * 301, '--options', 'A|B'], 'слишком длинный'),
    (['123', 'Q?', '--options', 'A|B', '--quiz'], '--correct'),
    (['123', 'Q?', '--options', 'A|B', '--quiz', '--correct', '9'],
     'вне диапазона'),
    (['123', 'Q?', '--options', 'A|B', '--correct', '0'], 'только с --quiz'),
    (['123', 'Q?', '--options', 'A|B', '--period', '3'], 'лимит 5..600'),
)
for args, frag in cli_rejects:
    try:
        run_cli(args)
        check(f'CLI: отказ «{frag}»', False)
    except CommandError as e:
        check(f'CLI: отказ «{frag}»', frag in str(e))

# ---- итог --------------------------------------------------------------------

print(f'\nвсего проверок: {TOTAL}, провалов: {len(FAILED)}')
if FAILED:
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
sys.exit(0)
# -*- coding: utf-8 -*-
"""Юнит-тесты нативных опросов (п138/п180, PROPOSALS.md): создание —
dual-маршрутизация (п180: отправитель выбирает демон по чату —
бот-зона → Bot API sendPoll, зона аккаунта → user_api.send_poll
через MTProto sendMedia+inputMediaPoll, Poll(id=0, hash=0) —
сервер присваивает poll_id/hash сам); результаты — через аккаунт
владельца (Bot API голоса боту не доставляет): user_api.poll_results
(get_messages → Poll.hash → GetPollResultsRequest → PollResults).

Слой за слоем:
1. api.py: send_poll собирает параметры sendPoll (п140 — Bot API
   10.5: options — формат InputPollOption {"text": ...}, JSON-строка,
   транспорт call — urlencode; type/quiz/correct_option_ids/
   open_period/close_date/reply_parameters/allows_multiple_answers/
   shuffle_options/hide_results_until_closes/allows_revoting/
   explanation/description; пустые значения не шлются); MockApi —
   явное демо-покрытие (хвост п55.6: неизвестный метод — шумный
   отказ).
2. Демон: op_send_poll — жёсткая валидация (п140: вопрос ≤300, 2–12
   опций по ≤100, дубли, quiz+correct_option_ids 0-based массив
   (legacy correct_option — одиночный индекс), open_period 5–
   2628000, close_date от-now 5..2628000, open_period/close_date
   не вместе, explanation ≤200 только с quiz, description ≤1024),
   п180: dual-маршрутизация (_send_route по чату: бот-зона / зона
   аккаунта / auto-фолбэк как у op_send_media), аккаунт не
   подключён — честная ошибка; description от аккаунта — note в
   квитанции; журнал исходящих origin=poll, media=poll, account по
   маршруту. op_poll_results — аккаунт не подключён — честная
   ошибка; иначе passthrough user_api.poll_results.
3. user_api.send_poll (п180): сборка запроса — Poll(id=0, hash=0),
   PollAnswer.option — UTF-8 байты текста, маппинг флагов Bot API
   (quiz/multiple/shuffle/hide/revote/close_period/close_date
   epoch→datetime/public_voters), correct_answers/solution,
   reply_to → InputReplyToMessage, silent; message_id квитанции —
   из ответа (updates[].message / id UpdateShortMessage), фолбэк —
   скан свежих сообщений (маркер вопроса), не найден — None.
   user_api.poll_results: разбор ответа GetPollResults — семейство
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
   с превью «вопрос + варианты», алиас-резолвинг вызова); п180:
   пометка аккаунта карточки подтверждения — маршрутизация как у
   send (не «от бота» захардкожено); chat по умолчанию — текущий
   чат хода (п68/п70); промпт админа ведёт к survey (когда опрос,
   когда кнопки, голоса не приходят — итоги через survey_results);
   закрытие опроса (п139): «закрой» = сначала survey_results (итоги),
   потом delete, честная семантика; SENT_ORIGINS/BATCH_OPS —
   poll/send_poll/poll_results.
5. CLI: agent send-poll — парсинг (--options через «|», --public,
   --quiz/--correct N[,N] — п140 массив через запятую, --period,
   --close, --reply-to, --silent, --multi, --revote, --shuffle,
   --hide-results, --explanation, --description), валидация до
   отправки, сокет-команда send_poll, квитанция (п180: account).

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
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd  # noqa: E402
from tg_cli import user_api  # noqa: E402
from tg_cli.api import (MockApi, PollConfig, PollExtra,  # noqa: E402
                        TelegramApi, TelegramError)
from tg_cli.commands import CommandError, _agent_send_poll  # noqa: E402
from tg_cli.config import Config  # noqa: E402
from tg_cli.agentd_ops import OpsMixin  # noqa: E402
from tg_cli.agentd_tools import (HARNESS_TOOL_NAMES,  # noqa: E402
                                 HARNESS_TOOL_OP_ALIAS, HARNESS_TOOL_SCHEMAS)
from tg_cli.agentd_util import BATCH_OPS, SENT_ORIGINS  # noqa: E402
from tg_cli.agentd_harness import _TURN_SUMMARY_DELIVERY  # noqa: E402
from tg_cli.harness import _ADMIN_TOOLS_TAIL, _DELIVERY_TOOLS  # noqa: E402
from tg_cli import secrets_store  # noqa: E402

# telethon (п77): poll_results строит GetPollResultsRequest; п180:
# send_poll строит SendMediaRequest/InputMediaPoll/Poll (ttypes —
# реальные классы схемы: isinstance в _poll_resp_msg_id) — без
# Telethon файл пропускается, регрессия не краснеет целиком
try:
    import telethon  # noqa: F401
    from telethon.tl import types as ttypes  # noqa: F401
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
msg = cap.send_poll(123, 'Вопрос?', ['A', 'Б'],
                    PollConfig(is_anonymous=False, quiz=True,
                               correct_option_ids=[1]),
                    PollExtra(open_period=60, reply_to=5, silent=True))
method, params = cap.calls[0]
check('api: send_poll — метод sendPoll', method == 'sendPoll')
check('api: options — InputPollOption JSON-строка (п140)',
      params['options'] == json.dumps([{'text': 'A'}, {'text': 'Б'}],
                                      ensure_ascii=False))
check('api: question/chat_id', params['question'] == 'Вопрос?'
      and params['chat_id'] == 123)
check('api: викторина — type/correct_option_ids (массив, JSON)',
      params['type'] == 'quiz' and params['correct_option_ids'] == '[1]')
check('api: is_anonymous/open_period/reply_parameters/silent (п140)',
      params['is_anonymous'] is False and params['open_period'] == 60
      and params['reply_parameters'] == '{"message_id": 5}'
      and params['disable_notification'] is True)

cap2 = CaptureApi()
cap2.send_poll(1, 'Q?', ['A', 'B'],
               PollConfig(multiple=True, shuffle=True, hide_results=True,
                          revote=False),
               PollExtra(explanation='пояснение', description='описание'))
p2 = cap2.calls[0][1]
check('api: regular по умолчанию; новые флаги Bot API 10.5 (п140)',
      p2['type'] == 'regular' and 'correct_option_ids' not in p2
      and p2['is_anonymous'] is True and 'open_period' not in p2
      and p2['allows_multiple_answers'] is True
      and p2['shuffle_options'] is True
      and p2['hide_results_until_closes'] is True
      and p2['allows_revoting'] is False
      and p2['explanation'] == 'пояснение'
      and p2['description'] == 'описание')

cap3 = CaptureApi()
cap3.send_poll(1, 'Q?', ['A', 'B'])
p3 = cap3.calls[0][1]
check('api: пустые значения не шлются (п140: без reply_parameters/'
      'disable_notification/quiz-полей)',
      'reply_parameters' not in p3 and 'disable_notification' not in p3
      and 'correct_option_ids' not in p3 and 'explanation' not in p3
      and 'description' not in p3 and 'allows_revoting' not in p3)

cap4 = CaptureApi()
cap4.send_poll(1, 'Q?', ['A', 'B', 'C'], extra=PollExtra(close_date=999))
p4 = cap4.calls[0][1]
check('api: close_date — epoch-целое', p4['close_date'] == 999)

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
    контракта). _run/_store/log — стабы состояния для реальных
    _send_route/_bot_else_user (п180: маршрутизация опроса)."""

    def __init__(self):
        self.api = SimpleNamespace(send_poll=self._send_poll)
        self.polls = []       # (chat, question, options, poll, extra)
        self.lock = threading.Lock()
        self.inbox = []
        self.sent_lines = 0
        self.sent_log = []
        self.user_api = None
        self._user_state = ''
        self._chathistory = None
        # п180: состояние для _send_route/_bot_else_user
        self._run = SimpleNamespace(owner_id=None)
        self._store = SimpleNamespace(_chathistory=None)
        self.log = SimpleNamespace(info=lambda *a, **k: None)

    def _send_poll(self, chat, question, options, poll=None, extra=None):
        self.polls.append((chat, question, options, poll, extra))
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

    def _log_sent(self, chat, msg, text, origin, extra=None):
        rec = {'chat_id': chat,
               'message_id': (msg or {}).get('message_id'),
               'date': (msg or {}).get('date'), 'text': text,
               'origin': origin}
        if extra is not None:
            if extra.account:
                rec['account'] = extra.account
            if extra.media:
                rec['media'] = extra.media
        with self.lock:
            self.sent_log.append(rec)


d = FakeDaemon()
r = d.op_send_poll({'chat': 123, 'question': 'Что выбираем?',
                    'options': ['A', 'Б']})
chat, question, options, poll, extra = d.polls[0]
check('op_send_poll: квитанция (message_id/options/account)',
      r['message_id'] == 77 and r['options'] == 2
      and r['account'] == 'bot' and r['chat_id'] == 123)
check('op_send_poll: параметры ушли в api (анонимно по умолчанию; '
      'п140 — дефолты пусты)',
      chat == 123 and question == 'Что выбираем?'
      and options == ['A', 'Б']
      and poll.is_anonymous is True and poll.quiz is False
      and poll.correct_option_ids is None and poll.multiple is False
      and extra.explanation is None and extra.description is None
      and poll.revote is None and extra.reply_to is None)
check('op_send_poll: журнал — origin=poll, media=poll, текст [опрос]',
      d.sent_log and d.sent_log[0]['origin'] == 'poll'
      and d.sent_log[0]['media'] == 'poll'
      and d.sent_log[0]['text'].startswith('[опрос]'))

rejects = (
    ({'chat': 1, 'question': '', 'options': ['A', 'B']}, 'не указан вопрос'),
    ({'chat': 1, 'question': 'Q' * 301, 'options': ['A', 'B']},
     'слишком длинный'),
    ({'chat': 1, 'question': 'Q', 'options': ['A']}, '2–12'),
    ({'chat': 1, 'question': 'Q',
      'options': list('АБВГДЕЖЗИЙКЛМ')}, 'не более 12'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'A']}, 'дубль'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', '']}, 'пустая'),
    ({'chat': 1, 'question': 'Q', 'options': 'A|B'}, 'массив строк'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B' * 101]},
     'слишком длинный'),
    ({'chat': '@user', 'question': 'Q', 'options': ['A', 'B']},
     'user-клиент не подключён'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'quiz': True}, 'correct_option_ids'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'], 'quiz': True,
      'correct_option_ids': [5]}, 'вне диапазона'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'quiz': True, 'correct_option_ids': [0, 0]}, 'дубли индексов'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B', 'C'],
      'quiz': True, 'correct_option_ids': [0, 1]},
     'allows_multiple_answers'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'quiz': True, 'correct_option_ids': ['x']}, 'целых'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'correct_option_ids': [0]}, 'только с quiz'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'correct_option': 0}, 'только с quiz'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'open_period': 3}, 'лимит 5..2628000'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'open_period': 2628001}, 'лимит 5..2628000'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'open_period': 'abc'}, 'целое число'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'open_period': 60, 'close_date': int(time.time()) + 120},
     'только одно из'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'close_date': int(time.time()) - 10}, 'время закрытия'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'close_date': int(time.time()) + 2628001}, 'время закрытия'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'explanation': 'текст'}, 'только с quiz'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'quiz': True, 'correct_option_ids': [0],
      'explanation': 'E' * 201}, 'слишком длинный'),
    ({'chat': 1, 'question': 'Q', 'options': ['A', 'B'],
      'description': 'D' * 1025}, 'слишком длинный'),
)
for req, frag in rejects:
    try:
        d.op_send_poll(req)
        check(f'op_send_poll: отказ «{frag}»', False)
    except CommandError as e:
        check(f'op_send_poll: отказ «{frag}»', frag in str(e))

# викторина корректна (п140: correct_option_ids — массив, правильных
# может быть несколько; порядок в массиве не важен — сортируем)
d.polls.clear()
d.op_send_poll({'chat': 1, 'question': 'Столица?',
                'options': ['A', 'Б', 'В'],
                'quiz': True, 'correct_option_ids': [2, 0],
                'allows_multiple_answers': True})
check('op_send_poll: викторина проходит — correct_option_ids '
      'отсортирован (2,0 → 0,2); несколько правильных — с '
      'allows_multiple_answers (п140 live-правило)',
      d.polls and d.polls[0][3].quiz is True
      and d.polls[0][3].correct_option_ids == [0, 2]
      and d.polls[0][3].multiple is True)
d.polls.clear()
d.op_send_poll({'chat': 1, 'question': 'Столица?', 'options': ['A', 'Б'],
                'quiz': True, 'correct_option': 1})
check('op_send_poll: legacy correct_option (одиночный индекс) → [1]',
      d.polls and d.polls[0][3].correct_option_ids == [1])

# п140: новые параметры — passthrough в api
d.polls.clear()
d.op_send_poll({'chat': 1, 'question': 'Q?', 'options': ['A', 'B', 'C'],
                'allows_multiple_answers': True, 'shuffle_options': True,
                'hide_results_until_closes': True,
                'allows_revoting': False, 'description': 'Описание',
                'reply_to': 7, 'silent': True})
pc, px = d.polls[0][3], d.polls[0][4]
check('op_send_poll: п140 новые параметры → api (multiple/shuffle/'
      'hide/revote/description/reply_to/silent)',
      pc.multiple is True and pc.shuffle is True
      and pc.hide_results is True and pc.revote is False
      and px.description == 'Описание' and px.reply_to == 7
      and px.silent is True)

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

# ---- 2b. op_send_poll: dual-маршрутизация (п180) ------------------------------

# зона аккаунта (@username — Bot API не адресует) → user_api.send_poll
user_polls = []


def _user_send_poll(chat, question, options, poll=None, extra=None):
    user_polls.append((chat, question, options, poll, extra))
    return {'message_id': 91, 'date': 3}


d.user_api = SimpleNamespace(send_poll=_user_send_poll)
d._user_state = 'connected'
r = d.op_send_poll({'chat': '@user', 'question': 'Что выбираем?',
                    'options': ['A', 'Б'], 'description': 'Описание',
                    'quiz': True, 'correct_option_ids': [0],
                    'allows_multiple_answers': True})
check('op_send_poll (п180): зона аккаунта → user_api.send_poll '
      '(квитанция account=user)',
      r['account'] == 'user' and r['message_id'] == 91
      and r['chat_id'] == '@user' and r['options'] == 2
      and user_polls and user_polls[0][0] == '@user'
      and user_polls[0][1] == 'Что выбираем?')
check('op_send_poll (п180): параметры ушли в user_api (quiz/'
      'correct/multiple — passthrough PollConfig/PollExtra)',
      user_polls[0][3].quiz is True
      and user_polls[0][3].correct_option_ids == [0]
      and user_polls[0][3].multiple is True
      and user_polls[0][4].description == 'Описание')
check('op_send_poll (п180): description от аккаунта — note в '
      'квитанции (у MTProto-опроса нет поля описания)',
      'description не применён' in r.get('note', ''))
check('op_send_poll (п180): журнал — account=user, origin/media poll',
      d.sent_log[-1]['account'] == 'user'
      and d.sent_log[-1]['origin'] == 'poll'
      and d.sent_log[-1]['media'] == 'poll')

# auto-маршрут: бот не может (400) — фолбэк на аккаунт (как op_send)
d.polls.clear()


def _bot_poll_fail(chat, question, options, poll=None, extra=None):
    raise TelegramError('Bad Request: chat not found', 400)


d.api = SimpleNamespace(send_poll=_bot_poll_fail)
r = d.op_send_poll({'chat': 456, 'question': 'Q?',
                    'options': ['A', 'Б']})
check('op_send_poll (п180): auto — бот 400 → фолбэк на аккаунт '
      '(account=user)',
      r['account'] == 'user' and r['message_id'] == 91
      and user_polls[-1][0] == 456)
check('op_send_poll (п180): description нет — note в квитанции нет',
      'note' not in r)
d.api = SimpleNamespace(send_poll=d._send_poll)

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
    ua._rt = SimpleNamespace(client=client)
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

# ---- 3b. user_api.send_poll (п180): сборка запроса + message_id -------------


class FakeSendClient:
    """client(request) + get_messages(limit) — стаб send_poll (п180).

    resp — ответ sendMedia; msgs — сообщения для скан-фолбэка."""

    def __init__(self, resp, msgs=None):
        self._resp = resp
        self._msgs = msgs
        self.requests = []
        self.scans = 0

    def __call__(self, req):
        self.requests.append(req)
        return self._resp

    def get_messages(self, entity, limit=None):
        self.scans += 1
        return self._msgs if self._msgs is not None else []


def make_ua_send(client):
    """UserApi-стаб для send_poll (п180): _entity/_tl_call/_rt/_cfg/
    throttle — нулевые (паузы нет, таймаут фиктивный)."""
    ua = user_api.UserApi.__new__(user_api.UserApi)
    ua._entity = lambda chat_id: 'ENT'
    ua._tl_call = lambda fn, **kw: fn()
    ua._rt = SimpleNamespace(client=client)
    ua._cfg = SimpleNamespace(timeout=10, notify=None)
    ua.throttle_min = 0.0
    ua.throttle_max = 0.0
    return ua


# базовое создание: message_id из updates[].message; рецепт п180
client_s = FakeSendClient(SimpleNamespace(
    updates=[SimpleNamespace(message=SimpleNamespace(id=55))]))
out = make_ua_send(client_s).send_poll(123, 'Что выбираем?',
                                       ['Да', 'Нет'])
req = client_s.requests[0]
check('send_poll (п180): квитанция — message_id из updates[].message',
      out['message_id'] == 55 and out['chat'] == {'id': 123}
      and client_s.scans == 0)
check('send_poll (п180): SendMediaRequest — peer/message пустой/'
      'random_id',
      req.peer == 'ENT' and req.message == ''
      and isinstance(req.random_id, int) and req.random_id > 0
      and isinstance(req.media, ttypes.InputMediaPoll))
pl = req.media.poll
check('send_poll (п180): Poll(id=0, hash=0) — сервер создаёт новый '
      '(эмпирика п180)',
      pl.id == 0 and pl.hash == 0)
check('send_poll (п180): вопрос/варианты — TextWithEntities; '
      'option — UTF-8 байты текста',
      pl.question.text == 'Что выбираем?'
      and [a.text.text for a in pl.answers] == ['Да', 'Нет']
      and pl.answers[0].option == 'Да'.encode('utf-8')
      and pl.answers[1].option == 'Нет'.encode('utf-8'))
check('send_poll (п180): дефолты — флаги не выставлены '
      '(анонимно/не-викторина/без множественного выбора)',
      pl.public_voters is None and pl.quiz is None
      and pl.multiple_choice is None and pl.shuffle_answers is None
      and pl.hide_results_until_close is None
      and pl.revoting_disabled is None
      and pl.close_period is None and pl.close_date is None
      and req.silent is None and req.reply_to is None
      and req.media.correct_answers is None
      and req.media.solution is None)

# полный маппинг флагов Bot API + скан-фолбэк message_id
q2 = 'Столица?'
client_s2 = FakeSendClient(SimpleNamespace(updates=[]),
                           msgs=[SimpleNamespace(
                               id=77, media=SimpleNamespace(poll=(
                                   SimpleNamespace(question=(
                                       SimpleNamespace(text=q2))))))])
out2 = make_ua_send(client_s2).send_poll(
    9, q2, ['A', 'Б'],
    poll=PollConfig(is_anonymous=False, quiz=True,
                    correct_option_ids=[1], multiple=True,
                    shuffle=True, hide_results=True, revote=False),
    extra=PollExtra(open_period=60, reply_to=5, silent=True,
                    explanation='потому что', description='игнор'))
req2 = client_s2.requests[0]
pl2 = req2.media.poll
check('send_poll (п180): маппинг флагов — public_voters/quiz/'
      'multiple_choice/shuffle_answers/hide_results_until_close/'
      'revoting_disabled/close_period',
      pl2.public_voters is True and pl2.quiz is True
      and pl2.multiple_choice is True and pl2.shuffle_answers is True
      and pl2.hide_results_until_close is True
      and pl2.revoting_disabled is True and pl2.close_period == 60)
check('send_poll (п180): InputMediaPoll — correct_answers/'
      'solution (explanation)',
      req2.media.correct_answers == [1]
      and req2.media.solution == 'потому что')
check('send_poll (п180): silent/reply_to — SendMediaRequest '
      '(InputReplyToMessage)',
      req2.silent is True and req2.reply_to is not None
      and req2.reply_to.reply_to_msg_id == 5)
check('send_poll (п180): message_id — скан-фолбэк (маркер вопроса)',
      client_s2.scans == 1 and out2['message_id'] == 77)

# close_date: epoch → datetime (UTC) для MTProto Poll
client_s3 = FakeSendClient(SimpleNamespace(updates=[]))
make_ua_send(client_s3).send_poll(9, 'Q?', ['A', 'Б'],
                                  extra=PollExtra(close_date=1700000000))
pl3 = client_s3.requests[0].media.poll
check('send_poll (п180): close_date — epoch → datetime (UTC)',
      pl3.close_date == datetime.fromtimestamp(1700000000,
                                               tz=timezone.utc))

# UpdateShortMessage: .id — id сообщения самого апдейта
client_s4 = FakeSendClient(SimpleNamespace(updates=[ttypes.
                                            UpdateShortMessage(
                                                id=88, user_id=1,
                                                message='текст', pts=1,
                                                pts_count=1,
                                                date=None)]))
out4 = make_ua_send(client_s4).send_poll(9, 'Q?', ['A', 'Б'])
check('send_poll (п180): UpdateShortMessage — message_id = .id '
      '(скан не нужен)',
      out4['message_id'] == 88 and client_s4.scans == 0)

# сообщение не найдено нигде — квитанция честна (message_id=None)
client_s5 = FakeSendClient(SimpleNamespace(updates=[]), msgs=[])
out5 = make_ua_send(client_s5).send_poll(9, 'Q?', ['A', 'Б'])
check('send_poll (п180): сообщение не найдено — message_id=None '
      '(опрос создан, квитанция честна)',
      out5['message_id'] is None and client_s5.scans == 1)

# демо-режим user API: send_poll
demo_poll = user_api.MockUserApi().send_poll(1, 'Демо?', ['A', 'Б'])
check('MockUserApi: send_poll — демо-квитанция (п180)',
      demo_poll['message_id'] > 0
      and demo_poll['poll']['question'] == 'Демо?'
      and [o['text'] for o in demo_poll['poll']['options']]
      == ['A', 'Б'])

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
check('схема survey: options — массив строк; есть quiz/'
      'correct_option_ids/open_period/close_date/is_anonymous/'
      'reply_to (п140)',
      sv['parameters']['properties']['options']['type'] == 'array'
      and sv['parameters']['properties']['options']
          ['items']['type'] == 'string'
      and {'quiz', 'open_period', 'close_date', 'is_anonymous',
           'reply_to', 'correct_option_ids', 'chat',
           'allows_multiple_answers', 'explanation', 'description',
           'allows_revoting', 'shuffle_options',
           'hide_results_until_closes'}
      <= set(sv['parameters']['properties'])
      and 'correct_option' not in sv['parameters']['properties'])
check('схема survey (п140): correct_option_ids — массив целых',
      sv['parameters']['properties']['correct_option_ids']
          ['items']['type'] == 'integer')
check('схема survey (п180): описание — отправитель выбирает демон '
      '(маршрутизация по чату), description — только бот-режим',
      'Отправитель выбирает демон' in sv.get('description', '')
      and 'только в бот-режиме' in sv.get('description', ''))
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
check('промпт админа: survey — Bot API 10.5 (п140): 2-12 вариантов, '
      'correct_option_ids, новые режимы',
      '2-12 options' in _ADMIN_TOOLS_TAIL
      and 'correct_option_ids' in _ADMIN_TOOLS_TAIL
      and 'allows_multiple_answers' in _ADMIN_TOOLS_TAIL
      and 'hide_results_until_closes' in _ADMIN_TOOLS_TAIL)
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
        self.polls = []       # (chat, question, options, poll, extra)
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

    def send_poll(self, chat, question, options, poll=None, extra=None):
        self.polls.append((chat, question, options, poll, extra))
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

# п180: пометка аккаунта карточки подтверждения survey — маршрутизация
# (раньше «от бота» захардкожено): @username — зона аккаунта; чата нет
# — пометки нет (спрашивать нечего, op донесёт ошибку сам)
d2, api2 = make_daemon(confirm=False)
check('карточка подтверждения (п180): survey — пометка аккаунта по '
      'маршрутизации (_send_route): @username — от аккаунта владельца',
      d2._confirm_account_line('survey', {'chat': '@user'})
      == 'от аккаунта владельца')
check('карточка подтверждения (п180): survey — чата нет — пометки нет',
      d2._confirm_account_line('survey', {}) is None)

# survey_results — НЕ доставочный (гейт подтверждения не нужен):
# chat по умолчанию — текущий чат хода (п68/п70), маршрутизация на
# аккаунт демона
d2, api2 = make_daemon()
d2._turn_ctx._harness_chat = '555'
seen = {}
d2._user.user_api = SimpleNamespace(
    poll_results=lambda c, m: seen.update(chat=c, mid=m) or {'ok': 1})
d2._user._user_state = 'connected'
r = d2._harness_tool('survey_results', {'message_id': 9})
check('survey_results: chat по умолчанию — текущий чат хода; '
      'дошёл до аккаунта (chat=555, mid=9)',
      seen.get('chat') == '555' and seen.get('mid') == 9 and r == {'ok': 1})

# survey: инъекция чата текущего хода (chat не указан моделью)
d2, api2 = make_daemon(confirm=False)
d2._turn_ctx._harness_chat = '555'
r = d2._harness_tool('survey', {'question': 'Q?',
                                'options': ['A', 'Б']})
check('survey: chat по умолчанию — текущий чат хода',
      api2.polls and api2.polls[0][0] == '555')

# survey без чата и без контекста — честная ошибка
d2, api2 = make_daemon(confirm=False)
d2._turn_ctx._harness_chat = None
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
        return {'message_id': 42, 'date': 7, 'account': 'bot',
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
      and capd['params']['options'] == ['A', 'B', 'C']
      and capd['params']['correct_option_ids'] is None
      and capd['params']['allows_multiple_answers'] is False)
check('CLI: квитанция (message_id/date/options/account — п180)',
      out['ok'] is True and out['message_id'] == 42
      and out['options'] == 3 and out['account'] == 'bot')

capd, out = run_cli(['--options', 'A|B', '--public', '--quiz',
                     '--correct', '1', '77', 'Столица?', '--period',
                     '60', '--reply-to', '5', '--silent'])
p = capd['params']
check('CLI: --public → is_anonymous=False; викторина; период; цитата '
      '(correct_option_ids — массив, п140)',
      p['is_anonymous'] is False and p['quiz'] is True
      and p['correct_option_ids'] == [1] and p['open_period'] == 60
      and p['reply_to'] == 5 and p['silent'] is True
      and p['question'] == 'Столица?')

# п140: новые CLI-флаги
capd, out = run_cli(['--options', 'A|B|C', '--multi', '--shuffle',
                     '--hide-results', '--revote', '--description',
                     'Описание', '77', 'Выбери всех?', '--period',
                     '120'])
p = capd['params']
check('CLI (п140): --multi/--shuffle/--hide-results/--revote/'
      '--description → payload',
      p['allows_multiple_answers'] is True
      and p['shuffle_options'] is True
      and p['hide_results_until_closes'] is True
      and p['allows_revoting'] is True and p['description'] == 'Описание')

capd, out = run_cli(['--options', 'A|B|C', '--quiz', '--multi',
                     '--correct', '2,0', '77', 'Сколько планет?',
                     '--explanation', 'Их восемь'])
p = capd['params']
check('CLI (п140): --correct "2,0" + --multi → отсортированный массив '
      '[0, 2]; --explanation',
      p['correct_option_ids'] == [0, 2] and p['quiz'] is True
      and p['allows_multiple_answers'] is True
      and p['explanation'] == 'Их восемь')

cli_rejects = (
    (['123', 'Q?'], '--options'),
    (['123', 'Q?', '--options', 'A'], '2–12'),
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
    (['123', 'Q?', '--options', 'A|B', '--period', '3'],
     'лимит 5..2628000'),
    # п140:
    (['123', 'Q?', '--options', '|'.join('АБВГДЕЖЗИЙКЛМ')], '2–12'),
    (['123', 'Q?', '--options', 'A|B', '--quiz', '--correct', '1,1'],
     'дубли индексов'),
    (['123', 'Q?', '--options', 'A|B|C', '--quiz', '--correct',
      '0,1'], 'требует --multi'),
    (['123', 'Q?', '--options', 'A|B', '--period', '60', '--close',
      str(int(time.time()) + 120)], 'только одно из'),
    (['123', 'Q?', '--options', 'A|B', '--close',
      str(int(time.time()) - 10)], 'через 5..2628000 секунд'),
    (['123', 'Q?', '--options', 'A|B', '--explanation', 'текст'],
     'только с --quiz'),
    (['123', 'Q?', '--options', 'A|B', '--quiz', '--correct', '0',
      '--explanation', 'E' * 201], 'слишком длинный'),
    (['123', 'Q?', '--options', 'A|B', '--description', 'D' * 1025],
     'слишком длинный'),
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
# -*- coding: utf-8 -*-
"""Юнит-тесты кнопок-опросов send-тула (п119, решение владельца
2026-12-25): метка кнопки — число (1–99) или одна буква (стиль
«варианты пронумерованы в тексте сообщения, номера — в кнопках»);
жёсткая валидация + потолок 10 кнопок; демон сам раскладывает много
кнопок по рядам (поровну, потолок в ряду); кнопки — только бот-режим
(user-аккаунт нажатия не получает, auto-фолбэк на аккаунт потерял бы
клавиатуру — бот финален); нажатие — отдельный ход с меткой
«[нажатие кнопки «N» на сообщении #M]» (не steer: обычная очередь —
в конец, после текущего хода); клавиатура гасится после ответа
на опрос — нажатия кнопки или ЛЮБОГО сообщения в чате с
открытым опросом, кроме слэш-команд (вариант 1 владельца
2026-12-25: голый ответ без цитаты — норма; реестр опросов
демона, чужие кнопки CLI не трогаются); превью подтверждения
показывает кнопки; метка нажатия в chat_history; описание тула
и системный промпт админа ведут к стилю опроса.

Стабы: FakeAPI, потоки.
Запуск: python test_poll_buttons.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.agentd_chathistory_fmt import _chathistory_text
from tg_cli.agentd_tools import HARNESS_TOOL_SCHEMAS
from tg_cli.api import TelegramError
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli.harness import _ADMIN_TOOLS_TAIL
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_poll_unit'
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


class FakeAPI:
    def __init__(self, bot_fail=False):
        self.sent = []        # (chat, text, kwargs)
        self.kbd_drops = []   # (chat, message_id) — снятие клавиатуры
        self.bot_fail = bot_fail

    def send_message(self, chat, text, **kw):
        if self.bot_fail:
            raise TelegramError('403: бот заблокирован')
        self.sent.append((chat, text, kw))
        return {'message_id': len(self.sent), 'text': text}

    def answer_callback_query(self, callback_query_id, text=None):
        return True

    def send_chat_action(self, chat):
        return True

    def edit_message_reply_markup(self, chat, message_id):
        self.kbd_drops.append((chat, message_id))
        return True


def make_daemon(confirm=True, timeout=30, owner_id=ADMIN_ID,
                bot_fail=False):
    CFG_N[0] += 1
    d = TMP / f'cfg{CFG_N[0]}'
    d.mkdir(parents=True, exist_ok=True)
    p = d / 'cfg.json'
    data = {'token': 'x', 'owner_id': owner_id,
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                        'merge_window': 0, 'confirm': confirm,
                        'confirm_timeout': timeout}}
    p.write_text(json.dumps(data, ensure_ascii=False),
                 encoding='utf-8')
    api = FakeAPI(bot_fail=bot_fail)
    ctx = SimpleNamespace(config=Config(p), api=api)
    return agentd.AgentDaemon(ctx, None, 'allow'), api


def cb_upd(uid, data, mid, chat_id='123', text='вопрос?',
           author_id=ADMIN_ID, chat_type='private'):
    """Апдейт нажатия inline-кнопки (форма Bot API callback_query)."""
    return {'update_id': uid, 'callback_query': {
        'id': f'cb{uid}',
        'from': {'id': author_id, 'first_name': 'Артем'},
        'message': {'message_id': mid, 'date': 1700000000 + uid,
                    'chat': {'id': chat_id, 'type': chat_type,
                             'first_name': 'Артем'},
                    'text': text},
        'data': data}}


def msg_upd(uid, text, mid, chat_id='123', reply_to=None,
            author_id=ADMIN_ID, chat_type='private'):
    """Апдейт обычного сообщения (reply_to — номер цитируемого,
    форма Bot API reply_to_message)."""
    m = {'message_id': mid, 'date': 1700000000 + uid,
         'chat': {'id': chat_id, 'type': chat_type,
                  'first_name': 'Артем'},
         'from': {'id': author_id, 'first_name': 'Артем'},
         'text': text}
    if reply_to is not None:
        m['reply_to_message'] = {'message_id': reply_to,
                                 'date': 1700000000,
                                 'chat': {'id': chat_id,
                                          'type': chat_type},
                                 'text': 'вопрос?'}
    return {'update_id': uid, 'message': m}


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


d, api = make_daemon()

# ---- A. Валидация меток (_poll_buttons) ---------------------------

check('валидация: числа-строки проходят',
      d._poll_buttons({'buttons': ['1', '2', '3']}) == ['1', '2', '3'])
check('валидация: JSON-числа приводятся к строкам',
      d._poll_buttons({'buttons': [1, 2]}) == ['1', '2'])
check('валидация: одна латинская/кириллическая буква проходит',
      d._poll_buttons({'buttons': ['А', 'b']}) == ['А', 'b'])


def bad_buttons(name, req, frag):
    try:
        d._poll_buttons(req)
        check(name, False)
    except CommandError as e:
        check(name, frag in str(e))


bad_buttons('валидация: слово-метка — ошибка',
            {'buttons': ['Отлично']}, 'число 1–99 или одна буква')
bad_buttons('валидация: трёхзначное число — ошибка',
            {'buttons': ['100']}, 'число 1–99')
bad_buttons('валидация: две буквы — ошибка',
            {'buttons': ['ab']}, 'число 1–99')
bad_buttons('валидация: пустая метка — ошибка',
            {'buttons': ['  ']}, 'число 1–99')
bad_buttons('валидация: true/false — ошибка',
            {'buttons': [True]}, 'true/false')
bad_buttons('валидация: строка вместо массива — ошибка',
            {'buttons': '1;2'}, 'массив')
bad_buttons('валидация: пустой массив — ошибка',
            {'buttons': []}, 'пустой массив')
bad_buttons('валидация: дубль метки — ошибка',
            {'buttons': ['1', '1']}, 'дубль')
bad_buttons('валидация: потолок 10 — ошибка на 11-й',
            {'buttons': [str(i) for i in range(1, 12)]},
            'не более 10')
check('валидация: ровно 10 кнопок — можно',
      len(d._poll_buttons({'buttons': [str(i) for i in range(1, 11)]}))
      == 10)
check('валидация: ключа нет — [] (без кнопок)',
      d._poll_buttons({}) == [])

# ---- B. Ряды клавиатуры (_poll_rows) ------------------------------

rows10 = d._poll_rows([str(i) for i in range(1, 11)])
check('ряды: 10 кнопок — два ряда 5+5 (поровну)',
      [len(r) for r in rows10] == [5, 5])
check('ряды: 5 кнопок — один ряд (потолок 5 — уточнение владельца)',
      [len(r) for r in d._poll_rows(['1', '2', '3', '4', '5'])] == [5])
check('ряды: 7 кнопок — 4+3 (поровну)',
      [len(r) for r in d._poll_rows([str(i) for i in range(1, 8)])]
      == [4, 3])
check('ряды: 4 кнопки — один ряд',
      [len(r) for r in d._poll_rows(['1', '2', '3', '4'])] == [4])
check('ряды: 1 кнопка — один ряд',
      [len(r) for r in d._poll_rows(['1'])] == [1])
check('ряды: метка == callback_data',
      all(b['text'] == b['callback_data']
          for r in rows10 for b in r))

# ---- C. op_send: reply_markup, бот-гейт, реестр -------------------

r = d.op_send({'chat': '123', 'text': '1) Да 2) Нет',
               'buttons': ['1', '2']})
markup = json.loads(api.sent[-1][2].get('reply_markup') or '{}')
check('op_send: кнопки → inline_keyboard (один ряд)',
      [b['text'] for b in markup.get('inline_keyboard', [[]])[0]]
      == ['1', '2'] and r['message_id'] is not None)
check('op_send: реестр опросов — запись (chat, mid)',
      ('123', r['message_id']) in d._ui._poll_kb)
d.op_send({'chat': '123', 'text': 'без кнопок'})
check('op_send: без buttons — без reply_markup',
      not api.sent[-1][2].get('reply_markup'))
try:
    d.op_send({'chat': '-100', 'text': 'q', 'buttons': ['1']})
    check('op_send: кнопки в чат зоны аккаунта — ошибка', False)
except CommandError as e:
    check('op_send: кнопки в чат зоны аккаунта — ошибка',
          'только от бота' in str(e))
try:
    d.op_send({'chat': '123', 'text': 'q', 'buttons': ['1'],
               'kwargs': {'reply_markup': '{"inline_keyboard": []}'}})
    check('op_send: buttons + reply_markup — ошибка', False)
except CommandError as e:
    check('op_send: buttons + reply_markup — ошибка',
          'не склеиваются' in str(e))
try:
    d.op_send({'chat': '@user', 'text': 'q', 'buttons': ['1']})
    check('op_send: @username + кнопки — ошибка (бот не адресует)',
          False)
except CommandError:
    check('op_send: @username + кнопки — ошибка (бот не адресует)',
          True)

# кнопки идут напрямую через Bot API: _bot_else_user не дёргается —
# фолбэк на аккаунт потерял бы клавиатуру (п119 + п165)
captured = {}


def fake_route(tool, bot_call, user_call, chat=None, account_pref=None):
    captured['called'] = True
    return {'message_id': 7, 'text': 'ok'}, 'bot'


d2, api2 = make_daemon()
d2._bot_else_user = fake_route
r2b = d2.op_send({'chat': '123', 'text': 'q', 'buttons': ['1']})
check('op_send: кнопки — прямой вызов бота (_bot_else_user не вызван)',
      not captured.get('called') and r2b['account'] == 'bot'
      and api2.sent[-1][0] == '123')

# реестр: потолок — старые записи вытесняются
d3, api3 = make_daemon()
for i in range(101):
    d3.op_send({'chat': '123', 'text': f't{i}', 'buttons': ['1']})
check('реестр: потолок 100 — старая запись вытеснена',
      len(d3._ui._poll_kb) == 100
      and ('123', 1) not in d3._ui._poll_kb
      and ('123', 101) in d3._ui._poll_kb)

# ---- D. Нажатие: гашение клавиатуры + очередь ---------------------

d4, api4 = make_daemon()
r4 = d4.op_send({'chat': '123', 'text': '1) Да 2) Нет',
                 'buttons': ['1', '2']})
mid4 = r4['message_id']
d4._process_updates([cb_upd(1, '2', mid4, chat_id='123')])
check('нажатие: клавиатура гасится (пустая inline, текст остаётся)',
      api4.kbd_drops == [('123', mid4)])
check('нажатие: реестр очищен (повторное нажатие не гасит)',
      d4._ui._poll_kb == {})

# нажатие во время активного хода — НЕ steer, в конец очереди
d5, api5 = make_daemon()
d5._turn._harness_turn_chat = '123'
d5._turn._harness_turn_author = ADMIN_ID
d5._process_updates([cb_upd(2, '1', 999, chat_id='123')])
steer = d5._turn._harness_steer.get('123')
qitems = []
while not d5._turn._harness_q.empty():
    qitems.append(d5._turn._harness_q.get_nowait())
check('нажатие в ходе: не steer — обычная очередь (в конец)',
      not steer and len(qitems) == 1
      and qitems[0][1].get('type') == 'callback')
d5._turn._harness_turn_chat = None
d5._turn._harness_turn_author = None

# нажатие на чужое сообщение (не в реестре) — клавиатуру не трогаем
d6, api6 = make_daemon()
r6 = d6.op_send({'chat': '123', 'text': 'опрос', 'buttons': ['1']})
d6._process_updates([cb_upd(3, '5', 555, chat_id='123')])
check('нажатие: чужое сообщение (не в реестре) — без гашения',
      api6.kbd_drops == [] and ('123', r6['message_id']) in d6._ui._poll_kb)

# голый текст-ответ на опрос (фикс бага владельца 2026-12-25:
# при ответе сообщением кнопки оставались; вариант 1: ЛЮБОЕ
# сообщение в чате гасит опрос — ответ может быть без цитаты)
d10, api10 = make_daemon()
r10 = d10.op_send({'chat': '123', 'text': '1) Да 2) Нет',
                   'buttons': ['1', '2']})
mid10 = r10['message_id']
d10._process_updates([msg_upd(5, 'ни то ни сё, лучше ни', 1000,
                              chat_id='123')])
check('голое сообщение (без цитаты): клавиатура опроса гаснет',
      api10.kbd_drops == [('123', mid10)] and d10._ui._poll_kb == {})

# слэш-команда не гасит; чужой чат не гасит; любое сообщение —
# гасит ВСЕ открытые опросы чата
d11, api11 = make_daemon()
ra = d11.op_send({'chat': '123', 'text': 'A', 'buttons': ['1']})
rb = d11.op_send({'chat': '123', 'text': 'B', 'buttons': ['1']})
rc = d11.op_send({'chat': '999', 'text': 'C', 'buttons': ['1']})
d11._process_updates([msg_upd(6, '/status', 1001, chat_id='123')])
check('слэш-команда: клавиатуры не гаснутся',
      api11.kbd_drops == [] and len(d11._ui._poll_kb) == 3)
d11._process_updates([msg_upd(7, 'сообщение', 1002, chat_id='42')])
check('сообщение в ДРУГОМ чате: клавиатуры не гаснутся',
      api11.kbd_drops == [] and len(d11._ui._poll_kb) == 3)
d11._process_updates([msg_upd(8, 'любое сообщение', 1003,
                              chat_id='123')])
check('любое сообщение: все открытые опросы чата гаснут, '
      'чужие целы',
      sorted(api11.kbd_drops) == [('123', ra['message_id']),
                                  ('123', rb['message_id'])]
      and ('999', rc['message_id']) in d11._ui._poll_kb)

# confirm-нажатие поглощается механизмом подтверждения — poll-гейт
# его не трогает (реестр цел)
d7, api7 = make_daemon()
r7 = d7.op_send({'chat': '123', 'text': 'опрос', 'buttons': ['1']})
d7._process_updates([cb_upd(4, agentd.CONFIRM_OK_DATA,
                            r7['message_id'], chat_id='123')])
check('нажатие confirm:* — poll-гейт пропущен (реестр цел, '
      'гасит механизм подтверждения)',
      d7._ui._poll_kb != {} and len(api7.kbd_drops) == 1)

# ---- E. Строка для модели (_harness_input_text) + steer-фильтр ----

rec_priv = {'type': 'callback', 'message_id': 123, 'data': '2',
            'chat_type': 'private', 'text': 'исходный текст'}
check('модель: нажатие — строка с номером и номером сообщения',
      d._harness_input_text(rec_priv)
      == '[нажатие кнопки «2» на сообщении #123]')
rec_group = {'type': 'callback', 'message_id': 123, 'data': '2',
             'chat_type': 'supergroup', 'author': 'Артем',
             'author_id': '777', 'admin': True, 'text': 'x'}
check('модель: нажатие в группе — с автором',
      d._harness_input_text(rec_group)
      == '[нажатие кнопки «2» на сообщении #123 — автор «Артем» '
         '(777, владелец)]')
rec_nodata = {'type': 'callback', 'message_id': 123, 'data': None,
              'chat_type': 'private'}
check('модель: нажатие без data — общая метка',
      d._harness_input_text(rec_nodata)
      == '[нажатие кнопки на сообщении #123]')
rec_nomid = {'type': 'callback', 'message_id': None, 'data': '2'}
check('модель: нажатие без mid — общая метка',
      d._harness_input_text(rec_nomid) == '[нажатие кнопки]')
check('steer: нажатие не steer-ится; обычное сообщение — да',
      d._steerable({'type': 'callback', 'text': 'x'}) is False
      and d._steerable({'text': 'привет'}) is True)

# ---- F. Превью подтверждения показывает кнопки --------------------

d8, api8 = make_daemon()
res8 = {}


def run_confirm():
    res8['r'] = d8._harness_confirm_dispatch(
        'send', {'chat': '123', 'text': '1) Да 2) Нет',
                 'buttons': ['1', '2']})


t8 = threading.Thread(target=run_confirm, daemon=True)
t8.start()
check('превью: уведомление содержит строку «Кнопки: 1, 2»',
      wait_for(lambda: len(api8.sent) == 1)
      and 'Кнопки: 1, 2' in api8.sent[0][1])
d8._confirm_resolve({'text': '/ok'})
t8.join(5)
check('превью: после ок — отправка с клавиатурой в целевой чат',
      len(api8.sent) == 2 and api8.sent[1][0] == '123'
      and api8.sent[1][2].get('reply_markup'))

# ---- G. chat_history: метка нажатия -------------------------------

check('chat_history: нажатие — метка вместо дубля текста',
      _chathistory_text({'type': 'callback', 'data': '2',
                         'message_id': 123,
                         'text': 'исходный текст'})
      == '[нажатие кнопки «2» на сообщении #123]'
      and _chathistory_text({'text': 'привет'}) == 'привет')

# ---- H. Схема тула и системный промпт -----------------------------

send_props = next(s for s in HARNESS_TOOL_SCHEMAS
                  if s['function']['name'] == 'send'
                  )['function']['parameters']['properties']
check('схема: send имеет buttons (array), описание ведёт к опросу',
      send_props.get('buttons', {}).get('type') == 'array'
      and 'опрос' in send_props['buttons']['description']
      and '1–99' in send_props['buttons']['description'])
check('промпт: bullet про опросы с кнопками + формат нажатия',
      'Polls with buttons' in _ADMIN_TOOLS_TAIL
      and 'нажатие кнопки' in _ADMIN_TOOLS_TAIL)

# ---- I. E2E: гейт — личка владельца освобождена ------------------

d9, api9 = make_daemon()
r9 = d9._harness_confirm_dispatch(
    'send', {'chat': ADMIN_ID, 'text': '1) Да 2) Нет 3) Другое',
             'buttons': ['1', '2', '3']})
check('e2e: личка владельца — напрямую, клавиатура на месте, '
      'реестр заполнен',
      len(api9.sent) == 1 and api9.sent[0][0] == ADMIN_ID
      and api9.sent[0][2].get('reply_markup')
      and (ADMIN_ID, r9['message_id']) in d9._ui._poll_kb)


print(f'Всего проверок: {TOTAL}')
if FAILED:
    print(f'Провалов: {len(FAILED)} из {TOTAL}:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

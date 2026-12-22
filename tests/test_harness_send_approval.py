# -*- coding: utf-8 -*-
"""Юнит-тесты задач на подтверждение (п95, PROPOSALS.md): подтверждение
send-тула в чате бота (решение владельца 2026-12-22).

Проверяет: гейт (_harness_send) — флаг выключен / освобождение
(личка админа) / отправка напрямую; уведомление с кнопками в чат
подтверждения (имя чата человекочитаемое — getChat, кэш, при сбое
— сырой id; строки-подсказки /ok /cancel нет — решение владельца);
резолв — текст /ok /cancel (регистр не важен) и нажатия кнопок
(callback data); таймаут — авто-отмена; жёсткий /stop снимает
задачу; сбой уведомления — CommandError; админы не настроены —
фича пропущена; _process_updates — /ok поглощён (в inbox не кладётся,
ход не запускается), /ok без задачи — обычное сообщение; просроченное
нажатие поглощается тихо, чужие кнопки — как прежде; п84 — отмена
доставкой не считается (sent False, финал доставит демон).

Стабы: FakeAPI, FakeLLM, потоки.
Запуск: python test_harness_send_approval.py (cwd не важен).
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

from tg_cli import agentd
from tg_cli.api import TelegramError
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli.harness import Harness, _tool_cancelled

TMP = Path(tempfile.gettempdir()) / 'tgcli_confirm_unit'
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
    def __init__(self, fail_notify=False, chat_label=None):
        self.sent = []   # (chat, text, kwargs)
        self.fail_notify = fail_notify
        # getChat-стаб: dict — ответ; None — сбой (сеть/нет доступа)
        self.chat_label = chat_label
        self.chat_calls = []   # id-чатов, к которым обращались

    def send_message(self, chat, text, **kw):
        markup = kw.get('reply_markup')   # JSON-строка или None
        if (self.fail_notify and str(chat) == ADMIN_ID
                and markup and 'inline_keyboard' in markup):
            raise TelegramError('сетевой сбой')
        self.sent.append((chat, text, kw))
        return {'message_id': len(self.sent), 'text': text}

    def get_chat(self, chat_id):
        self.chat_calls.append(str(chat_id))
        if self.chat_label is None:
            raise TelegramError('чат боту не известен')
        return dict(self.chat_label)

    def send_chat_action(self, chat):
        return True


def make_daemon(confirm=True, timeout=30, admins=(ADMIN_ID,),
                fail_notify=False, chat_label=None):
    CFG_N[0] += 1
    p = TMP / f'cfg{CFG_N[0]}.json'
    data = {'token': 'x', 'admins': list(admins),
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                        'merge_window': 0, 'confirm': confirm,
                        'confirm_timeout': timeout}}
    p.write_text(json.dumps(data, ensure_ascii=False),
                 encoding='utf-8')
    api = FakeAPI(fail_notify=fail_notify, chat_label=chat_label)
    ctx = SimpleNamespace(config=Config(p), api=api)
    return agentd.AgentDaemon(ctx, None, 'allow'), api


def upd(uid, author_id, text=None, chat_id=None):
    m = {'message_id': uid, 'date': 1700000000 + uid,
         'chat': {'id': chat_id or author_id, 'type': 'private',
                  'first_name': 'Юзер'},
         'from': {'id': author_id, 'first_name': 'Юзер'}}
    if text is not None:
        m['text'] = text
    return {'update_id': uid, 'message': m}


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def run_send(d, chat='123', text='привет'):
    """_harness_send в потоке; результат — res['r']."""
    res = {}

    def _run():
        res['r'] = d._harness_send({'chat': chat, 'text': text})

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return res, t


# 1. Флаг выключен — отправка напрямую, без уведомления
d, api = make_daemon(confirm=False)
r = d._harness_send({'chat': '123', 'text': 'hi'})
check('флаг выкл: отправка напрямую, без уведомления',
      len(api.sent) == 1 and api.sent[0][0] == '123'
      and not api.sent[0][2].get('reply_markup')
      and (r or {}).get('message_id') is not None)

# 2. Освобождение — цель личка админа (чат бота)
d, api = make_daemon()
r = d._harness_send({'chat': ADMIN_ID, 'text': 'hi'})
check('освобождение: личка админа — напрямую, без уведомления',
      len(api.sent) == 1 and api.sent[0][0] == ADMIN_ID
      and not api.sent[0][2].get('reply_markup'))

# 3. /ok — уведомление с кнопками, отправка, квитанция
d, api = make_daemon(chat_label={'first_name': 'Цель',
                                 'username': 'target'})
res, t = run_send(d)
check('ок: уведомление в чат подтверждения (цель + текст)',
      wait_for(lambda: len(api.sent) == 1)
      and api.sent[0][0] == ADMIN_ID
      and 'Задача на подтверждение' in api.sent[0][1]
      and 'В чат: Цель (@target)' in api.sent[0][1]
      and 'привет' in api.sent[0][1])
note3 = api.sent[0][1] if api.sent else ''
check('ок: подсказки /ok /cancel в уведомлении нет (решение '
      'владельца: шум)',
      'Подтвердить' not in note3 and '/ok' not in note3
      and 'таймаут' not in note3.lower())
markup = json.loads(api.sent[0][2].get('reply_markup') or '{}')
btns = (markup.get('inline_keyboard') or [[None]])[0]
check('ок: кнопки ✅/❌ с callback data (JSON-строка)',
      [b.get('callback_data') for b in btns]
      == [agentd.CONFIRM_OK_DATA, agentd.CONFIRM_CANCEL_DATA])
check('ок: /ok поглощён механизмом',
      d._confirm_resolve({'text': '/ok', 'admin': True}) is True)
t.join(5)
check('ок: отправка выполнена после подтверждения',
      any(c == '123' for c, _, _ in api.sent[1:]))
check('ок: квитанция LLM (message_id, chat_id)',
      (res.get('r') or {}).get('message_id') is not None
      and (res.get('r') or {}).get('chat_id') == '123')
check('ок: задача завершена (_confirm None)', d._confirm is None)

# 4. /cancel — статус «Отменено владельцем» (регистр не важен)
d, api = make_daemon()
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
d._confirm_resolve({'text': ' /CANCEL '})   # strip + регистр
t.join(5)
check('отмена: статус «Отменено владельцем»',
      res.get('r') == 'Отменено владельцем')
check('отмена: в целевой чат ничего не ушло',
      all(c != '123' for c, _, _ in api.sent))

# 5. Нажатие кнопки (callback data) резолвит задачу
d, api = make_daemon()
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
d._confirm_resolve({'data': agentd.CONFIRM_CANCEL_DATA})
t.join(5)
check('кнопка: confirm:cancel резолвит задачу',
      res.get('r') == 'Отменено владельцем')

# 6. Таймаут — авто-отмена с честным статусом
d, api = make_daemon(timeout=0.3)
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
t.join(5)
check('таймаут: авто-отмена, статус честный',
      str(res.get('r')).startswith('Отменено: таймаут подтверждения'))
check('таймаут: задача завершена', d._confirm is None)

# 7. Жёсткий /stop снимает задачу (воркер на Event.wait)
d, api = make_daemon()
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
d._harness_turn_chat = '100'    # чат активного хода
d._check_interrupt({'text': '/stop', 'chat_id': '100',
                    'message_id': 1, 'author_id': ADMIN_ID})
t.join(5)
check('стоп: жёсткий /stop снимает задачу',
      res.get('r') == 'Отменено владельцем')
d._harness_stop.clear()
d._harness_turn_chat = None

# 8. /ok без задачи — обычный текст (не поглощается)
d, api = make_daemon()
check('без задачи: /ok не поглощён',
      d._confirm_resolve({'text': '/ok'}) is False)

# 9. Просроченное нажатие кнопки — поглощается тихо
check('просрочка: нажатие confirm-кнопки без задачи поглощено',
      d._confirm_resolve({'data': agentd.CONFIRM_OK_DATA}) is True)

# 10. Чужая кнопка — как прежде
check('чужая кнопка: не наше дело',
      d._confirm_resolve({'data': 'menu:x'}) is False)

# 11. Сбой уведомления — CommandError (решение владельца: отправка
#     падает с честной ошибкой), задача не висит
d, api = make_daemon(fail_notify=True)
try:
    d._harness_send({'chat': '123', 'text': 'hi'})
    check('сбой уведомления: CommandError', False)
except CommandError as e:
    check('сбой уведомления: CommandError',
          'не удалось уведомить владельца' in str(e))
check('сбой уведомления: задача не осталась', d._confirm is None)

# 12. Админы не настроены — фича пропущена (отправка напрямую)
d, api = make_daemon(admins=())
r = d._harness_send({'chat': '123', 'text': 'hi'})
check('без админов: подтверждение пропущено — отправка напрямую',
      any(c == '123' for c, _, _ in api.sent)
      and (r or {}).get('message_id') is not None)

# 12b. Имя чата в уведомлении (п95, решение владельца 2026-12-22):
#      человекочитаемое (getChat), кэш, при сбое — сырой id
d, api = make_daemon(chat_label={'title': 'Принц',
                                 'username': 'elqelinho'})
check('имя чата: группа — title + @username',
      d._chat_label('-100500') == 'Принц (@elqelinho)')
check('имя чата: кэш — get_chat один раз на чат',
      d._chat_label('-100500') == 'Принц (@elqelinho)'
      and api.chat_calls == ['-100500'])
d, api = make_daemon(chat_label=None)   # get_chat падает
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
d._confirm_resolve({'text': '/cancel'})
t.join(5)
check('имя чата: сбой getChat — сырой id в уведомлении',
      'В чат: 123' in (api.sent[0][1] if api.sent else ''))

# 13. _process_updates: /ok поглощён — inbox пуст, ход не запущен
d, api = make_daemon()
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
d._process_updates([upd(1, ADMIN_ID, '/ok')])
t.join(5)
check('updates: /ok поглощён — inbox пуст', len(d.inbox) == 0)
check('updates: отправка выполнена после /ok',
      any(c == '123' for c, _, _ in api.sent[1:]))

# 14. _process_updates: /ok без задачи — обычная запись inbox
d, api = make_daemon()
d._process_updates([upd(1, ADMIN_ID, '/ok')])
check('updates: /ok без задачи — запись inbox',
      len(d.inbox) == 1 and d.received == 1)

# 15. п84: маркеры отмены
check('п84: _tool_cancelled — строки отмены да, квитанция/ошибка нет',
      _tool_cancelled('Отменено владельцем')
      and _tool_cancelled('Отменено: таймаут подтверждения (30 с)')
      and not _tool_cancelled({'message_id': 1})
      and not _tool_cancelled('Ошибка инструмента: x'))


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)

    def complete(self, messages, tools=None):
        item = (self.script.pop(0)
                if len(self.script) > 1 else self.script[0])
        return item


def text_resp(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def tool_resp(calls):
    return {'text': None, 'tool_calls': calls,
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


# 16. п84 интеграция: отменённый send — sent False (финал доставит
#     демон); контрольный успех-квитанция — sent True
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'send',
                           'arguments': {}}]),
               text_resp('не стал отправлять — отменено')])
h = Harness(llm, executor=lambda n, a: 'Отменено владельцем')
r = h.handle('100', 'отправь', is_admin=True)
check('п84: отмена — sent False (финал доставит демон)',
      r.get('sent') is False)
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'send',
                           'arguments': {}}]),
               text_resp('отправлено')])
h = Harness(llm, executor=lambda n, a: {'chat_id': '123',
                                        'message_id': 1})
r = h.handle('100', 'отправь', is_admin=True)
check('п84: успех-квитанция — sent True', r.get('sent') is True)

print(f'всего проверок: {TOTAL}')
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

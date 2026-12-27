# -*- coding: utf-8 -*-
"""Юнит-тесты задач на подтверждение (п95, PROPOSALS.md): подтверждение
доставочных тулов (send, send_media, forward, send_later) и
постановки задания (schedule add) в чате бота (решение владельца
2026-12-22; расширение на все доставочные тулы — после живого теста
отправки фото; schedule — после живого кейса рестарта по расписанию:
вызов add всегда подтверждается, освобождение «личка админа» на
schedule не распространяется).

Проверяет: гейт (_harness_send/_harness_confirm_dispatch) — флаг
выключен / освобождение (личка админа, кроме schedule) / отправка
напрямую; уведомление с кнопками в чат подтверждения (имя чата
человекочитаемое — getChat, кэш, при сбое — сырой id; строки-
подсказки /ok /cancel нет — решение владельца); превью по тулу
(Текст/Медиа/Пересылка/Копия; schedule — без заголовка блока,
правка владельца 2026-12-22); резолв — текст /ok /cancel
(регистр не важен) и нажатия кнопок (callback data); таймаут —
авто-отмена; кнопки сообщения гасятся после резолва (кнопка/
текст), просроченного нажатия и таймаута (запрос владельца
2026-12-22); жёсткий /stop снимает задачу; сбой уведомления —
CommandError; админы не настроены — фича пропущена; _process_updates
— /ok поглощён (в inbox не кладётся, ход не запускается), /ok без
задачи — обычное сообщение; просроченное нажатие поглощается тихо,
чужие кнопки — как прежде; send_later — гейт при постановке в
очередь; schedule — гейт на add (del/list напрямую, превью
«Задание»); п79.3/п80 — reschedule/skip тоже подтверждаются
(превью старое → новое, skip once — «пропущено»); п84 — отмена
доставкой не считается (sent False, финал доставит демон).

Стабы: FakeAPI, FakeLLM, потоки.
Запуск: python test_harness_send_approval.py (cwd не важен).
"""
import json
import re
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
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.api import TelegramError
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli.harness import Harness, _tool_cancelled, HandleOpts, RunOpts
from tg_cli.scheduler import ScheduleOpts
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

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
        self.kbd_drops = []   # (chat, message_id) — снятие клавиатуры
        self.fail_drop = False   # сбой editMessageReplyMarkup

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

    def edit_message_reply_markup(self, chat, message_id):
        # снятие inline-кнопок (запрос владельца 2026-12-22)
        if self.fail_drop:
            raise TelegramError('сбой снятия клавиатуры')
        self.kbd_drops.append((chat, message_id))
        return True

    # доставочные тулы (п95: гейт на send_media/forward/send_later)
    def send_photo(self, chat, src, caption=None, reply_id=None,
                   silent=None):
        self.sent.append((chat, f'[photo {src}]', {}))
        return {'message_id': 501, 'date': 1}

    def forward_message(self, frm, to, mid):
        self.sent.append((to, f'[fwd {frm}:{mid}]', {}))
        return {'message_id': 502, 'date': 1}

    def copy_message(self, frm, to, mid):
        self.sent.append((to, f'[copy {frm}:{mid}]', {}))
        return {'message_id': 503, 'date': 1}


def make_daemon(confirm=True, timeout=30, owner_id=ADMIN_ID,
                fail_notify=False, chat_label=None):
    # каждый демон — свой подкаталог: runtime.db (таблица schedule)
    # и chat_history.db резолвятся от пути конфига (schedule-секции
    # не должны видеть задания/историю других демонов)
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


def run_confirm(d, op, req):
    """Гейт доставочного тула в потоке; результат — res['r']."""
    res = {}

    def _run():
        res['r'] = d._harness_confirm_dispatch(op, req)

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
check('ок: кнопки «✅ Ок»/«❌ Отмена» с callback data (JSON-строка)',
      [b.get('text') for b in btns] == ['✅ Ок', '❌ Отмена']
      and [b.get('callback_data') for b in btns]
      == [agentd.CONFIRM_OK_DATA, agentd.CONFIRM_CANCEL_DATA])
check('ок: /ok поглощён механизмом',
      d._confirm_resolve({'text': '/ok', 'admin': True}) is True)
check('ок: кнопки сообщения гасятся при резолве текстом',
      api.kbd_drops == [(ADMIN_ID, 1)])
t.join(5)
check('ок: отправка выполнена после подтверждения',
      any(c == '123' for c, _, _ in api.sent[1:]))
check('ок: квитанция LLM (message_id, chat_id)',
      (res.get('r') or {}).get('message_id') is not None
      and (res.get('r') or {}).get('chat_id') == '123')
check('ок: задача завершена (_confirm None)', d._ui._confirm is None)

# 4. /cancel — статус «Отменено владельцем» (регистр не важен)
d, api = make_daemon()
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
d._confirm_resolve({'text': ' /CANCEL '})   # strip + регистр
t.join(5)
check('отмена: статус «Отменено владельцем»',
      res.get('r') == 'Отменено владельцем')
check('отмена: кнопки сообщения гасятся (текст /cancel)',
      api.kbd_drops == [(ADMIN_ID, 1)])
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
check('кнопка: нажатие — кнопки сообщения гасятся',
      api.kbd_drops == [(ADMIN_ID, 1)])

# 6. Таймаут — авто-отмена с честным статусом
d, api = make_daemon(timeout=0.3)
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
t.join(5)
check('таймаут: авто-отмена, статус честный',
      str(res.get('r')).startswith('Отменено: таймаут подтверждения'))
check('таймаут: задача завершена', d._ui._confirm is None)
check('таймаут: кнопки сообщения гасятся (задача протухла)',
      api.kbd_drops == [(ADMIN_ID, 1)])

# 7. Жёсткий /stop снимает задачу (воркер на Event.wait)
d, api = make_daemon()
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
d._turn._harness_turn_chat = '100'    # чат активного хода
d._check_interrupt({'text': '/stop', 'chat_id': '100',
                    'message_id': 1, 'author_id': ADMIN_ID})
t.join(5)
check('стоп: жёсткий /stop снимает задачу',
      res.get('r') == 'Отменено владельцем')
d._turn._harness_stop.clear()
d._turn._harness_turn_chat = None

# 8. /ok без задачи — обычный текст (не поглощается)
d, api = make_daemon()
check('без задачи: /ok не поглощён',
      d._confirm_resolve({'text': '/ok'}) is False)

# 9. Просроченное нажатие кнопки — поглощается тихо; кнопки гасятся
#    по id из самого колбэка (сообщение висит без задачи)
check('просрочка: нажатие confirm-кнопки без задачи поглощено',
      d._confirm_resolve({'data': agentd.CONFIRM_OK_DATA}) is True)
check('просрочка: кнопки сняты по id из колбэка',
      d._confirm_resolve({'data': agentd.CONFIRM_OK_DATA,
                          'chat_id': '555', 'message_id': 42}) is True
      and api.kbd_drops == [('555', 42)])

# 10. Чужая кнопка — как прежде
check('чужая кнопка: не наше дело',
      d._confirm_resolve({'data': 'menu:x'}) is False)

# 10b. Сбой снятия кнопок — best-effort: резолв и отправка живы
d, api = make_daemon()
res, t = run_send(d)
wait_for(lambda: len(api.sent) == 1)
api.fail_drop = True
check('сбой кнопок: резолв /ok не ломается (best-effort)',
      d._confirm_resolve({'text': '/ok', 'admin': True}) is True)
t.join(5)
check('сбой кнопок: отправка выполнена после подтверждения',
      any(c == '123' for c, _, _ in api.sent[1:]))

# 11. Сбой уведомления — CommandError (решение владельца: отправка
#     падает с честной ошибкой), задача не висит
d, api = make_daemon(fail_notify=True)
try:
    d._harness_send({'chat': '123', 'text': 'hi'})
    check('сбой уведомления: CommandError', False)
except CommandError as e:
    check('сбой уведомления: CommandError',
          'не удалось уведомить владельца' in str(e))
check('сбой уведомления: задача не осталась', d._ui._confirm is None)

# 12. Админ не настроен — фича пропущена (отправка напрямую)
d, api = make_daemon(owner_id=None)
r = d._harness_send({'chat': '123', 'text': 'hi'})
check('без админа: подтверждение пропущено — отправка напрямую',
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
check('updates: /ok поглощён — inbox пуст', len(d._inbox.inbox) == 0)
check('updates: отправка выполнена после /ok',
      any(c == '123' for c, _, _ in api.sent[1:]))

# 14. _process_updates: /ok без задачи — обычная запись inbox
d, api = make_daemon()
d._process_updates([upd(1, ADMIN_ID, '/ok')])
check('updates: /ok без задачи — запись inbox',
      len(d._inbox.inbox) == 1 and d._inbox.received == 1)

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
h = Harness(llm, run=RunOpts(executor=lambda n, a: 'Отменено владельцем'))
r = h.handle('100', 'отправь', opts=HandleOpts(is_admin=True))
check('п84: отмена — sent False (финал доставит демон)',
      r.get('sent') is False)
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'send',
                           'arguments': {}}]),
               text_resp('отправлено')])
h = Harness(llm, run=RunOpts(executor=lambda n, a: {'chat_id': '123', 'message_id': 1}))
r = h.handle('100', 'отправь', opts=HandleOpts(is_admin=True))
check('п84: успех-квитанция — sent True', r.get('sent') is True)

# 17. send_media: гейт — уведомление (Медиа: тип/файл/подпись),
#     отмена — статус, в целевой чат ничего
d, api = make_daemon(chat_label={'title': 'Цель'})
res, t = run_confirm(d, 'send_media',
                     {'kind': 'photo', 'chat': '123',
                      'source': 'C:\\tmp\\фото.jpg',
                      'caption': 'взгляни'})
check('send_media: уведомление (Медиа: тип + файл + подпись)',
      wait_for(lambda: len(api.sent) == 1)
      and 'send_media' in api.sent[0][1]
      and 'photo (фото.jpg)' in api.sent[0][1]
      and 'Подпись: взгляни' in api.sent[0][1])
d._confirm_resolve({'text': '/cancel'})
t.join(5)
check('send_media: отмена — статус, в целевой чат ничего',
      res.get('r') == 'Отменено владельцем'
      and all(c != '123' for c, _, _ in api.sent))

# 17b. send_media: ок — отправка выполнена
d, api = make_daemon(chat_label={'title': 'Цель'})
res, t = run_confirm(d, 'send_media',
                     {'kind': 'photo', 'chat': '123',
                      'source': 'x.jpg'})
wait_for(lambda: len(api.sent) == 1)
d._confirm_resolve({'text': '/ok'})
t.join(5)
check('send_media: ок — отправка выполнена',
      api.sent[-1][0] == '123'
      and api.sent[-1][1] == '[photo x.jpg]'
      and (res.get('r') or {}).get('message_id') == 501)

# 18. forward: гейт — уведомление (Пересылка: номер/источник),
#     ок — forwardMessage
d, api = make_daemon(chat_label={'title': 'Цель'})
res, t = run_confirm(d, 'forward', {'to': '123', 'from': '456',
                                    'mid': 42})
check('forward: уведомление (Пересылка + номер + источник)',
      wait_for(lambda: len(api.sent) == 1)
      and 'forward' in api.sent[0][1]
      and 'Пересылка:' in api.sent[0][1]
      and 'Сообщение #42' in api.sent[0][1]
      and 'Откуда:' in api.sent[0][1])
d._confirm_resolve({'data': agentd.CONFIRM_OK_DATA})
t.join(5)
check('forward: ок — forwardMessage выполнена',
      api.sent[-1] == ('123', '[fwd 456:42]', {}))

# 18b. forward copy: заголовок блока «Копия»
d, api = make_daemon(chat_label={'title': 'Цель'})
res, t = run_confirm(d, 'forward', {'to': '123', 'from': '456',
                                    'mid': 7, 'mode': 'copy'})
wait_for(lambda: len(api.sent) == 1)
check('forward copy: заголовок блока «Копия»',
      'Копия:' in api.sent[0][1] and 'Пересылка:' not in api.sent[0][1])
d._confirm_resolve({'text': '/cancel'})
t.join(5)

# 19. send_later: гейт при постановке в очередь (доставка потом)
d, api = make_daemon(chat_label={'title': 'Цель'})
res, t = run_confirm(d, 'send_later',
                     {'send_at': 0, 'chat': '123', 'text': 'отложенное'})
check('send_later: уведомление (блок Текст)',
      wait_for(lambda: len(api.sent) == 1)
      and 'send_later' in api.sent[0][1]
      and 'отложенное' in api.sent[0][1])
d._confirm_resolve({'text': '/cancel'})
t.join(5)
check('send_later: отмена — очередь пуста',
      res.get('r') == 'Отменено владельцем' and d._run.queue == [])
res, t = run_confirm(d, 'send_later',
                     {'send_at': 0, 'chat': '123', 'text': 'отложенное 2'})
wait_for(lambda: len(api.sent) == 2)
d._confirm_resolve({'text': '/ok'})
t.join(5)
check('send_later: ок — в очереди', len(d._run.queue) == 1
      and d._run.queue[0]['text'] == 'отложенное 2')

# 20. Флаг выкл / освобождение (личка админа) — все доставочные тулы
#     напрямую (без уведомления)
cases = [
    ('send', {'chat': '123', 'text': 'a'}, 'sent'),
    ('send_media', {'kind': 'photo', 'chat': '123', 'source': 'x.jpg'},
     'sent'),
    ('forward', {'to': '123', 'from': '456', 'mid': 1}, 'sent'),
    ('send_later', {'send_at': 0, 'chat': '123', 'text': 'b'}, 'queue'),
]
for op, req, where in cases:
    d, api = make_daemon(confirm=False)
    d._harness_confirm_dispatch(op, req)
    ok = ((len(d._run.queue) == 1) if where == 'queue'
          else any(c == '123' for c, _, _ in api.sent))
    check(f'флаг выкл: {op} — напрямую ({where})', ok)
    d, api = make_daemon()
    req2 = dict(req)
    req2['to' if op == 'forward' else 'chat'] = ADMIN_ID
    d._harness_confirm_dispatch(op, req2)
    ok = ((len(d._run.queue) == 1) if where == 'queue'
          else any(c == ADMIN_ID for c, _, _ in api.sent))
    check(f'освобождение: {op} (личка админа) — напрямую', ok)

# 21. Чата нет в аргументах — op сам честно доносит (спрашивать нечего)
d, api = make_daemon()
try:
    d._harness_confirm_dispatch('forward', {'from': '456', 'mid': 1})
    check('forward: нет to — CommandError, без уведомления', False)
except CommandError as e:
    check('forward: нет to — CommandError, без уведомления',
          'нужны to' in str(e) and api.sent == [])

# 22. schedule (add): гейт — уведомление (Задание: Текст + Когда),
#     отмена — задания нет, ок — задание создано. Флаг админ-хода
#     ставится воркером харнеса до вызова тулов (op_schedule его
#     требует — как в реальном потоке).
d, api = make_daemon(chat_label={'title': 'Цель'})
d._turn_ctx._harness_is_admin = True
res, t = run_confirm(d, 'schedule',
                     {'action': 'add', 'chat': '123',
                      'text': 'напомни про погоду', 'in': '30m'})
check('schedule: уведомление (без заголовка блока; Когда до '
      'инструкции; дата + одноразовая)',
      wait_for(lambda: len(api.sent) == 1)
      and 'schedule' in api.sent[0][1]
      and 'напомни про погоду' in api.sent[0][1]
      and 'В чат: Цель\nКогда:' in api.sent[0][1]
      and re.search(r'Когда: \d{2}\.\d{2}\.\d{4} \d{2}:\d{2} '
                    r'\(через 30 минут\) — одноразовая',
                    api.sent[0][1])
      and 'Задание:\nнапомни про погоду' in api.sent[0][1]
      and api.sent[0][1].index('Когда:')
      < api.sent[0][1].index('Задание:\nнапомни'))
d._confirm_resolve({'text': '/cancel'})
t.join(5)
check('schedule: отмена — задания нет',
      res.get('r') == 'Отменено владельцем'
      and d._store.scheduler.list_jobs() == [])
res, t = run_confirm(d, 'schedule',
                     {'action': 'add', 'chat': '123',
                      'text': 'задача', 'in': '10m', 'name': 'тест'})
wait_for(lambda: len(api.sent) == 2)
check('schedule: уведомление (Имя)', 'Имя: тест' in api.sent[1][1])
d._confirm_resolve({'text': '/ok'})
t.join(5)
check('schedule: ок — задание создано',
      len(d._store.scheduler.list_jobs()) == 1)

# 22b. Когда: at — дата + одноразовая; every — первое срабатывание +
#      расписание повтора + периодическая (интервал и якорный)
d, api = make_daemon(chat_label={'title': 'Цель'})
d._turn_ctx._harness_is_admin = True
# at с датой — дата динамическая (образец test_scheduler секция 16e:
# захардкоженная дата прухнет, когда пройдёт — parse_at ответит
# «дата в прошлом», и превью покажет сырое значение без метки)
at_str = time.strftime('%d.%m.%Y %H:%M',
                       time.localtime(time.time() + 86400))
res, t = run_confirm(d, 'schedule',
                     {'action': 'add', 'chat': '123',
                      'text': 'x', 'at': at_str})
wait_for(lambda: len(api.sent) == 1)
check('schedule: at — дата + одноразовая',
      f'{at_str} — одноразовая' in api.sent[0][1])
d._confirm_resolve({'text': '/cancel'})
t.join(5)
res, t = run_confirm(d, 'schedule',
                     {'action': 'add', 'chat': '123',
                      'text': 'x', 'every': '2h'})
wait_for(lambda: len(api.sent) == 2)
check('schedule: every интервал — первое + каждые + периодическая',
      'первое' in api.sent[1][1]
      and 'затем каждые 2 часа' in api.sent[1][1]
      and 'периодическая' in api.sent[1][1])
d._confirm_resolve({'text': '/cancel'})
t.join(5)
res, t = run_confirm(d, 'schedule',
                     {'action': 'add', 'chat': '123',
                      'text': 'x', 'every': 'daily 09:00'})
wait_for(lambda: len(api.sent) == 3)
check('schedule: every якорный — расписание + периодическая',
      'первое' in api.sent[2][1]
      and 'затем ежедневно 09:00' in api.sent[2][1]
      and 'периодическая' in api.sent[2][1])
d._confirm_resolve({'text': '/cancel'})
t.join(5)

# 22c. schedule del/list — без гейта (напрямую, диспетчер)
d, api = make_daemon()
d._turn_ctx._harness_is_admin = True
r = d._harness_tool('schedule', {'action': 'list'})
check('schedule list: без гейта — напрямую',
      r.get('ok') is True and api.sent == [])

# 23. schedule: флаг выкл — напрямую; личка админа — подтверждение
#     (освобождения на schedule нет — решение владельца 2026-12-22)
d, api = make_daemon(confirm=False)
d._turn_ctx._harness_is_admin = True
d._harness_confirm_dispatch('schedule',
                            {'action': 'add', 'chat': '123',
                             'text': 'x', 'in': '5m'})
check('schedule флаг выкл: напрямую — задание создано',
      len(d._store.scheduler.list_jobs()) == 1 and api.sent == [])
d, api = make_daemon()
d._turn_ctx._harness_is_admin = True
res, t = run_confirm(d, 'schedule',
                     {'action': 'add', 'chat': ADMIN_ID,
                      'text': 'x', 'in': '5m'})
check('schedule: личка админа — подтверждение (освобождения нет)',
      wait_for(lambda: len(api.sent) == 1)
      and 'schedule' in api.sent[0][1])
d._confirm_resolve({'text': '/ok'})
t.join(5)
check('schedule: личка админа — после ок задание создано',
      len(d._store.scheduler.list_jobs()) == 1)

# 23b. schedule без чата — op сам доносит (спрашивать нечего)
d, api = make_daemon()
d._turn_ctx._harness_is_admin = True
try:
    d._harness_confirm_dispatch('schedule',
                                {'action': 'add', 'text': 'x',
                                 'in': '5m'})
    check('schedule: нет чата — CommandError, без уведомления', False)
except CommandError as e:
    check('schedule: нет чата — CommandError, без уведомления',
          'чат' in str(e).lower() and api.sent == [])

# 23c. schedule reschedule/skip — гейт (п79.3/п80, решение
#      владельца 2026-12-25: подтверждать оба; превью старое →
#      новое; skip once — «пропущено»)
d, api = make_daemon(chat_label={'title': 'Цель'})
d._turn_ctx._harness_is_admin = True
j23 = d._store.scheduler.add('123', 'правка', 'task', name='фикс23', sched=ScheduleOpts(interval_sec=1800))
res, t = run_confirm(d, 'schedule',
                     {'action': 'reschedule', 'id': j23['id'],
                      'every': '2h'})
wait_for(lambda: len(api.sent) == 1)
check('schedule reschedule: уведомление (задание + старое → новое)',
      'Задание: фикс23' in api.sent[0][1]
      and 'Было: ' in api.sent[0][1]
      and 'каждые 30 минут' in api.sent[0][1]
      and 'Стало: ' in api.sent[0][1]
      and 'каждые 2 часа' in api.sent[0][1])
d._confirm_resolve({'text': '/cancel'})
t.join(5)
check('schedule reschedule: отмена — расписание не тронуто',
      res.get('r') == 'Отменено владельцем'
      and d._store.scheduler._jobs[j23['id']]['interval_sec'] == 1800)
res, t = run_confirm(d, 'schedule',
                     {'action': 'reschedule', 'name': 'фикс23',
                      'every': '1h'})
wait_for(lambda: len(api.sent) == 2)
d._confirm_resolve({'text': '/ok'})
t.join(5)
check('schedule reschedule: ок — расписание изменено',
      d._store.scheduler._jobs[j23['id']]['interval_sec'] == 3600)
res, t = run_confirm(d, 'schedule',
                     {'action': 'skip', 'id': j23['id']})
wait_for(lambda: len(api.sent) == 3)
w23_mid = d._store.scheduler._jobs[j23['id']]['when']
check('schedule skip: уведомление (старое/новое when)',
      'Задание: фикс23' in api.sent[2][1]
      and 'Было: ' in api.sent[2][1]
      and 'Стало: ' in api.sent[2][1])
d._confirm_resolve({'text': '/ok'})
t.join(5)
check('schedule skip: ок — when сдвинут на слот',
      d._store.scheduler._jobs[j23['id']]['when'] == w23_mid + 3600)
# skip once — «пропущено (разовое больше не сработает)»
jo23 = d._store.scheduler.add('123', 'разовое', 'task', name='once23', sched=ScheduleOpts(when=time.time() + 3600))
res, t = run_confirm(d, 'schedule',
                     {'action': 'skip', 'name': 'once23'})
wait_for(lambda: len(api.sent) == 4)
check('schedule skip once: уведомление — «пропущено»',
      'пропущено' in api.sent[3][1])
d._confirm_resolve({'text': '/ok'})
t.join(5)
check('schedule skip once: ок — status skipped',
      d._store.scheduler._jobs[jo23['id']]['status'] == 'skipped')
# диспетчер: reschedule/skip идут через гейт (не напрямую, как
# del/list)
d, api = make_daemon(chat_label={'title': 'Цель'})
d._turn_ctx._harness_is_admin = True
jd23 = d._store.scheduler.add('123', 'x', 'task', name='д23', sched=ScheduleOpts(interval_sec=600))
resd = {}


def _run23():
    resd['r'] = d._harness_tool('schedule',
                                {'action': 'skip', 'id': jd23['id']})


th23 = threading.Thread(target=_run23, daemon=True)
th23.start()
check('schedule skip: диспетчер — через гейт (уведомление)',
      wait_for(lambda: len(api.sent) == 1)
      and 'Задание:' in api.sent[0][1])
d._confirm_resolve({'text': '/ok'})
th23.join(5)
check('schedule skip: диспетчер — после ок применено',
      (resd.get('r') or {}).get('ok') is True)
# флаг выкл — напрямую (без уведомления)
d, api = make_daemon(confirm=False)
d._turn_ctx._harness_is_admin = True
jf23 = d._store.scheduler.add('123', 'x', 'task', name='ф23', sched=ScheduleOpts(interval_sec=600))
r23 = d._harness_confirm_dispatch('schedule',
                                  {'action': 'skip', 'id': jf23['id']})
check('schedule skip: флаг выкл — напрямую, без уведомления',
      (r23 or {}).get('ok') is True and api.sent == [])
# не найдено и нет чата — op сам доносит (спрашивать нечего)
d, api = make_daemon()
d._turn_ctx._harness_is_admin = True
try:
    d._harness_confirm_dispatch('schedule',
                                {'action': 'skip', 'id': 'zzz23'})
    check('schedule skip: не найдено — CommandError, без уведомления',
          False)
except CommandError as e:
    check('schedule skip: не найдено — CommandError, без уведомления',
          'не найдено' in str(e) and api.sent == [])

print(f'всего проверок: {TOTAL}')
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

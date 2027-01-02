# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 5 харнеса: маршрутизация в agentd.

Матрица: админ (с админской ролью) / не-админ из белого списка (роль
пользователя) / незнакомец (отброс ДО LLM, запоминается) / бан (молча,
до LLM не доходит) / харнес выключен (поведение как раньше). Плюс:
порядок обработки последовательный, ошибка модели — честный ответ в
чат и worker жив, медиа без текста — пропуск, «печатает…» поднимается,
inbox-аудит продолжается при включённом харнесе.

Запуск: python test_harness_routing.py (cwd не важен).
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
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.config import Config
from tg_cli.harness import SYSTEM_PROMPT_ADMIN, SYSTEM_PROMPT_USER
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_route_unit'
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
ALLOW_ID = '888'
STRANGER_ID = '999'
CHAT = '100'   # в очереди демона chat_id — строка (cid_s)


def make_daemon(harness_on=True):
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID}
    if harness_on:
        # merge_window 0: склейка п64 выключена — тесты проверяют
        # маршрутизацию и порядок по отдельным сообщениям (склейка —
        # test_harness_merge.py). Доставка — п84 структурна: фейковая
        # модель send не зовёт → страховка доставляет финал (секции
        # 2/3/6); канал п69 и страховка — секция 9; user — 9c
        cfg_data['harness'] = {'enabled': True, 'api_key': 'k',
                               'model': 'm', 'merge_window': 0}
    p = TMP / f'cfg_{harness_on}.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    api = FakeAPI()
    ctx = SimpleNamespace(config=cfg, api=api)
    d = agentd.AgentDaemon(ctx, {ALLOW_ID}, 'allow')
    return d, api


class FakeAPI:
    def __init__(self):
        self.sent = []       # (chat, text)
        self.actions = []    # куда поднимали «печатает…»

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        self.actions.append(chat)
        return True


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({'messages': [dict(m) for m in messages],
                           'tools': tools})
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def upd(uid, author_id, text=None, chat_id=CHAT, name='Юзер'):
    m = {'message_id': uid, 'date': 1700000000 + uid,
         'chat': {'id': chat_id, 'type': 'private', 'first_name': name},
         'from': {'id': author_id, 'first_name': name}}
    if text is not None:
        m['text'] = text
    else:
        # Медиа без текста: видео — не картинка, пропускается (секция
        # 8); стикер после решения владельца 2026-12-23 — картинка и
        # в эту секцию не годится
        m['video'] = {'file_id': 'v1', 'duration': 5}
    return {'update_id': uid, 'message': m}


def text_resp(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def tool_resp(calls):
    return {'text': None, 'tool_calls': calls,
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def start_worker(d):
    threading.Thread(target=d._harness_loop, daemon=True).start()


# 1. Харнес выключен: поведение как раньше (inbox растёт, LLM нет)
d, api = make_daemon(harness_on=False)
check('выключен: harness None', d._core.harness is None)
d._process_updates([upd(1, ADMIN_ID, 'привет')])
check('выключен: inbox-запись есть', len(d._inbox.inbox) == 1)
check('выключен: ничего не отправлено', api.sent == [])

# 2. Админ: ответ в чат, админская роль, inbox-аудит продолжается
d, api = make_daemon()
llm = FakeLLM([text_resp('ответ админу')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(1, ADMIN_ID, 'привет')])
check('админ: ответ дошёл', wait_for(lambda: api.sent) and
      api.sent == [(CHAT, 'ответ админу')])
check('админ: inbox-аудит продолжается', len(d._inbox.inbox) == 1)
# доставка — п84: фейковая модель send не зовёт → страховка
# доставляет финальный текст демоном
# п68: к промпту добавляется блок текущего чата — проверка startswith
check('админ: системный промпт админской версии',
      llm.calls[0]['messages'][0]['content']
      .startswith(SYSTEM_PROMPT_ADMIN))
check('админ: «печатает…» поднималось', CHAT in api.actions)

# 3. Не-админ из белого списка: роль пользователя
d, api = make_daemon()
llm = FakeLLM([text_resp('и тебе привет')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(2, ALLOW_ID, 'здравствуй')])
check('не-админ: ответ дошёл', wait_for(lambda: api.sent) and
      api.sent == [(CHAT, 'и тебе привет')])
check('не-админ: системный промпт пользовательской версии',
      llm.calls[0]['messages'][0]['content'] == SYSTEM_PROMPT_USER)

# 4. Незнакомец: отброс ДО LLM, автор запомнен, inbox пуст
d, api = make_daemon()
llm = FakeLLM([text_resp('никогда не отправлю')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(3, STRANGER_ID, 'привет как тут')])
time.sleep(0.3)
check('незнакомец: LLM не дёргался', llm.calls == [])
check('незнакомец: ничего не отправлено', api.sent == [])
check('незнакомец: inbox не растёт', len(d._inbox.inbox) == 0)
check('незнакомец: автор запомнен в список', STRANGER_ID in d._guards.strangers)

# 5. Бан: отброс молча, до LLM не доходит
d, api = make_daemon()
llm = FakeLLM([text_resp('тишина')])
d._core.harness._llm.client = llm
start_worker(d)
d._guards.banned.add(ALLOW_ID)
d._process_updates([upd(4, ALLOW_ID, 'все еще тут')])
time.sleep(0.3)
check('бан: LLM не дёргался', llm.calls == [])
check('бан: inbox не растёт', len(d._inbox.inbox) == 0)
check('бан: ничего не отправлено', api.sent == [])

# 6. Порядок: два сообщения обрабатываются последовательно.
# Сообщения подаём ПО ОДНОМУ с ожиданием ответа первого: одновременная
# подача пачкой — гонка с воркером (под нагрузкой воркер успевает
# начать первый ход до постановки второго в очередь — тогда второй
# уходит в steering и сливается с первым ходом, HARNESS.md
# «Steering»; порядок ходов при этом не проверяется)
d, api = make_daemon()
llm = FakeLLM([text_resp('первый'), text_resp('второй')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(5, ADMIN_ID, 'раз')])
check('порядок: первый ответ дошёл',
      wait_for(lambda: len(api.sent) == 1))
d._process_updates([upd(6, ADMIN_ID, 'два')])
check('порядок: оба ответа дошли',
      wait_for(lambda: len(api.sent) == 2))
check('порядок: очередь не перепутана',
      [t for _, t in api.sent] == ['первый', 'второй'])
check('порядок: второй вызов видит первый диалог',
      'первый' in str(llm.calls[1]['messages']))

# 7. Ошибка модели: честный ответ в чат, worker жив — подача по
# одному (та же гонка пачки, что и в секции 6)
d, api = make_daemon()
from tg_cli.harness import LLMError  # noqa: E402
llm = FakeLLM([LLMError('провайдер лёг'), text_resp('ожил')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(7, ADMIN_ID, 'тест1')])
check('ошибка: честный ответ в чат',
      wait_for(lambda: len(api.sent) == 1))
d._process_updates([upd(8, ADMIN_ID, 'тест2')])
check('ошибка: worker жив, второй обработан',
      wait_for(lambda: len(api.sent) == 2) and api.sent[1][1] == 'ожил')
check('ошибка: первый — текст недоступности',
      api.sent[0][1] == agentd.HARNESS_ERROR_TEXT)

# 8. Медиа без текста: LLM не дёргается, inbox-запись есть
d, api = make_daemon()
llm = FakeLLM([text_resp('лишнее')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(9, ADMIN_ID)])
time.sleep(0.3)
check('медиа: LLM не дёргался', llm.calls == [])
check('медиа: inbox-запись есть', len(d._inbox.inbox) == 1)
check('медиа: ничего не отправлено', api.sent == [])

# 9. п84: страховка — если модель забыла send, демон доставляет финал
# (инцидент 2026-12-21, чат 473734258: модель сгенерировала финальный
# текст, но send не позвала — ответ потерялся). п85: доставка без
# send — обычный путь админ-хода (промпт: финал — просто текст).
# Канал п69 сохраняется: успешный доставочный вызов в последнем
# тул-раунде — финальный текст внутренний (без дублей).
d, api = make_daemon()
llm = FakeLLM([text_resp('итог')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(10, ADMIN_ID, 'вопрос')])
check('п84 страховка: ход случился',
      wait_for(lambda: len(llm.calls) == 1))
check('п84 страховка: финал доставлен демоном (не потерялся)',
      wait_for(lambda: api.sent == [(CHAT, 'итог')]))
check('п85: промпт — обычный финал текст, демон доставит сам',
      'delivered to the chat automatically'
      in llm.calls[0]['messages'][0]['content'])
# канал п69: модель позвала send в последнем тул-раунде — финальный
# текст (саммарь) внутренний, дубля нет
d, api = make_daemon()
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'send',
                           'arguments': {'text': 'итог'}}]),
               text_resp('саммарь')])
d._core.harness._llm.client = llm
d._core.harness._tools.executor = lambda n, a: {'chat_id': CHAT, 'message_id': 1,
                                   'text': (a or {}).get('text')}
start_worker(d)
d._process_updates([upd(11, ADMIN_ID, 'вопрос')])
check('п69 канал: ход случился (раунд send + финальный текст)',
      wait_for(lambda: len(llm.calls) == 2))
time.sleep(0.3)
check('п69 канал: send в последнем раунде — финал не задублирован',
      api.sent == [])
# упавший send — доставкой не считается: страховка доставит финал
d, api = make_daemon()
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'send',
                           'arguments': {'text': 'итог'}}]),
               text_resp('саммарь')])
d._core.harness._llm.client = llm
d._core.harness._tools.executor = lambda n, a: 'Ошибка инструмента: сеть упала'
start_worker(d)
d._process_updates([upd(12, ADMIN_ID, 'вопрос')])
check('п84: упавший send — страховка доставила финал',
      wait_for(lambda: api.sent == [(CHAT, 'саммарь')]))
# ошибка модели доставляется всегда — системное уведомление
d, api = make_daemon()
llm = FakeLLM([LLMError('провайдер лёг')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(13, ADMIN_ID, 'вопрос')])
check('п84: ошибка модели доставлена (системная)',
      wait_for(lambda: len(api.sent) == 1)
      and api.sent[0][1] == agentd.HARNESS_ERROR_TEXT)

# 9c. п84 user: роль без инструментов — send не вызывается →
# страховка доставляет финал всегда (п69-инцидент 2026-12-19, чат
# 716828753: ответ терялся; теперь структурно)
d, api = make_daemon()
llm = FakeLLM([text_resp('ответ пользователю')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(14, ALLOW_ID, 'вопрос')])
check('п84 user: ход случился, роль без инструментов',
      wait_for(lambda: len(llm.calls) == 1)
      and llm.calls[0]['tools'] is None)
check('п84 user: финал доставлен страховкой (не потерялся)',
      wait_for(lambda: api.sent == [(CHAT, 'ответ пользователю')]))

# 10. п97: проводка источника пересылки в _process_updates (запрос
#     владельца 2026-12-22; фикс v1.48.180): личный чат — локальное
#     зеркало (Bot API и user-сессия нумеруют личный чат по-разному —
#     поиск по id бесполезен; ноль API); канал — источник из Bot API
#     сразу; нет зеркала — честная пометка

class _FakeUserApi10:
    def __init__(self):
        self.calls = []

    def resolve_forward(self, chat_id, message_id):
        self.calls.append((chat_id, message_id))
        return {'chat_id': '777000', 'message_id': 42}


class _FakeHistory10:
    def __init__(self, rows):
        self.rows = rows

    def record(self, d):
        pass          # пайплайн пишет записи — для проверки не нужно

    def search(self, filt, extra=None, limit=50):
        return self.rows

    def has(self, chat_id, message_id):
        return False  # п214-дедуп: апдейт — новый, не повторная доставка


d10, api10 = make_daemon(harness_on=False)
api10u = _FakeUserApi10()
d10._user.user_api = api10u
# личный чат: поиск в зеркале (текст + дата в окне forward_date);
# user-сессия не вызывается; автор — из зеркала (перезапись
# недостоверного Bot API forward_author)
d10._store._chathistory = _FakeHistory10([
    (1700000000, '200', 42, 'Юзер2', None,
     json.dumps({'account': 'user', 'text': 'пересланный текст'},
                ensure_ascii=False), 1)])
upd10 = upd(20, ADMIN_ID, 'пересланный текст')
upd10['message']['forward_origin'] = {'type': 'user',
                                      'sender_user': {'id': 9}}
upd10['message']['forward_date'] = 1700000000
d10._process_updates([upd10])
rec10 = d10._inbox.inbox[0] if d10._inbox.inbox else {}
check('п97: личный чат — источник из зеркала в записи',
      rec10.get('forwarded') is True
      and rec10.get('forward_chat') == '200'
      and rec10.get('forward_mid') == 42
      and rec10.get('forward_author') == 'Юзер2'
      and 'forward_source' not in rec10)
check('п97: личный чат — user-сессия не вызывается',
      api10u.calls == [])
calls10 = []


class _CountingUserApi10:
    def resolve_forward(self, chat_id, message_id):
        calls10.append((chat_id, message_id))
        return {'chat_id': 'x', 'message_id': 1}


d10b, api10b = make_daemon(harness_on=False)
d10b._user.user_api = _CountingUserApi10()
upd10b = upd(21, ADMIN_ID, 'из канала')
upd10b['message']['forward_origin'] = {
    'type': 'channel', 'chat': {'id': -100, 'title': 'Канал'},
    'message_id': 55, 'date': 1}
upd10b['message']['forward_date'] = 1700000000
d10b._process_updates([upd10b])
rec10b = d10b._inbox.inbox[0] if d10b._inbox.inbox else {}
check('п97: канал — источник из Bot API, резолв не вызван',
      rec10b.get('forward_chat') == '-100'
      and rec10b.get('forward_mid') == 55 and calls10 == [])
# нет зеркала (харнес выключен) — личный чат: честная пометка,
# user-сессия не нужна
d10c, api10c = make_daemon(harness_on=False)
d10c._user.user_api = None
upd10c = upd(22, ADMIN_ID, 'ф')
upd10c['message']['forward_origin'] = {'type': 'user',
                                       'sender_user': {'id': 9}}
upd10c['message']['forward_date'] = 1700000000
d10c._process_updates([upd10c])
rec10c = d10c._inbox.inbox[0] if d10c._inbox.inbox else {}
check('п97: личный чат без зеркала — «не определён»',
      rec10c.get('forward_source') == 'не определён'
      and 'forward_chat' not in rec10c)
# чужой личный чат — тот же путь зеркала: в зеркале владельца
# совпадений нет — честная пометка, без запросов
d10d, api10d = make_daemon(harness_on=False)
api10u2 = _FakeUserApi10()
d10d._user.user_api = api10u2
d10d._store._chathistory = _FakeHistory10([])
upd10d = upd(23, ADMIN_ID, 'ф')
upd10d['message']['forward_origin'] = {'type': 'user',
                                       'sender_user': {'id': 9}}
upd10d['message']['forward_date'] = 1700000000
d10d._process_updates([upd10d])
rec10d = d10d._inbox.inbox[0] if d10d._inbox.inbox else {}
check('п97: чужой личный чат — в зеркале совпадений нет, пометка',
      rec10d.get('forward_source') == 'не определён'
      and api10u2.calls == [])

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

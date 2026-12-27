# -*- coding: utf-8 -*-
"""Юнит-тесты объединения сообщений (п64): окно merge_window.

Воркер харнеса, взяв сообщение, ждёт тихий период (harness.merge_window,
дефолт 1.5 с) и сливает в один ход сообщения того же чата/автора,
пришедшие за это время (инцидент 2026-12-19: «Сохрани этот файл» +
png-документ в одну секунду — два раздельных хода, модель ответила не
на тот файл). Чужие чаты/авторы не ждут — записи возвращаются в
очередь. Индикатор «печатает…» в фазе ожидания НЕ поднимается
(решение владельца 2026-12-19): _harness_typing стартует в
_harness_answer — когда ход реально начался.

Запуск: python test_harness_merge.py (cwd не важен).
"""
import json
import queue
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
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_merge_unit'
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


PNG = b'\x89PNG\r\n\x1a\n' + bytes(range(64))
ADMIN_ID = '777'
CHAT = '100'


def text_resp(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


class FakeLLM:
    """Сценарные ответы: по одному на вызов; последний переиспользуется."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({'messages': [dict(m) for m in messages],
                           'tools': tools})
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return item


class FakeAPI:
    def __init__(self):
        self.sent = []
        self.actions = []
        self.fetches = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        self.actions.append(chat)
        return True

    def fetch_file(self, file_id):
        self.fetches.append(file_id)
        return PNG


_cfg_n = 0


def make_daemon(api, merge_window=None):
    global _cfg_n
    _cfg_n += 1
    harness = {'enabled': True, 'api_key': 'k', 'model': 'm'}
    # доставка — п84: фейковая модель send не зовёт → страховка
    # доставляет финал в e2e
    if merge_window is not None:
        harness['merge_window'] = merge_window
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID, 'harness': harness}
    run_dir = TMP / f'run_{_cfg_n}'
    run_dir.mkdir(parents=True, exist_ok=True)
    p = run_dir / 'cfg.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    ctx = SimpleNamespace(config=cfg, api=api)
    return agentd.AgentDaemon(ctx, {ADMIN_ID}, 'allow')


def upd(uid, text=None, chat=CHAT, author_id=ADMIN_ID, extra=None):
    m = {'message_id': uid, 'date': 1700000000 + uid,
         'chat': {'id': chat, 'type': 'private', 'first_name': 'Артем'},
         'from': {'id': author_id, 'first_name': 'Артем'}}
    if text is not None:
        m['caption'] = text
    if extra:
        m.update(extra)
    return {'update_id': uid, 'message': m}


def upd_doc(uid, file_name, text=None, chat=CHAT, author_id=ADMIN_ID,
            file_id='doc1'):
    return upd(uid, text=text, chat=chat, author_id=author_id,
               extra={'document': {'file_id': file_id,
                                   'file_name': file_name}})


def start_worker(d):
    threading.Thread(target=d._harness_loop, daemon=True).start()


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def bare_daemon(window):
    """Голый демон для юнита _merge_burst (очередь + окно + лог)."""
    import logging
    d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
    agentd._init_state(d)
    d._turn._harness_q = queue.Queue()
    d._ui._merge_window = window
    d.stop_event = threading.Event()
    d.log = logging.getLogger('test_merge')
    return d


# 1. Конфиг harness.merge_window: дефолт, мусор, отрицательное, 0, явное
p1 = TMP / 'cfg1.json'
p1.write_text(json.dumps({'harness': {'enabled': True, 'model': 'm'}}),
              encoding='utf-8')
check('конфиг: дефолт 1.5', Config(p1).harness_merge_window == 1.5)
p1.write_text(json.dumps(
    {'harness': {'enabled': True, 'model': 'm', 'merge_window': 'abc'}}),
    encoding='utf-8')
check('конфиг: мусор — дефолт', Config(p1).harness_merge_window == 1.5)
p1.write_text(json.dumps(
    {'harness': {'enabled': True, 'model': 'm', 'merge_window': -1}}),
    encoding='utf-8')
check('конфиг: отрицательное — дефолт',
      Config(p1).harness_merge_window == 1.5)
p1.write_text(json.dumps(
    {'harness': {'enabled': True, 'model': 'm', 'merge_window': 0}}),
    encoding='utf-8')
check('конфиг: 0 — выключено', Config(p1).harness_merge_window == 0.0)
p1.write_text(json.dumps(
    {'harness': {'enabled': True, 'model': 'm', 'merge_window': 2.5}}),
    encoding='utf-8')
check('конфиг: явное 2.5', Config(p1).harness_merge_window == 2.5)

# 2. _merge_burst: окно выключено — сообщение как есть, очередь не трогаем
d2 = bare_daemon(0)
m1 = {'text': 'первое', 'author_id': ADMIN_ID}
d2._turn._harness_q.put((CHAT, {'text': 'второе', 'author_id': ADMIN_ID}))
check('окно 0: сообщение как есть', d2._merge_burst(CHAT, m1) is m1)
check('окно 0: очередь не тронута', d2._turn._harness_q.qsize() == 1)

# 3. _merge_burst: тот же чат/автор в окне — склейка
d3 = bare_daemon(0.4)
a = {'text': 'Сохрани этот файл', 'author_id': ADMIN_ID, 'message_id': 681}
b = {'author_id': ADMIN_ID, 'message_id': 682,
     'media': 'document', 'file_name': 'pic.png'}
d3._turn._harness_q.put((CHAT, b))
t0 = time.time()
merged = d3._merge_burst(CHAT, a)
srcs = merged.get('sources') or []
check('склейка: два источника', len(srcs) == 2)
check('склейка: осевой — последнее',
      merged.get('message_id') == 682 and merged.get('media') == 'document')
check('склейка: окна дождались', 0.3 < time.time() - t0 < 1.5)

# 4. _merge_burst: другой автор / другой чат — не склеиваем, возвращаем
d4 = bare_daemon(0.3)
d4._turn._harness_q.put((CHAT, {'text': 'чужой автор', 'author_id': '555'}))
r4 = d4._merge_burst(CHAT, {'text': 'моё', 'author_id': ADMIN_ID})
check('другой автор: без склейки', r4.get('sources') is None)
check('другой автор: запись возвращена в очередь',
      d4._turn._harness_q.qsize() == 1)
d4._turn._harness_q.put(('200', {'text': 'чужой чат', 'author_id': ADMIN_ID}))
r4b = d4._merge_burst(CHAT, {'text': 'моё', 'author_id': ADMIN_ID})
check('другой чат: без склейки', r4b.get('sources') is None)
check('другой чат: обе записи возвращены в очередь',
      d4._turn._harness_q.qsize() == 2)

# 5. _merge_burst: потолок HARNESS_MERGE_MAX — остаток в очереди
import logging
d5 = bare_daemon(0.3)
d5.log = logging.getLogger('test_merge5')
items5 = [{'text': f'м#{i}', 'author_id': ADMIN_ID} for i in range(15)]
for it in items5[1:]:
    d5._turn._harness_q.put((CHAT, it))
r5 = d5._merge_burst(CHAT, items5[0])
check('потолок: 10 источников',
      len(r5.get('sources') or []) == agentd.HARNESS_MERGE_MAX)
check('потолок: остаток в очереди',
      d5._turn._harness_q.qsize() == 15 - agentd.HARNESS_MERGE_MAX)

# 6. _merge_burst: сигнал остановки (None) не теряем
d6 = bare_daemon(0.3)
d6._turn._harness_q.put(None)
r6 = d6._merge_burst(CHAT, {'text': 'моё', 'author_id': ADMIN_ID})
check('None: сообщение обработано', r6.get('sources') is None)
check('None: сигнал возвращён в очередь', d6._turn._harness_q.qsize() == 1)

# 7. _harness_input_text: sources — строки в порядке прихода,
# маркеры/расшифровки как у одиночного, медиа без текста пропускается;
# пачка > 1 — заголовок «[пачка: ...]» (решение владельца 2026-12-22:
# демон сам связывает склеенные сообщения; формат — выбор модели через
# agent ask: строки чистые, порядок и количество — в заголовке)
import logging
d7 = bare_daemon(0)
d7.log = logging.getLogger('test_merge7')
rec = {'sources': [
    {'text': 'Сохрани этот файл', 'author_id': ADMIN_ID,
     'message_id': 101},
    {'media': 'document', 'file_name': 'pic.png', 'author_id': ADMIN_ID,
     'message_id': 102},
    {'text': 'вопрос', 'reply_to': 5, 'reply_text': 'цитата',
     'message_id': 103},
    {'text': 'сырой', 'transcript': 'расшифровка', 'message_id': 104},
]}
check('sources: пачка — заголовок + склейка строк',
      d7._harness_input_text(rec) ==
      '[пачка: 4 сообщения пришли слитно, порядок: #101, #102, #103, '
      '#104 — воспринимай как одно непрерывное сообщение]\n'
      '[сообщение #101] Сохрани этот файл\n'
      '[сообщение #103] [ответ на #5: «цитата»] вопрос\n'
      '[сообщение #104] расшифровка')
check('sources: один source — без заголовка',
      d7._harness_input_text({'sources': [
          {'text': 'а', 'message_id': 1}]}) == '[сообщение #1] а')
check('sources: пачка без message_id — заголовок без порядка',
      d7._harness_input_text({'sources': [
          {'text': 'а'}, {'text': 'б'}]}) ==
      '[пачка: 2 сообщения пришли слитно — воспринимай как одно '
      'непрерывное сообщение]\nа\nб')

# 8. _merge_records: ask_slot у каждого свой — ask_slots собран
slot1 = {'done': threading.Event()}
slot2 = {'done': threading.Event()}
rec8 = agentd.AgentDaemon._merge_records([
    {'text': 'а', 'ask_slot': slot1},
    {'text': 'б', 'ask_slot': slot2, 'message_id': 2}])
check('merge_records: ask_slots собран',
      rec8.get('ask_slots') == [slot1, slot2] and 'ask_slot' not in rec8)
check('merge_records: sources — все', len(rec8['sources']) == 2)

# 9. e2e: инцидент-реплей — «Сохрани этот файл» + png документ в один
# момент → ОДИН ход: текст + картинка частями запроса
api9 = FakeAPI()
d9 = make_daemon(api9, merge_window=0.5)
llm9 = FakeLLM([text_resp('сохранил файл')])
d9._core.harness._llm.client = llm9
start_worker(d9)
d9._process_updates([upd(681, text='Сохрани этот файл'),
                     upd_doc(682, 'pic.png')])
check('e2e склейка: один вызов модели',
      wait_for(lambda: len(api9.sent) == 1) and len(llm9.calls) == 1)
c9 = llm9.calls[0]['messages']
user9 = [m for m in c9 if m.get('role') == 'user'][0]
# пачка из двух сообщений (#681 текст + #682 документ) — заголовок
pack9 = ('[пачка: 2 сообщения пришли слитно, порядок: #681, #682 — '
         'воспринимай как одно непрерывное сообщение]\n'
         '[сообщение #681] Сохрани этот файл')
check('e2e склейка: текст + картинка частями',
      isinstance(user9.get('content'), list)
      and user9['content'][0] == {'type': 'text', 'text': pack9}
      and any(p.get('type') == 'image_url'
              for p in user9['content']))
hist9 = d9._core.harness.sessions.get(CHAT).history
check('e2e склейка: история — один user-message (текст)',
      sum(1 for m in hist9 if m['role'] == 'user') == 1
      and hist9[0]['content'] == pack9)
check('e2e склейка: картинка скачана по file_id',
      api9.fetches == ['doc1'])

# 10. e2e: сообщения с разрывом > окна — РАЗНЫЕ ходы
api10 = FakeAPI()
d10 = make_daemon(api10, merge_window=0.15)
llm10 = FakeLLM([text_resp('первый'), text_resp('второй')])
d10._core.harness._llm.client = llm10
start_worker(d10)
d10._process_updates([upd(1, text='вопрос один')])
time.sleep(0.4)
d10._process_updates([upd(2, text='вопрос два')])
check('разрыв > окна: два вызова модели',
      wait_for(lambda: len(llm10.calls) == 2 and len(api10.sent) == 2))
check('разрыв > окна: тексты раздельные',
      llm10.calls[0]['messages'][1]['content'] == '[сообщение #1] '
                                                  'вопрос один'
      and llm10.calls[1]['messages'][-1]['content'] == '[сообщение #2] '
                                                        'вопрос два')

# 11. Индикатор «печатает…»: в фазе ожидания окна НЕ поднят (решение
# владельца 2026-12-19); после старта хода — поднят
api11 = FakeAPI()
d11 = make_daemon(api11, merge_window=0.5)
llm11 = FakeLLM([text_resp('ок')])
d11._core.harness._llm.client = llm11
start_worker(d11)
d11._process_updates([upd(1, text='а')])
time.sleep(0.25)   # внутри окна ожидания
check('индикатор: в фазе ожидания молчит', api11.actions == [])
d11._process_updates([upd(2, text='б')])
check('индикатор: ход дошёл', wait_for(lambda: len(api11.sent) == 1))
check('индикатор: после старта хода поднят', len(api11.actions) >= 1)
check('индикатор: склейка случилась', len(llm11.calls) == 1)

# 12. e2e: два чата — не блокируют друг друга (каждый в свой ход)
api12 = FakeAPI()
d12 = make_daemon(api12, merge_window=0.3)
llm12 = FakeLLM([text_resp('ответ')])
d12._core.harness._llm.client = llm12
start_worker(d12)
d12._process_updates([upd(1, text='чат сто', chat=CHAT),
                      upd(2, text='чат двести', chat='200')])
check('два чата: оба хода дошли',
      wait_for(lambda: len(api12.sent) == 2 and len(llm12.calls) == 2))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ ({TOTAL})')

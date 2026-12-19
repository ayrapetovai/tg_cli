# -*- coding: utf-8 -*-
"""Юнит-тесты vision харнеса (п58): картинка сообщения → модели.

Уровень ядра (FakeLLM): картинки подставляются частями запроса
(текст + image_url), история остаётся текстом (base64 не попадает
ни в историю, ни в персистентность), повторный раунд инструментов
видит картинку снова, без картинок поведение прежнее.

Уровень демона (маршрутизация): документ-картинка и photo скачиваются
ТОЛЬКО В ПАМЯТЬ (п58.1: bot — fetch_file по file_id, user-режим —
fetch_message; дисковые download_file/download_message не вызываются
— sentinel-проверка), data-URL строится с mime по расширению записи;
потолок размера и сбой скачивания — честная пометка в тексте модели,
а не молчание; картинка без текста — метка вложения; не-картинки
(документ .txt, стикер) — как раньше (пропуск/без скачивания).
Юнит fetch_file: успех/HTTP-ошибка/сеть стабом urlopen (паттерн
test_harness_web), демо-моки без сети и диска.

save_media (п58.2): картинка хода → файл на диске — относительный
путь от workdir и абсолютный, выбор по name (несколько картинок),
перезапись со снимком, не-админ — отказ, нет медиа — ошибка,
e2e через тул-цикл (модель вызывает save_media в ходу).

save_media через ходы (п58.3): ответ на картинку (#636 → «сохрани
на диск» отдельным сообщением — докачка по file_id) и явный
message_id (photo/ошибки: не найдено/не картинка/потолок/user-режим
через fetch_message).

Запуск: python test_harness_vision.py (cwd не важен).
"""
import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest.mock
import urllib.error
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd
from tg_cli.api import API_BASE, MockApi, TelegramApi, TelegramError
from tg_cli.config import Config
from tg_cli.harness import Harness, SessionStore
from tg_cli.user_api import MockUserApi

TMP = Path(tempfile.gettempdir()) / 'tgcli_vision_unit'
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


# «Картинка» для тестов (магии байт код не смотрит — важно только
# что файл есть, читается и base64 из него строится)
PNG = b'\x89PNG\r\n\x1a\n' + bytes(range(64))

ADMIN_ID = '777'
CHAT = '100'   # в очереди демона chat_id — строка (cid_s)


def text_resp(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def tool_resp(calls):
    return {'text': None, 'tool_calls': calls,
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
        if isinstance(item, Exception):
            raise item
        return item


IMG = {'name': 'pic.png', 'mime': 'image/png',
       'url': 'data:image/png;base64,' + base64.b64encode(PNG).decode('ascii')}


# ---- уровень ядра (FakeLLM) -------------------------------------------------

# 1. Картинки подставляются частями запроса: текст + image_url
llm = FakeLLM([text_resp('синий')])
h = Harness(llm)
r = h.handle(1, 'какого цвета?', images=[IMG])
content = llm.calls[0]['messages'][1]['content']
check('ядро: контент пользователя — список частей',
      isinstance(content, list) and len(content) == 2)
check('ядро: первая часть — текст сообщения',
      content[0] == {'type': 'text', 'text': 'какого цвета?'})
check('ядро: вторая часть — image_url с data-URL',
      content[1] == {'type': 'image_url', 'image_url': {'url': IMG['url']}})
check('ядро: ответ дошёл', r['text'] == 'синий')

# 2. История остаётся текстом: base64 в сессию не попал
hist = h.sessions.get(1).history
check('ядро: история — текст (без base64)',
      hist[0] == {'role': 'user', 'content': 'какого цвета?'}
      and 'base64' not in json.dumps(hist, ensure_ascii=False))

# 3. Раунд инструментов: картинка видна снова (API stateless)
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'look', 'arguments': {}}]),
               text_resp('да, синий')])
h = Harness(llm, executor=lambda n, a: 'ок', max_iters=5)
h.handle(2, 'посмотри', images=[IMG])
c2 = llm.calls[1]['messages'][1]['content']
check('ядро: второй вызов снова видит картинку',
      isinstance(c2, list) and any(
          p.get('type') == 'image_url' for p in c2))

# 4. Без картинок — как раньше: content остаётся строкой
llm = FakeLLM([text_resp('привет')])
h = Harness(llm)
h.handle(3, 'привет')
check('ядро: без картинок content — строка',
      llm.calls[0]['messages'][1]['content'] == 'привет')

# 5. Персистентность: base64 не попал в файл сессий
db = TMP / 'vision.session'
store = SessionStore(path=str(db))
llm = FakeLLM([text_resp('ок')])
h = Harness(llm, sessions=store)
h.handle(4, 'смотри', images=[IMG])
conn = sqlite3.connect(str(db))
raw = conn.execute('SELECT history FROM sessions').fetchone()[0]
conn.close()
check('персистентность: в файл сессий base64 не попал',
      'base64' not in raw and 'data:image' not in raw)

# 6. _agent_image_info: что считается картинкой
check('инфо: photo → условное имя и .jpg',
      agentd._agent_image_info({'media': 'photo'}) == ('photo.jpg', '.jpg'))
check('инфо: документ .png → имя и расширение',
      agentd._agent_image_info({'media': 'document',
                                'file_name': 'Картинка.PNG'})
      == ('Картинка.PNG', '.png'))
check('инфо: документ .txt — не картинка',
      agentd._agent_image_info({'media': 'document',
                                'file_name': 'notes.txt'}) is None)
check('инфо: video — не картинка',
      agentd._agent_image_info({'media': 'video',
                                'file_name': 'clip.mp4'}) is None)

# ---- уровень демона (маршрутизация) -----------------------------------------


def make_daemon(api):
    global _cfg_n
    _cfg_n += 1
    cfg_data = {'token': 'x', 'admins': [ADMIN_ID],
                'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}}
    # отдельный каталог на демон: файл сессий harness.session лежит
    # рядом с конфигом (в каталоге-родителе) — общий файл между
    # демонами тащил бы историю прошлых проверок в контекст
    run_dir = TMP / f'run_{_cfg_n}'
    run_dir.mkdir(parents=True, exist_ok=True)
    p = run_dir / 'cfg.json'
    p.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    ctx = SimpleNamespace(config=cfg, api=api)
    return agentd.AgentDaemon(ctx, {ADMIN_ID}, 'allow')


_cfg_n = 0


class FakeAPI:
    """Бот-режим: fetch_file (в память, п58.1). download_file —
    sentinel: вызов означал бы запись на диск (проверка «ничего на
    диск» в демо-секции)."""

    def __init__(self, fail_fetch=False, fetch_data=None):
        self.sent = []
        self.actions = []
        self.fetches = []         # file_id
        self.disk_calls = []      # sentinel: должно остаться пустым
        self.fail_fetch = fail_fetch
        self.fetch_data = fetch_data if fetch_data is not None else PNG

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': len(self.sent), 'text': text}

    def send_chat_action(self, chat):
        self.actions.append(chat)
        return True

    def fetch_file(self, file_id):
        if self.fail_fetch:
            raise RuntimeError('сеть упала')
        self.fetches.append(file_id)
        return self.fetch_data

    def download_file(self, file_id, dest_dir='.'):
        self.disk_calls.append(('download_file', file_id))
        raise AssertionError('дисковое скачивание не должно вызываться')


def upd(uid, extra, text=None, author_id=ADMIN_ID):
    m = {'message_id': uid, 'date': 1700000000 + uid,
         'chat': {'id': CHAT, 'type': 'private', 'first_name': 'Артем'},
         'from': {'id': author_id, 'first_name': 'Артем'}}
    m.update(extra)
    if text is not None:
        m['caption'] = text
    return {'update_id': uid, 'message': m}


def upd_doc(uid, file_name, text=None, file_id='doc1', author_id=ADMIN_ID):
    return upd(uid, {'document': {'file_id': file_id,
                                  'file_name': file_name}}, text,
               author_id=author_id)


def upd_photo(uid, text=None):
    return upd(uid, {'photo': [{'file_id': 'p_small', 'width': 90,
                                'height': 90},
                               {'file_id': 'p_big', 'width': 800,
                                'height': 600}]}, text)


def upd_sticker(uid):
    return upd(uid, {'sticker': {'file_id': 'st1', 'emoji': 'laugh'}})


def start_worker(d):
    threading.Thread(target=d._harness_loop, daemon=True).start()


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


# 7. Документ-картинка с текстом: скачивание по file_id (только в
# память, п58.1), mime по расширению записи, текст сохранён,
# inbox-аудит лёгкий
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('на картинке синее всё')])
d.harness.client = llm
start_worker(d)
d._process_updates([upd_doc(1, 'pic.png', 'что тут?')])
ok = wait_for(lambda: api.sent)
check('демон: документ-картинка — ответ дошёл', ok)
check('демон: скачивание по file_id (бот)', api.fetches == ['doc1'])
check('память: download_file не вызывался (бот)', api.disk_calls == [])
c = llm.calls[0]['messages'][1]['content']
check('демон: части запроса — текст + картинка',
      isinstance(c, list) and len(c) == 2
      and c[0] == {'type': 'text', 'text': 'что тут?'}
      and c[1]['image_url']['url'].startswith('data:image/png;base64,'))
check('демон: inbox-запись без base64 (аудит лёгкий)',
      len(d.inbox) == 1 and 'base64' not in json.dumps(d.inbox[0]))

# 8. Photo без текста: метка вложения + картинка частями запроса
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('фото принято')])
d.harness.client = llm
start_worker(d)
d._process_updates([upd_photo(2)])
ok = wait_for(lambda: api.sent)
check('демон: photo без текста — ответ дошёл (не пропуск)', ok)
check('демон: photo — file_id самого большого размера',
      api.fetches == ['p_big'])
c = llm.calls[0]['messages'][1]['content']
check('демон: метка вложения в тексте истории',
      isinstance(c, list) and c[0] == {'type': 'text',
                                       'text': '[приложено изображение: '
                                               'photo.jpg]'}
      and c[1]['image_url']['url'].startswith('data:image/jpeg;base64,'))

# 9. Потолок размера: честная пометка, картинки в запросе нет
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('понял, файл велик')])
d.harness.client = llm
start_worker(d)
old = agentd.HARNESS_VISION_MAX_BYTES
agentd.HARNESS_VISION_MAX_BYTES = 10
try:
    d._process_updates([upd_doc(3, 'big.png', 'смотри файл')])
    # константу восстанавливаем ПОСЛЕ завершения хода: worker
    # асинхронный — восстановление раньше давало прогон мимо потолка
    ok = wait_for(lambda: api.sent)
    time.sleep(0.1)
finally:
    agentd.HARNESS_VISION_MAX_BYTES = old
c = llm.calls[0]['messages'][1]['content']
check('потолок: ответ дошёл', ok)
check('потолок: пометка о лимите в тексте модели',
      isinstance(c, str) and 'потолок' in c and 'модели не отправлено' in c)

# 10. Сбой скачивания: пометка модели, демон жив
api = FakeAPI(fail_fetch=True)
d = make_daemon(api)
llm = FakeLLM([text_resp('не вижу файл'), text_resp('второе прошло')])
d.harness.client = llm
start_worker(d)
d._process_updates([upd_doc(4, 'pic.png', 'что тут?'),
                    upd_doc(5, 'pic2.png', 'и это?')])
ok = wait_for(lambda: len(api.sent) == 2)
check('сбой: оба ответа дошли (worker жив)', ok)
check('сбой: пометка «не удалось скачать» в тексте модели',
      'не удалось скачать' in str(llm.calls[0]['messages'][1]['content']))

# 11. Не-картинки: как раньше (скачивания нет; стикер без текста — пропуск)
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('текст прочитал')])
d.harness.client = llm
start_worker(d)
d._process_updates([upd_doc(6, 'notes.txt', 'прочитай'), upd_sticker(7)])
ok = wait_for(lambda: api.sent)
time.sleep(0.3)
check('не-картинки: скачиваний не было', api.fetches == [])
check('не-картинки: текст обработан как раньше', ok
      and llm.calls[0]['messages'][1]['content'] == 'прочитай')
check('не-картинки: стикер без текста — по-прежнему пропуск',
      len(api.sent) == 1)

# 12. User-режим (MTProto): fetch_message (чат, message_id), в память
class FakeAPIUser(FakeAPI):
    """User-режим: fetch_message; download_message — sentinel (диск)."""

    def __init__(self):
        super().__init__()
        self.msg_fetches = []

    def fetch_message(self, chat_id, message_id):
        self.msg_fetches.append((chat_id, message_id))
        return self.fetch_data

    def download_message(self, chat_id, message_id, dest_dir='.'):
        self.disk_calls.append(('download_message', chat_id, message_id))
        raise AssertionError('дисковое скачивание не должно вызываться')


api = FakeAPIUser()
d = make_daemon(api)
llm = FakeLLM([text_resp('user-режим ок')])
d.harness.client = llm
start_worker(d)
d._process_updates([upd_doc(8, 'pic.png', 'смотри', author_id=ADMIN_ID)])
ok = wait_for(lambda: api.sent)
check('user-режим: fetch_message вызван (чат, message_id)',
      ok and api.msg_fetches == [(CHAT, 8)])
check('память: download_message не вызывался (user-режим)',
      api.disk_calls == [])

# ---- fetch_file юнит (п58.1): в память, стаб urlopen --------------------------


class FakeResp:
    """Фейковый ответ urlopen: тело как контекст-менеджер."""

    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


api = TelegramApi('TOK', timeout=5.0)
seen = {}


def fake_urlopen(req, timeout=None):
    seen['url'] = req.full_url
    return FakeResp(PNG)


with unittest.mock.patch('urllib.request.urlopen', fake_urlopen), \
        unittest.mock.patch.object(
            api, 'get_file',
            lambda fid: {'file_id': fid, 'file_path': 'photos/file_9.jpg'}):
    data = api.fetch_file('fid9')
check('fetch_file: bytes вернулись (без диска)', data == PNG)
check('fetch_file: URL = API_BASE/file/bot<токен>/file_path',
      seen.get('url') == f'{API_BASE}/file/botTOK/photos/file_9.jpg')


def http_404(req, timeout=None):
    raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, None)


def url_err(req, timeout=None):
    raise urllib.error.URLError('нет сети')


with unittest.mock.patch('urllib.request.urlopen', http_404), \
        unittest.mock.patch.object(api, 'get_file',
                                   lambda fid: {'file_path': 'x.jpg'}):
    try:
        api.fetch_file('f')
        check('fetch_file: HTTP-ошибка — TelegramError', False)
    except TelegramError as e:
        check('fetch_file: HTTP-ошибка — TelegramError',
              'HTTP 404' in str(e))

with unittest.mock.patch('urllib.request.urlopen', url_err), \
        unittest.mock.patch.object(api, 'get_file',
                                   lambda fid: {'file_path': 'x.jpg'}):
    try:
        api.fetch_file('f')
        check('fetch_file: сетевая ошибка — TelegramError', False)
    except TelegramError as e:
        check('fetch_file: сетевая ошибка — TelegramError',
              'Ошибка сети' in str(e))

check('MockApi.fetch_file: демо-байты (сеть/диск не трогаются)',
      isinstance(MockApi().fetch_file('x'), bytes))
check('MockUserApi.fetch_message: демо-байты (сеть не трогается)',
      isinstance(MockUserApi().fetch_message(1, 2), bytes))

# ---- save_media (п58.2): картинка хода → файл на диске ----------------------


def media_entry(name='pic.png', data=None, mid=20):
    return {'name': name, 'mime': 'image/png',
            'data': PNG if data is None else data, 'message_id': mid}


api = FakeAPI()
d = make_daemon(api)
d._harness_chat = CHAT
d._harness_is_admin = True
wd = TMP / 'wd_save'
wd.mkdir(exist_ok=True)
d.harness.sessions.get(CHAT).workdir = str(wd)
d._harness_media = [media_entry()]

# 13. Запись: относительный путь от workdir, байты верны
res = d._harness_tool('save_media', {'path': 'sub/pic.png'})
check('save_media: файл создан (родительские каталоги, байты)',
      (wd / 'sub' / 'pic.png').read_bytes() == PNG)
check('save_media: ответ — путь к файлу',
      os.path.realpath(str(wd / 'sub' / 'pic.png')) in res)

# 14. Нет медиа в ходе — ошибка (харнес превратит в строку, цикл жив)
d._harness_media = []
try:
    d._harness_tool('save_media', {'path': 'x.png'})
    check('save_media: без медиа — ошибка', False)
except Exception as e:
    check('save_media: без медиа — ошибка', 'нет изображения' in str(e))

# 15. Не-админ — отказ (явная проверка, как у cd)
d._harness_is_admin = False
d._harness_media = [media_entry()]
try:
    d._harness_tool('save_media', {'path': 'x.png'})
    check('save_media: не-админ — отказ', False)
except Exception as e:
    check('save_media: не-админ — отказ', 'администратор' in str(e))
d._harness_is_admin = True

# 16. Перезапись — снимок прежней версии (семантика write)
(wd / 'old.png').write_bytes(b'OLD')
res2 = d._harness_tool('save_media', {'path': 'old.png'})
check('save_media: перезапись — снимок прежней версии',
      'snapshot' in res2 and (wd / 'old.png').read_bytes() == PNG)

# 17. Несколько картинок: без name — ошибка со списком; по name — выбор
d._harness_media = [media_entry('a.png'),
                    media_entry('b.jpg', data=b'JPGDATA')]
try:
    d._harness_tool('save_media', {'path': 'multi.png'})
    check('save_media: несколько картинок без name — ошибка', False)
except Exception as e:
    check('save_media: несколько без name — ошибка со списком имён',
          'a.png' in str(e) and 'b.jpg' in str(e))
d._harness_tool('save_media', {'path': 'multi.png', 'name': 'b.jpg'})
check('save_media: выбор по name',
      (wd / 'multi.png').read_bytes() == b'JPGDATA')
try:
    d._harness_tool('save_media', {'path': 'x.png', 'name': 'c.png'})
    check('save_media: неизвестный name — ошибка', False)
except Exception as e:
    check('save_media: неизвестный name — ошибка со списком',
          'доступны' in str(e))

# 18. Абсолютный путь — работает
d._harness_media = [media_entry()]
abs_p = TMP / 'abs_save.png'
d._harness_tool('save_media', {'path': str(abs_p)})
check('save_media: абсолютный путь', abs_p.read_bytes() == PNG)
d._harness_media = []

# 19. e2e: картинка в ходе → модель вызывает save_media → файл на диске
api = FakeAPI()
d = make_daemon(api)
wd2 = TMP / 'wd_e2e'
wd2.mkdir(exist_ok=True)
d.harness.sessions.get(CHAT).workdir = str(wd2)
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'save_media',
                           'arguments': {'path': 'e2e.png'}}]),
               text_resp('сохранил')])
d.harness.client = llm
start_worker(d)
d._process_updates([upd_doc(21, 'pic.png', 'сохрани на диск')])
ok = wait_for(lambda: api.sent)
check('save_media e2e: ответ дошёл', ok)
check('save_media e2e: файл на диске с байтами картинки',
      (wd2 / 'e2e.png').read_bytes() == PNG)
check('save_media e2e: байты хода очищены после хода',
      d._harness_media == [])

# ---- save_media через ходы (п58.3): ответ на картинку / message_id ------------

# 20. Ответ на картинку: байты прошлого хода не живём — докачка по
# file_id из записи inbox (сценарий владельца: картинка в одном
# сообщении, «сохрани на диск» — ответом на него)
api = FakeAPI()
d = make_daemon(api)
wd3 = TMP / 'wd_reply'
wd3.mkdir(exist_ok=True)
d.harness.sessions.get(CHAT).workdir = str(wd3)
# запись картинки-сообщения — как демон её пишет в inbox
d.inbox.append(agentd._agent_msg(upd_doc(636, 'pic.png')))
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'save_media',
                           'arguments': {'path': 'reply.png'}}]),
               text_resp('сохранил')])
d.harness.client = llm
start_worker(d)
d._process_updates([upd(639, {'reply_to_message': {
    'message_id': 636, 'date': 1700000600,
    'chat': {'id': CHAT, 'type': 'private'},
    'from': {'id': ADMIN_ID, 'first_name': 'Артем'},
    'text': 'pic.png'}}, 'сохрани на диск')])
ok = wait_for(lambda: api.sent)
check('save_media ответ: ответ дошёл', ok)
check('save_media ответ: файл записан (докачка по file_id)',
      (wd3 / 'reply.png').read_bytes() == PNG)
check('save_media ответ: fetch_file вызван (сообщение 636)',
      api.fetches == ['doc1'])
check('save_media ответ: на диск само ничего не упало',
      api.disk_calls == [])

# 21. Явный message_id: photo — file_id самого большого размера
api = FakeAPI()
d = make_daemon(api)
wd4 = TMP / 'wd_mid'
wd4.mkdir(exist_ok=True)
d.harness.sessions.get(CHAT).workdir = str(wd4)
d._harness_chat = CHAT
d._harness_is_admin = True
d._harness_msg = None
d.inbox.append(agentd._agent_msg(upd_photo(631)))
d._harness_tool('save_media', {'path': 'by_mid.png', 'message_id': 631})
check('save_media message_id: файл записан',
      (wd4 / 'by_mid.png').read_bytes() == PNG)
check('save_media message_id: photo → file_id большого размера',
      api.fetches == ['p_big'])

# 22. Ошибки источника: не найдено / не картинка / нет ответа / потолок
try:
    d._harness_tool('save_media', {'path': 'x.png', 'message_id': 999})
    check('save_media message_id: не найдено — ошибка', False)
except Exception as e:
    check('save_media message_id: не найдено — ошибка',
          'не найдено' in str(e))

d.inbox.append(agentd._agent_msg(upd(634, {}, 'привет')))
try:
    d._harness_tool('save_media', {'path': 'x.png', 'message_id': 634})
    check('save_media message_id: не картинка — ошибка', False)
except Exception as e:
    check('save_media message_id: не картинка — ошибка',
          'не картинка' in str(e))

d._harness_msg = {'reply_to': 634}
try:
    d._harness_tool('save_media', {'path': 'x.png'})
    check('save_media ответ: на не-картинку — ошибка', False)
except Exception as e:
    check('save_media ответ: на не-картинку — ошибка',
          'нет картинки' in str(e))

d._harness_msg = None
try:
    d._harness_tool('save_media', {'path': 'x.png'})
    check('save_media: без источника — ошибка с подсказкой', False)
except Exception as e:
    check('save_media: без источника — ошибка с подсказкой',
          'export_records' in str(e))

old_cap = agentd.HARNESS_VISION_MAX_BYTES
agentd.HARNESS_VISION_MAX_BYTES = 10
try:
    d._harness_tool('save_media', {'path': 'x.png', 'message_id': 631})
    check('save_media: потолок при докачке — ошибка', False)
except Exception as e:
    check('save_media: потолок при докачке — ошибка', 'потолок' in str(e))
finally:
    agentd.HARNESS_VISION_MAX_BYTES = old_cap

# 23. User-режим: ответ на картинку — fetch_message (чат, message_id)
api = FakeAPIUser()
d = make_daemon(api)
wd5 = TMP / 'wd_user_reply'
wd5.mkdir(exist_ok=True)
d.harness.sessions.get(CHAT).workdir = str(wd5)
d.inbox.append(agentd._agent_msg(upd_doc(641, 'pic.png')))
d._harness_chat = CHAT
d._harness_is_admin = True
d._harness_msg = {'reply_to': 641}
d._harness_tool('save_media', {'path': 'user_reply.png'})
check('save_media user-режим: ответ — fetch_message вызван',
      api.msg_fetches == [(CHAT, 641)]
      and (wd5 / 'user_reply.png').read_bytes() == PNG)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

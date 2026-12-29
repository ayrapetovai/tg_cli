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
(документ .txt, анимированный/видео стикер) — как раньше
(пропуск/без скачивания); статичный стикер — картинка vision
(решение владельца 2026-12-23).
Юнит fetch_file: успех/HTTP-ошибка/сеть стабом urlopen (паттерн
test_harness_web), демо-моки без сети и диска.

download (п168, заменяет save_media п58.2/п58.3): файл сообщения →
на диск — относительный путь от workdir и абсолютный, быстрый путь
картинок (байты хода — п58.2), выбор по name (несколько файлов),
перезапись со снимком, не-админ — отказ, нет источника — ошибка
(квитанция result — текст, тул не бросает наверх), e2e через тул-цикл.

download через ходы: ответ на файл (#636 → «сохрани на диск»
отдельным сообщением — докачка по file_id), явный message_id
(+chat — любой другой чат), фолбэк индекса памяти, маршрутизация
бот/аккаунт (любая ошибка бота — фолбэк, user-зона — только
аккаунт, чистый user-режим — download_message).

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
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, agentd_harness, harness_tools
from tg_cli.api import API_BASE, MockApi, TelegramApi, TelegramError
from tg_cli.config import Config
from tg_cli.harness import SYSTEM_PROMPT_ADMIN, Harness, SessionStore, HandleOpts, RunOpts
from tg_cli.user_api import MockUserApi
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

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
r = h.handle(1, 'какого цвета?', opts=HandleOpts(images=[IMG]))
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
h = Harness(llm, run=RunOpts(executor=lambda n, a: 'ок', max_iters=5))
h.handle(2, 'посмотри', opts=HandleOpts(images=[IMG]))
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
h.handle(4, 'смотри', opts=HandleOpts(images=[IMG]))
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
check('инфо: стикер статичный — картинка .webp',
      agentd._agent_image_info({'media': 'sticker',
                                'sticker_animated': False,
                                'sticker_video': False})
      == ('sticker.webp', '.webp'))
check('инфо: стикер без флагов — статичный (картинка)',
      agentd._agent_image_info({'media': 'sticker'})
      == ('sticker.webp', '.webp'))
check('инфо: стикер анимированный — не картинка',
      agentd._agent_image_info({'media': 'sticker',
                                'sticker_animated': True}) is None)
check('инфо: стикер видео — не картинка',
      agentd._agent_image_info({'media': 'sticker',
                                'sticker_video': True}) is None)

# ---- уровень демона (маршрутизация) -----------------------------------------


def make_daemon(api):
    global _cfg_n
    _cfg_n += 1
    # merge_window 0: склейка п64 выключена — этот файл проверяет
    # маршрутизацию/картинки по отдельным сообщениям (склейка —
    # test_harness_merge.py); доставка — п84: фейковая модель send не
    # зовёт → страховка доставляет финал
    cfg_data = {'token': 'x', 'owner_id': ADMIN_ID,
                'harness': {'enabled': True, 'api_key': 'k', 'model': 'm',
                            'merge_window': 0}}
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


def upd_sticker(uid, animated=False, video=False):
    return upd(uid, {'sticker': {'file_id': 'st1', 'emoji': 'laugh',
                                 'is_animated': animated,
                                 'is_video': video}})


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
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd_doc(1, 'pic.png', 'что тут?')])
ok = wait_for(lambda: api.sent)
check('демон: документ-картинка — ответ дошёл', ok)
check('демон: скачивание по file_id (бот)', api.fetches == ['doc1'])
check('память: download_file не вызывался (бот)', api.disk_calls == [])
c = llm.calls[0]['messages'][1]['content']
check('демон: части запроса — текст + картинка',
      isinstance(c, list) and len(c) == 2
      and c[0] == {'type': 'text', 'text': '[сообщение #1] что тут?'}
      and c[1]['image_url']['url'].startswith('data:image/png;base64,'))
check('демон: inbox-запись без base64 (аудит лёгкий)',
      len(d._inbox.inbox) == 1 and 'base64' not in json.dumps(d._inbox.inbox[0]))

# 8. Photo без текста: метка вложения + картинка частями запроса
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('фото принято')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd_photo(2)])
ok = wait_for(lambda: api.sent)
check('демон: photo без текста — ответ дошёл (не пропуск)', ok)
check('демон: photo — file_id самого большого размера',
      api.fetches == ['p_big'])
c = llm.calls[0]['messages'][1]['content']
check('демон: метка вложения в тексте истории',
      isinstance(c, list) and c[0] == {'type': 'text',
                                       'text': '[сообщение #2] '
                                               '[приложено изображение: '
                                               'photo.jpg]'}
      and c[1]['image_url']['url'].startswith('data:image/jpeg;base64,'))

# 9. Потолок размера: честная пометка, картинки в запросе нет
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('понял, файл велик')])
d._core.harness._llm.client = llm
start_worker(d)
old = agentd_harness.HARNESS_VISION_MAX_BYTES
agentd_harness.HARNESS_VISION_MAX_BYTES = 10
try:
    d._process_updates([upd_doc(3, 'big.png', 'смотри файл')])
    # константу восстанавливаем ПОСЛЕ завершения хода: worker
    # асинхронный — восстановление раньше давало прогон мимо потолка
    ok = wait_for(lambda: api.sent)
    time.sleep(0.1)
finally:
    agentd_harness.HARNESS_VISION_MAX_BYTES = old
c = llm.calls[0]['messages'][1]['content']
check('потолок: ответ дошёл', ok)
check('потолок: пометка о лимите в тексте модели',
      isinstance(c, str) and 'потолок' in c and 'модели не отправлено' in c)

# 10. Сбой скачивания: пометка модели, демон жив
api = FakeAPI(fail_fetch=True)
d = make_daemon(api)
llm = FakeLLM([text_resp('не вижу файл'), text_resp('второе прошло')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd_doc(4, 'pic.png', 'что тут?'),
                    upd_doc(5, 'pic2.png', 'и это?')])
ok = wait_for(lambda: len(api.sent) == 2)
check('сбой: оба ответа дошли (worker жив)', ok)
check('сбой: пометка «не удалось скачать» в тексте модели',
      'не удалось скачать' in str(llm.calls[0]['messages'][1]['content']))

# 11. Документ не-картинка: как раньше (скачивания нет, текст обработан)
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('текст прочитал')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd_doc(6, 'notes.txt', 'прочитай')])
ok = wait_for(lambda: api.sent)
check('не-картинки: скачиваний не было', api.fetches == [])
check('не-картинки: текст обработан как раньше (+метка медиа п168)', ok
      and llm.calls[0]['messages'][1]['content'] == '[сообщение #6] '
      'прочитай [документ: notes.txt]')

# 11b. Статичный стикер без текста — картинка vision (решение
# владельца 2026-12-23): скачивание по file_id, метка вложения,
# data-URL image/webp
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('стикер принят')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd_sticker(7)])
ok = wait_for(lambda: api.sent)
check('стикер: ответ дошёл (не пропуск)', ok)
check('стикер: скачивание по file_id (бот)', api.fetches == ['st1'])
c = llm.calls[0]['messages'][1]['content']
check('стикер: метка вложения + картинка частями запроса',
      isinstance(c, list) and c[0] == {'type': 'text',
                                       'text': '[сообщение #7] '
                                               '[приложено изображение: '
                                               'sticker.webp]'}
      and c[1]['image_url']['url'].startswith('data:image/webp;base64,'))

# 11c. Анимированный стикер — не картинка (пропуск как раньше:
# скачивания нет, LLM не дёргается)
api = FakeAPI()
d = make_daemon(api)
llm = FakeLLM([text_resp('лишнее')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd_sticker(8, animated=True)])
time.sleep(0.3)
check('стикер аним: LLM не дёргался', llm.calls == [])
check('стикер аним: скачиваний не было', api.fetches == [])
check('стикер аним: ничего не отправлено', api.sent == [])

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
d._core.harness._llm.client = llm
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

# ---- download (п168): файл сообщения → на диск ------------------------------


def media_entry(name='pic.png', data=None, mid=20):
    return {'name': name, 'mime': 'image/png',
            'data': PNG if data is None else data, 'message_id': mid}


def turn_rec(mid=20, media='document', file_name='pic.png',
             file_id='doc1', chat_id=CHAT):
    """Запись вложения текущего хода (формат _harness_msg: запись
    inbox/source, п58.3/п168)."""
    return {'chat_id': chat_id, 'message_id': mid, 'media': media,
            'file_name': file_name, 'file_id': file_id, 'text': ''}


api = FakeAPI()
d = make_daemon(api)
d._turn_ctx._harness_chat = CHAT
d._turn_ctx._harness_is_admin = True
wd = TMP / 'wd_download'
wd.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd)

# 13. Вложение текущего хода: относительный путь от workdir, байты,
# квитанция (result=ok + структурные поля — решение владельца
# 2026-12-29)
d._turn_ctx._harness_msg = turn_rec()
res = d._harness_tool('download', {'path': 'sub/pic.png'})
check('download: файл создан (родительские каталоги, байты)',
      (wd / 'sub' / 'pic.png').read_bytes() == PNG)
check('download: квитанция — result=ok + path/size/name/account/source',
      res.get('result') == 'ok'
      and res.get('path') == os.path.realpath(str(wd / 'sub' / 'pic.png'))
      and res.get('size') == len(PNG) and res.get('name') == 'pic.png'
      and res.get('account') == 'bot'
      and 'текущее сообщение' in res.get('source', ''))
check('download: бот-ветка — fetch_file по file_id',
      api.fetches == ['doc1'])

# 14. Быстрый путь фото: байты хода (_harness_media, п58.2) — без
# повторной докачки (уже скачаны для vision)
api.fetches.clear()
d._turn_ctx._harness_msg = turn_rec(mid=21, media='photo',
                                    file_name=None, file_id='p_big')
d._turn_ctx._harness_media = [media_entry('photo.jpg', mid=21)]
res = d._harness_tool('download', {'path': 'fast.png'})
check('download: фото быстрый путь — байты из памяти (fetch_file не зван)',
      res.get('result') == 'ok' and api.fetches == []
      and (wd / 'fast.png').read_bytes() == PNG
      and 'photo.jpg' in res.get('source', ''))

# 15. Нет источника — ошибка (тул не бросает наверх: текст в result —
# решение владельца 2026-12-29)
d._turn_ctx._harness_msg = None
d._turn_ctx._harness_media = []
res = d._harness_tool('download', {'path': 'x.png'})
check('download: без источника — текст ошибки в result',
      'export_records' in res.get('result', ''))

# 16. Не-админ — отказ (явная проверка, как у cd)
d._turn_ctx._harness_is_admin = False
d._turn_ctx._harness_msg = turn_rec()
res = d._harness_tool('download', {'path': 'x.png'})
check('download: не-админ — отказ в result',
      'администратор' in res.get('result', ''))
d._turn_ctx._harness_is_admin = True

# 17. Перезапись — снимок прежней версии (семантика write)
(wd / 'old.png').write_bytes(b'OLD')
res = d._harness_tool('download', {'path': 'old.png'})
check('download: перезапись — снимок прежней версии',
      res.get('result') == 'ok'
      and len(d._store.snapshots.list_snapshots(wd / 'old.png')) == 1
      and (wd / 'old.png').read_bytes() == PNG)

# 18. Несколько файлов (пачка sources): без name — ошибка со списком;
# по name — выбор; неизвестный name — ошибка
d._turn_ctx._harness_msg = {'sources': [
    turn_rec(mid=30, file_name='a.txt', file_id='fa'),
    turn_rec(mid=31, media='video', file_name='b.mp4', file_id='fb')]}
res = d._harness_tool('download', {'path': 'multi.bin'})
check('download: несколько файлов без name — ошибка со списком имён',
      'a.txt' in res.get('result', '')
      and 'b.mp4' in res.get('result', ''))
res = d._harness_tool('download', {'path': 'multi.bin', 'name': 'b.mp4'})
check('download: выбор по name',
      res.get('result') == 'ok' and api.fetches[-1] == 'fb')
res = d._harness_tool('download', {'path': 'multi.bin', 'name': 'c.bin'})
check('download: неизвестный name — ошибка со списком доступных',
      'доступны' in res.get('result', ''))

# 19. Абсолютный путь — работает
d._turn_ctx._harness_msg = turn_rec()
abs_p = TMP / 'abs_download.png'
res = d._harness_tool('download', {'path': str(abs_p)})
check('download: абсолютный путь',
      res.get('result') == 'ok' and abs_p.read_bytes() == PNG)
d._turn_ctx._harness_msg = None

# 20. e2e: документ-не-картинка в ходе (метка «[документ: ...]» —
# п168, модель видит файл) → модель вызывает download → файл на диске
api = FakeAPI()
d = make_daemon(api)
wd2 = TMP / 'wd_e2e'
wd2.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd2)
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'download',
                           'arguments': {'path': 'e2e.txt'}}]),
               text_resp('сохранил')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd_doc(21, 'report.txt', 'сохрани на диск')])
ok = wait_for(lambda: api.sent)
check('download e2e: ответ дошёл', ok)
check('download e2e: файл на диске (fetch_file по file_id)',
      (wd2 / 'e2e.txt').read_bytes() == PNG and api.fetches == ['doc1'])
check('download e2e: текстовый ход — метка медиа (п168)',
      llm.calls[0]['messages'][1]['content']
      == '[сообщение #21] сохрани на диск [документ: report.txt]')
check('download e2e: байты хода очищены после хода',
      d._turn_ctx._harness_media == [])

# 21. Цель ответа: байты прошлого хода не живём — докачка по file_id
# из записи inbox (сценарий владельца: файл в одном сообщении,
# «сохрани на диск» — ответом на него)
api = FakeAPI()
d = make_daemon(api)
wd3 = TMP / 'wd_reply'
wd3.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd3)
# запись файла-сообщения — как демон её пишет в inbox
d._inbox.inbox.append(agentd._agent_msg(upd_doc(636, 'pic.png')))
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'download',
                           'arguments': {'path': 'reply.png'}}]),
               text_resp('сохранил')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(639, {'reply_to_message': {
    'message_id': 636, 'date': 1700000600,
    'chat': {'id': CHAT, 'type': 'private'},
    'from': {'id': ADMIN_ID, 'first_name': 'Артем'},
    'text': 'pic.png'}}, 'сохрани на диск')])
ok = wait_for(lambda: api.sent)
check('download ответ: ответ дошёл', ok)
check('download ответ: файл записан (докачка по file_id)',
      (wd3 / 'reply.png').read_bytes() == PNG and api.fetches == ['doc1'])

# 22. Явный message_id: photo — file_id самого большого размера;
# chat == текущий чат хода — нормализуется; inbox вытеснен — индекс
# памяти
api = FakeAPI()
d = make_daemon(api)
wd4 = TMP / 'wd_mid'
wd4.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd4)
d._turn_ctx._harness_chat = CHAT
d._turn_ctx._harness_is_admin = True
d._turn_ctx._harness_msg = None
d._inbox.inbox.append(agentd._agent_msg(upd_photo(631)))
res = d._harness_tool('download', {'path': 'by_mid.png',
                                   'message_id': 631, 'chat': 100})
check('download message_id: файл записан (chat=текущий — нормализация)',
      res.get('result') == 'ok'
      and (wd4 / 'by_mid.png').read_bytes() == PNG)
check('download message_id: photo → file_id большого размера',
      api.fetches == ['p_big'])
d._counters.media_index['100:632'] = 'p_idx'
res = d._harness_tool('download', {'path': 'idx.png', 'message_id': 632})
check('download: inbox вытеснен — file_id из индекса памяти',
      res.get('result') == 'ok' and api.fetches[-1] == 'p_idx')

# 23. Ошибки источника — текст в result (тул не бросает наверх)
res = d._harness_tool('download', {'path': 'x.png', 'message_id': 999})
check('download message_id: нет ни в inbox ни в индексе — ошибка',
      'скачать нельзя' in res.get('result', ''))

d._inbox.inbox.append(agentd._agent_msg(upd(634, {}, 'привет')))
res = d._harness_tool('download', {'path': 'x.png', 'message_id': 634})
check('download message_id: в сообщении нет файла — ошибка',
      'нет файла' in res.get('result', ''))

d._turn_ctx._harness_msg = {'reply_to': 634}
res = d._harness_tool('download', {'path': 'x.png'})
check('download ответ: на не-файл — ошибка',
      'нет файла' in res.get('result', ''))

res = d._harness_tool('download', {'path': 'x.txt', 'chat': 200})
check('download chat: chat без message_id — ошибка',
      'message_id' in res.get('result', ''))
res = d._harness_tool('download', {'path': 'x.txt', 'chat': 'abc',
                                   'message_id': 1})
check('download chat: не-целый chat — ошибка',
      'целое' in res.get('result', ''))

# 24. chat-параметр — любой другой чат (запись inbox этого чата)
api = FakeAPI()
d = make_daemon(api)
wd6 = TMP / 'wd_chat'
wd6.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd6)
d._turn_ctx._harness_chat = CHAT
d._turn_ctx._harness_is_admin = True
d._turn_ctx._harness_msg = None
d._inbox.inbox.append({'chat_id': '200', 'message_id': 77,
                       'media': 'document', 'file_name': 'a.txt',
                       'file_id': 'c200', 'text': ''})
res = d._harness_tool('download', {'path': 'other.txt', 'chat': 200,
                                   'message_id': 77})
check('download chat: файл из другого чата (чат в source)',
      res.get('result') == 'ok'
      and (wd6 / 'other.txt').read_bytes() == PNG
      and 'чат 200' in res.get('source', '')
      and api.fetches == ['c200'])

# 25. Фолбэк на аккаунт: скачивание — чтение, фолбэк при любой ошибке
# бота безопасен (решение владельца 2026-12-29)
class FakeAPIUserDL(FakeAPIUser):
    """download_message: пишет файл в dest_dir (паттерн Telethon:
    возврат (path, info), файл именует библиотека)."""

    def download_message(self, chat_id, message_id, dest_dir='.'):
        self.disk_calls.append(('download_message', chat_id, message_id))
        p = Path(dest_dir) / 'telethon_named.bin'
        p.write_bytes(self.fetch_data)
        return p, {'file_id': str(message_id),
                   'file_size': len(self.fetch_data)}


api = FakeAPI(fail_fetch=True)
d = make_daemon(api)
wd7 = TMP / 'wd_fallback'
wd7.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd7)
d._turn_ctx._harness_chat = CHAT
d._turn_ctx._harness_is_admin = True
d._turn_ctx._harness_msg = turn_rec(mid=40, file_id='doc40')
d._user.user_api = FakeAPIUserDL()
d._user._user_state = 'connected'
_pre_dl = set(Path(tempfile.gettempdir()).glob('tgcli_download_*'))
res = d._harness_tool('download', {'path': 'fb.bin'})
check('download фолбэк: аккаунт скачал (бот упал)',
      res.get('result') == 'ok' and res.get('account') == 'user'
      and (wd7 / 'fb.bin').read_bytes() == PNG)
check('download фолбэк: download_message(chat, mid) вызван',
      d._user.user_api.disk_calls[-1] == ('download_message', CHAT, 40))
check('download: temp-каталог убран',
      set(Path(tempfile.gettempdir()).glob('tgcli_download_*')) == _pre_dl)

# 26. User-зона (бота в чате нет): только аккаунт; не подключён —
# честная ошибка
api = FakeAPI()
d = make_daemon(api)
wd8 = TMP / 'wd_userzone'
wd8.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd8)
d._turn_ctx._harness_chat = CHAT
d._turn_ctx._harness_is_admin = True
d._turn_ctx._harness_msg = None
d._inbox.inbox.append({'chat_id': '-100200', 'message_id': 55,
                       'media': 'video', 'file_name': 'clip.mp4',
                       'file_id': 'u55', 'text': ''})
res = d._harness_tool('download', {'path': 'clip.mp4', 'chat': -100200,
                                   'message_id': 55})
check('download user-зона: аккаунт не подключён — честная ошибка',
      'аккаунт' in res.get('result', '') and api.fetches == [])
d._user.user_api = FakeAPIUserDL()
d._user._user_state = 'connected'
res = d._harness_tool('download', {'path': 'clip.mp4', 'chat': -100200,
                                   'message_id': 55})
check('download user-зона: аккаунт скачал (бот не при чём)',
      res.get('result') == 'ok' and res.get('account') == 'user'
      and (wd8 / 'clip.mp4').read_bytes() == PNG
      and api.fetches == []
      and d._user.user_api.disk_calls[-1]
      == ('download_message', '-100200', 55))

# 27. Чистый user-режим (демон на аккаунте): download_message —
# главный API (цель ответа: докачка по chat+message_id, inbox не нужен)
api = FakeAPIUserDL()
d = make_daemon(api)
wd9 = TMP / 'wd_user'
wd9.mkdir(exist_ok=True)
d._core.harness.sessions.get(CHAT).workdir = str(wd9)
d._turn_ctx._harness_chat = CHAT
d._turn_ctx._harness_is_admin = True
d._inbox.inbox.append(agentd._agent_msg(upd_doc(641, 'pic.png')))
d._turn_ctx._harness_msg = {'reply_to': 641}
res = d._harness_tool('download', {'path': 'user_dl.png'})
check('download user-режим: download_message(chat, mid) вызван',
      res.get('result') == 'ok' and res.get('account') == 'user'
      and (wd9 / 'user_dl.png').read_bytes() == PNG
      and api.disk_calls[-1] == ('download_message', CHAT, 641))
check('download user-режим: fetch_file (Bot API) не вызывался',
      api.fetches == [])

# ---- view_image (п62): файл-картинка с диска → глаза модели -------------------

wd_vi = TMP / 'wd_view'
wd_vi.mkdir(exist_ok=True)
(wd_vi / 'pic.png').write_bytes(PNG)
(wd_vi / 'notes.txt').write_bytes('обычный текстовый файл'.encode('utf-8'))
(wd_vi / 'fake.png').write_bytes('не картинка вовсе, просто байты'
                                 .encode('utf-8'))
(wd_vi / 'pic.webp').write_bytes(b'RIFF\x00\x00\x00\x00WEBPVP8 ')
(wd_vi / 'pic.gif').write_bytes(b'GIF89a' + b'\x00' * 16)

# 24. Юнит: путь → dict {'image', 'text'}; data-URL, mime по сигнатуре
res = harness_tools.view_image_file({'path': 'pic.png'}, str(wd_vi))
img = res.get('image') or {}
check('view_image: dict {"image", "text"}',
      isinstance(img, dict) and bool(res.get('text')))
check('view_image: png data-URL и mime',
      img.get('mime') == 'image/png'
      and img.get('url') == 'data:image/png;base64,'
      + base64.b64encode(PNG).decode('ascii'))
check('view_image: name — basename', img.get('name') == 'pic.png')

# 25. Абсолютный путь работает
res_abs = harness_tools.view_image_file(
    {'path': str(wd_vi / 'pic.png')}, str(TMP))
check('view_image: абсолютный путь',
      res_abs['image']['url'].startswith('data:image/png;base64,'))

# 26. Сигнатура важнее расширения: фальшивый .png — ошибка; webp/gif — mime
try:
    harness_tools.view_image_file({'path': 'fake.png'}, str(wd_vi))
    check('view_image: фальшивый png (не картинка) — ошибка', False)
except harness_tools.ToolError as e:
    check('view_image: фальшивый png (не картинка) — ошибка',
          'не поддерживаемое изображение' in str(e))
check('view_image: webp — image/webp',
      harness_tools.view_image_file({'path': 'pic.webp'},
                                    str(wd_vi))['image']['mime']
      == 'image/webp')
check('view_image: gif — image/gif',
      harness_tools.view_image_file({'path': 'pic.gif'},
                                    str(wd_vi))['image']['mime']
      == 'image/gif')

# 27. Ошибки: не найден, без пути, потолок
try:
    harness_tools.view_image_file({'path': 'no_such.png'}, str(wd_vi))
    check('view_image: файл не найден — ошибка', False)
except harness_tools.ToolError as e:
    check('view_image: файл не найден — ошибка', 'не найден' in str(e))
try:
    harness_tools.view_image_file({}, str(wd_vi))
    check('view_image: без пути — ошибка', False)
except harness_tools.ToolError as e:
    check('view_image: без пути — ошибка', 'path' in str(e))
old_cap = harness_tools.VIEW_IMAGE_MAX_BYTES
harness_tools.VIEW_IMAGE_MAX_BYTES = 8
try:
    harness_tools.view_image_file({'path': 'pic.png'}, str(wd_vi))
    check('view_image: сверх потолка — ошибка', False)
except harness_tools.ToolError as e:
    check('view_image: сверх потолка — ошибка', 'потолк' in str(e))
finally:
    harness_tools.VIEW_IMAGE_MAX_BYTES = old_cap

# 28. Диспетч: имя в TOOL_NAMES, execute работает
check('view_image: в TOOL_NAMES',
      'view_image' in harness_tools.TOOL_NAMES)
check('view_image: диспетч через execute',
      isinstance(harness_tools.execute('view_image',
                                       {'path': 'pic.png'},
                                       str(wd_vi)), dict))

# 29. Ядро: цикл подставляет картинку user-сообщением с частями;
# история — только текст (base64 не персистится)
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'view_image',
                           'arguments': {'path': 'pic.png'}}]),
               text_resp('вижу, там кот')])
h = Harness(llm, run=RunOpts(executor=lambda n, a: harness_tools.execute(n, a, str(wd_vi)), max_iters=5))
r = h.handle(30, 'посмотри фото')
check('view_image ядро: ответ дошёл', r['text'] == 'вижу, там кот')
c2 = llm.calls[1]['messages']
check('view_image ядро: второй вызов видит картинку '
      '(user-сообщение с частями)',
      c2[-1].get('role') == 'user'
      and isinstance(c2[-1].get('content'), list)
      and any(p.get('type') == 'image_url' for p in c2[-1]['content']))
check('view_image ядро: метка в частях',
      'pic.png' in str(c2[-1]['content'][0]))
hist = h.sessions.get(30).history
check('view_image ядро: история только текстом (без base64)',
      'base64' not in json.dumps(hist, ensure_ascii=False)
      and any(m['role'] == 'tool'
              and 'Показал' in str(m.get('content'))
              for m in hist))

# 30. Несколько картинок за раунд + видимы на последующих раундах
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'view_image',
                           'arguments': {'path': 'pic.png'}},
                          {'id': 'c2', 'name': 'view_image',
                           'arguments': {'path': 'pic.webp'}}]),
               tool_resp([{'id': 'c3', 'name': 'glob',
                           'arguments': {'pattern': '*'}}]),
               text_resp('вижу обе')])
h = Harness(llm, run=RunOpts(executor=lambda n, a: harness_tools.execute(n, a, str(wd_vi)), max_iters=5))
h.handle(31, 'посмотри две')
check('view_image: несколько картинок — обе в частях',
      sum(1 for p in llm.calls[1]['messages'][-1]['content']
          if p.get('type') == 'image_url') == 2)
check('view_image: картинка видна и на следующем раунде',
      any(p.get('type') == 'image_url'
          for p in llm.calls[2]['messages'][-1]['content']
          if isinstance(p, dict)))

# 31. Ошибка инструмента: строка модели, картинок в запросе нет
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'view_image',
                           'arguments': {'path': 'notes.txt'}}]),
               text_resp('это не картинка')])
h = Harness(llm, run=RunOpts(executor=lambda n, a: harness_tools.execute(n, a, str(wd_vi)), max_iters=5))
h.handle(32, 'посмотри')
hist = h.sessions.get(32).history
check('view_image ошибка: строка модели',
      any(m['role'] == 'tool'
          and 'не поддерживаемое изображение' in str(m.get('content'))
          for m in hist))
check('view_image ошибка: в следующем вызове картинок нет',
      not any(isinstance(m.get('content'), list)
              and any(p.get('type') == 'image_url'
                      for p in m['content'] if isinstance(p, dict))
              for m in llm.calls[1]['messages']))

# 32. e2e демон: админ-ход, модель вызывает view_image — картинка
# частями запроса; история без base64
api = FakeAPI()
d = make_daemon(api)
wd_vi2 = TMP / 'wd_vi_e2e'
wd_vi2.mkdir(exist_ok=True)
(wd_vi2 / 'photo.jpg').write_bytes(PNG)   # магия png — mime png
d._core.harness.sessions.get(CHAT).workdir = str(wd_vi2)
llm = FakeLLM([tool_resp([{'id': 'c1', 'name': 'view_image',
                           'arguments': {'path': 'photo.jpg'}}]),
               text_resp('на фото кот')])
d._core.harness._llm.client = llm
start_worker(d)
d._process_updates([upd(40, {}, 'посмотри фото на диске')])
ok = wait_for(lambda: api.sent)
check('view_image e2e: ответ дошёл', ok)
check('view_image e2e: картинка частями запроса',
      llm.calls[1]['messages'][-1].get('role') == 'user'
      and any(p.get('type') == 'image_url'
              for p in llm.calls[1]['messages'][-1]['content']
              if isinstance(p, dict)))
check('view_image e2e: история без base64',
      'base64' not in json.dumps(
          d._core.harness.sessions.get(CHAT).history, ensure_ascii=False))

# 33. Регистрация: белый список, схема, промпт админа
check('view_image: в HARNESS_TOOL_NAMES',
      'view_image' in agentd.HARNESS_TOOL_NAMES)
check('view_image: схема в HARNESS_TOOL_SCHEMAS',
      'view_image' in {s['function']['name']
                       for s in agentd.HARNESS_TOOL_SCHEMAS})
check('view_image: упомянут в промпте админа',
      'view_image' in SYSTEM_PROMPT_ADMIN)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 1 истории чата (HARNESS.md «Персистентная
история чата», решение владельца 2026-12-19).

Проверяет: round-trip записи (колонки + record JSON; медиа — только
file_id/транскрипт, без байтов); лимит per-chat (самые старые —
первыми, другие чаты не затрагиваются); лимит 0 — без срезки;
потолок файла — срезка самых старых + VACUUM (файл реально
сжимается); крошечный потолок удаляет всё; «рестарт» (новое
хранилище из того же файла) — записи целы; ошибка (путь —
каталог) — исключение не наружу; режим ОЗУ (path=None) — no-op;
мусор на входе — no-op.

Проводка демона: харнес включён — стор указывает на chat_history.db
рядом с конфигом; _process_updates пишет сообщения (с admin-маркером);
история пишется НЕЗАВИСИМО от ёмкости inbox; «рестарт» — история
цела; /wipe (реальный путь Harness.handle) стирает сессию, история
не тронута; кастомный chat_history_path (относительный) — от
каталога конфига; харнес выключен — стора нет, файл не создаётся.
Конфиг: дефолты ключей, мусор/отрицательные — дефолт, разрешение
пути. Аудит безопасности покрывает chat_history* и кастомный путь.

Фаза 2: поиск (query регистр/подстрока, фильтры chat/author/период,
limit); метки удалений (mark_deleted — без физ. удаления, первичная
метка сохраняется); тулз chat_history (диспетчер, выдача, кап).

Фаза 3: исходящие (ответы бота) пишутся в историю через _log_sent —
Telegram не отдаёт боту его собственные сообщения; полный текст
(кап — только RAM-кольцо); автор — бот (getMe, кеш; сбой — без
автора); правка — edited-маркер; выдача — «[исх.]».

Запуск: python test_chathistory.py (cwd не важен).
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, security
from tg_cli.agentd_interaction import SentExtra
from tg_cli.chathistory import ChatHistoryStore, SearchExtra, SearchFilter
from tg_cli.config import Config
from tg_cli.harness import HandleOpts
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_chathistory_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
for _ in range(20):
    if not TMP.exists():
        break
    time.sleep(0.1)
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
CHAT = '100'


def rec(mid, text='привет', chat=CHAT, author=ADMIN_ID, name='Юзер',
        **extra):
    """Нормализованная запись inbox (форма _agent_msg): author —
    author_id, name — имя автора (колонка author)."""
    d = {'chat_id': chat, 'chat': 'Юзер', 'chat_type': 'private',
         'message_id': mid, 'date': 1700000000 + mid,
         'author': name, 'author_id': author, 'text': text,
         'media': None, 'file_name': None, 'file_id': None,
         'reply_to': None, 'reply_text': None}
    d.update(extra)
    return d


def rows(path, chat=None):
    """Сырые записи из файла: [(id, chat_id, message_id, record)]."""
    conn = sqlite3.connect(str(path))
    try:
        q = 'SELECT id, chat_id, message_id, record FROM chat_history'
        args = ()
        if chat is not None:
            q += ' WHERE chat_id = ?'
            args = (chat,)
        q += ' ORDER BY id'
        return conn.execute(q, args).fetchall()
    finally:
        conn.close()


# 1. Round-trip: запись → колонки + record JSON
p = TMP / 'h1.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'первое сообщение'))
rs = rows(p)
check('round-trip: одна запись', len(rs) == 1)
check('round-trip: колонки (chat_id/message_id)',
      rs[0][1] == CHAT and rs[0][2] == 1)
data = json.loads(rs[0][3])
check('round-trip: record JSON (текст/автор/date)',
      data['text'] == 'первое сообщение'
      and data['author_id'] == ADMIN_ID and data['date'] == 1700000001)

# 2. Медиа: file_id/транскрипт — без байтов
st.record(rec(2, media='voice', file_id='fid123',
              transcript='привет — голосовое'))
rs = rows(p)
data2 = json.loads(rs[1][3])
check('запись: медиа — file_id/транскрипт, без байтов',
      data2.get('file_id') == 'fid123'
      and data2.get('transcript') == 'привет — голосовое'
      and 'bytes' not in data2 and 'data' not in data2)

# 3. Лимит per-chat: самые старые — первыми; другие чаты целы
p = TMP / 'limit.db'
st = ChatHistoryStore(p, per_chat_limit=3)
for i in range(1, 6):
    st.record(rec(i, f'чат сто {i}'))
for i in range(1, 4):
    st.record(rec(100 + i, f'чат двести {i}', chat='200'))
rs = rows(p)
check('лимит: чат 100 — три свежих (старые срезаны)',
      [r[2] for r in rs if r[1] == CHAT] == [3, 4, 5])
check('лимит: чат 200 — три записи (не затронут)',
      [r[2] for r in rs if r[1] == '200'] == [101, 102, 103])

# 4. Лимит 0 — без срезки
p = TMP / 'nolimit.db'
st = ChatHistoryStore(p, per_chat_limit=0)
for i in range(1, 11):
    st.record(rec(i))
check('лимит=0: срезки нет', len(rows(p)) == 10)

# 5. Потолок файла: срезка самых старых + VACUUM
p = TMP / 'cap.db'
CAP = 96 * 1024
big = 'ы' * 5000
st = ChatHistoryStore(p, per_chat_limit=0, max_bytes=CAP)
for i in range(1, 9):          # 8 записей × ~10 КБ — потолок превышен
    st.record(rec(i, f'{i} ' + big))
size = os.path.getsize(p)
rs = rows(p)
ids = [r[2] for r in rs]
check('потолок: старые записи срезаны, хвост непрерывен',
      0 < len(rs) < 8 and ids == list(range(9 - len(rs), 9)))
check('потолок: файл уложился в лимит (VACUUM)', size <= CAP)

# 6. Крошечный потолок: удаляет всё (лимит есть лимит)
p = TMP / 'tiny.db'
st = ChatHistoryStore(p, per_chat_limit=0, max_bytes=100)
st.record(rec(1, big))
check('крошечный потолок: все записи срезаны', rows(p) == [])

# 7. «Рестарт»: новое хранилище из того же файла — записи целы
p = TMP / 'restart.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'до рестарта'))
st2 = ChatHistoryStore(p, per_chat_limit=100)
rs = rows(p)
check('рестарт: запись цела (чистка стартап её не тронула)',
      len(rs) == 1 and json.loads(rs[0][3])['text'] == 'до рестарта')

# 8. Ошибка (путь — каталог): исключение не наружу, конвейер жив
adir = TMP / 'adir'
adir.mkdir()
st = ChatHistoryStore(str(adir), per_chat_limit=10)
try:
    st.record(rec(1))
    check('ошибка: исключение не наружу (warning — внутри)', True)
except Exception:
    check('ошибка: исключение не наружу', False)

# 9. Режим ОЗУ (path=None): record — no-op
st = ChatHistoryStore(None, per_chat_limit=10)
st.record(rec(1))
check('ОЗУ: record — no-op', st._path is None)

# 10. Мусор на входе: нет chat_id / не словарь — no-op, файл не создан
p = TMP / 'garbage.db'
st = ChatHistoryStore(p, per_chat_limit=10)
st.record({'text': 'без чата'})
st.record('не словарь')
st.record(None)
check('мусор: записей нет, файл не создан', not p.exists())

# 10b. Нет chat_id — warning в лог (наблюдаемость; тихая потеря данных
# исключена — решение владельца 2026-12-20, баг «голых» апдейтов)
import logging as _logging

_warns = []


class _WarnCap(_logging.Handler):
    def emit(self, record):
        _warns.append(record.getMessage())


_cap = _WarnCap()
_lg = _logging.getLogger('tg_cli')
_lg.addHandler(_cap)
try:
    st.record({'text': 'без чата', 'message_id': 7, 'author': 'Юзер'})
finally:
    _lg.removeHandler(_cap)
check('нет chat_id: warning в лог (тихая потеря исключена)',
      any('нет chat_id' in w for w in _warns))

# ---- проводка демона ----------------------------------------------------------


class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True

    def delete_message(self, chat, mid):
        return {'chat_id': chat, 'message_id': mid}

    def get_me(self):
        return {'id': 42, 'first_name': 'ТестБот', 'username': 'test_bot'}


def upd(uid, text):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': 777, 'first_name': 'Юзер'}, 'text': text}}


def make_cfg(name, top=None, harness_extra=None):
    """Конфиг в своём каталоге (chat_history.db рядом с ним)."""
    d = TMP / name
    d.mkdir(parents=True, exist_ok=True)
    data = {'token': 'x', 'owner_id': ADMIN_ID}
    data.update(top or {})
    harness = {'enabled': True, 'model': 'm', 'workdir': str(TMP)}
    harness.update(harness_extra or {})
    data['harness'] = harness
    p = d / 'cfg.json'
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Config(p)


# 11. Демон: стор — chat_history.db рядом с конфигом; запись есть
cfg = make_cfg('d1')
d = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                       None, 'allow')
ch1 = TMP / 'd1' / 'chat_history.db'
check('демон: стор указывает на chat_history.db рядом с конфигом',
      d._store._chathistory is not None and d._store._chathistory._path == str(ch1))
d._process_updates([upd(1, 'первое сообщение')])
rs = rows(ch1)
check('демон: сообщение записано в историю',
      len(rs) == 1
      and json.loads(rs[0][3])['text'] == 'первое сообщение')
check('демон: запись с admin-маркером',
      json.loads(rs[0][3]).get('admin') is True)

# 12. Inbox полон: история пишется независимо от ёмкости
cfg2 = make_cfg('d2', top={'inbox_max_messages': 1})
d2 = agentd.AgentDaemon(SimpleNamespace(config=cfg2, api=FakeAPI()),
                        None, 'allow')
d2._process_updates([upd(1, 'первое')])
d2._process_updates([upd(2, 'второе')])
ch2 = TMP / 'd2' / 'chat_history.db'
rs = rows(ch2)
check('inbox полон: история записана независимо от ёмкости', len(rs) == 2)
check('inbox полон: inbox — потолок (dropped)',
      len(d2._inbox.inbox) == 1 and d2._inbox.dropped == 1)

# 13. «Рестарт» демона: история цела; /wipe историю не трогает
d2b = agentd.AgentDaemon(SimpleNamespace(config=cfg2, api=FakeAPI()),
                         None, 'allow')
d2b._process_updates([upd(3, 'третье')])
rs = rows(ch2)
check('рестарт: история цела (новый демон дописал — 3 записи)',
      len(rs) == 3 and [r[2] for r in rs] == [1, 2, 3])
sess = d2b._core.harness.sessions.get(CHAT)
sess.history.append({'role': 'user', 'content': 'ручное сообщение'})
res = d2b._core.harness.handle(CHAT, '/wipe', opts=HandleOpts(is_admin=True))
check('/wipe: сессия стёрта (реальный путь Harness.handle)',
      res.get('iterations') == 0
      and CHAT not in d2b._core.harness.sessions.chats())
rs = rows(ch2)
check('/wipe: история чата не тронута', len(rs) == 3)

# 14. Кастомный chat_history_path: относительный — от каталога конфига
cfg3 = make_cfg('d3',
                harness_extra={'chat_history_path': 'custom/my_history.db'})
d3 = agentd.AgentDaemon(SimpleNamespace(config=cfg3, api=FakeAPI()),
                        None, 'allow')
check('демон: кастомный chat_history_path — от каталога конфига',
      d3._store._chathistory is not None
      and d3._store._chathistory._path
      == str(TMP / 'd3' / 'custom' / 'my_history.db'))

# 15. Харнес выключен: стора нет, файл истории не создаётся
cfg4 = make_cfg('d4', harness_extra={'enabled': False})
d4 = agentd.AgentDaemon(SimpleNamespace(config=cfg4, api=FakeAPI()),
                        None, 'allow')
check('харнес выключен: стора нет', d4._store._chathistory is None)
d4._process_updates([upd(1, 'сообщение')])
check('харнес выключен: файл истории не создан',
      not (TMP / 'd4' / 'chat_history.db').exists())

# ---- конфиг и аудит ------------------------------------------------------------

# 16. Конфиг: дефолты, мусор/отрицательные — дефолт, разрешение пути
pp = TMP / 'cfg_props'
pp.mkdir(parents=True, exist_ok=True)
c = Config(pp / 'cfg.json')
check('конфиг: дефолт лимита — 10000',
      c.harness_chat_history_limit == 10000)
check('конфиг: дефолт потолка — 50 МБ',
      c.harness_chat_history_max_mb == 50.0)
check('конфиг: дефолт пути — None', c.harness_chat_history_path is None)
c.data['harness']['chat_history_limit'] = 'мусор'
check('конфиг: мусор лимита — дефолт',
      c.harness_chat_history_limit == 10000)
c.data['harness']['chat_history_limit'] = -5
check('конфиг: отрицательный лимит — дефолт',
      c.harness_chat_history_limit == 10000)
c.data['harness']['chat_history_max_mb'] = 'x'
check('конфиг: мусор МБ — дефолт',
      c.harness_chat_history_max_mb == 50.0)
c.data['harness']['chat_history_path'] = 'rel/history.db'
check('конфиг: относительный путь — от каталога конфига',
      c.harness_chat_history_path == str(pp / 'rel' / 'history.db'))
# п77: на Linux «C:\...» не абсолютный (Path.is_absolute — False) —
# абсолютный путь по платформе
abs_h = (r'C:\abs\history.db' if sys.platform == 'win32'
         else '/abs/history.db')
c.data['harness']['chat_history_path'] = abs_h
check('конфиг: абсолютный путь — как есть',
      c.harness_chat_history_path == abs_h)
c.data['harness']['chat_history_path'] = '   '
check('конфиг: только пробелы — None',
      c.harness_chat_history_path is None)

# 17. Аудит безопасности: chat_history* накрывается + кастомный путь
SEC = TMP / 'sec'
SEC.mkdir()
sec_cfg = SEC / 'cfg.json'
sec_cfg.write_text('{}', encoding='utf-8')
(SEC / 'chat_history.db').write_bytes(b'x')
(SEC / 'chat_history.db-wal').write_bytes(b'x')
targets = security.sensitive_targets(SimpleNamespace(path=sec_cfg))
names = {Path(t).name for t in targets}
check('аудит: chat_history.db + sidecar накрываются',
      'chat_history.db' in names and 'chat_history.db-wal' in names)
custom = SEC / 'custom' / 'my_history.db'
custom.parent.mkdir(parents=True, exist_ok=True)
custom.write_bytes(b'x')
cfgc = SimpleNamespace(path=sec_cfg,
                       harness_chat_history_path=str(custom))
targets_c = security.sensitive_targets(cfgc)
names_c = {Path(t).name for t in targets_c}
check('аудит: кастомный chat_history_path накрывается',
      'my_history.db' in names_c)

# ---- фаза 2: поиск, метки удалений, инструмент chat_history --------------------

# 18. search: query (подстрока, регистр не важен, кириллица), фильтры
#      chat/author/период, limit
p = TMP / 'search.db'
st = ChatHistoryStore(p, per_chat_limit=1000)
st.record(rec(1, 'Привет мир', chat='100', name='Тимур'))
st.record(rec(2, 'пока мир', chat='100', name='Артем'))
st.record(rec(3, 'что-то ещё', chat='200', name='Тимур'))
r = st.search(SearchFilter(query='привет'))
check('поиск: query — регистр не важен (кириллица)',
      len(r) == 1 and r[0][2] == 1)
r = st.search(SearchFilter(query='МИР'))
check('поиск: query — ВЕРХНИЙ регистр тоже находит (casefold)',
      len(r) == 2)
r = st.search(SearchFilter(query='мир'))
check('поиск: query — подстрока в нескольких',
      sorted(x[2] for x in r) == [1, 2])
r = st.search(SearchFilter(chat='200'))
check('поиск: фильтр chat', len(r) == 1 and r[0][1] == '200')
r = st.search(SearchFilter(author='тимур'))
check('поиск: фильтр author — регистр не важен',
      sorted(x[2] for x in r) == [1, 3])
r = st.search(SearchFilter(since=1700000002))
check('поиск: since — не раньше', sorted(x[2] for x in r) == [2, 3])
r = st.search(SearchFilter(until=1700000002))
check('поиск: until — не позже', sorted(x[2] for x in r) == [1, 2])
r = st.search(SearchFilter(), limit=2)
check('поиск: limit — свежие первыми', [x[2] for x in r] == [3, 2])
check('поиск: нет совпадений — пусто',
      st.search(SearchFilter(query='нет_такой_подстроки')) == [])

# 19. mark_deleted: метка без физического удаления; первичное время
#      сохраняется; помеченная видна в поиске
p = TMP / 'markdel.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'удаляемое сообщение'))
st.record(rec(2, 'оставляемое сообщение'))
n = st.mark_deleted('100', 1, when=1700000500)
check('метка: помечена одна запись', n == 1)
check('метка: запись НЕ удалена физически', len(rows(p)) == 2)
conn = sqlite3.connect(str(p))
da = conn.execute('SELECT deleted_at FROM chat_history '
                  'WHERE message_id = 1').fetchone()[0]
conn.close()
check('метка: deleted_at = when', da == 1700000500)
n2 = st.mark_deleted('100', 1, when=1700000900)
check('метка: повторный delete — 0 (уже помечена)', n2 == 0)
conn = sqlite3.connect(str(p))
da2 = conn.execute('SELECT deleted_at FROM chat_history '
                   'WHERE message_id = 1').fetchone()[0]
conn.close()
check('метка: время не сдвинулось (первичная сохраняется)',
      da2 == 1700000500)
check('метка: нет такого сообщения — 0', st.mark_deleted('100', 999) == 0)
r = st.search(SearchFilter(query='удаляемое сообщение'))
check('метка: помеченная видна в поиске с deleted_at',
      len(r) == 1 and r[0][4] == 1700000500)

# 20. Тулз chat_history: диспетчер, выдача, метка удаления через delete
cfg5 = make_cfg('d5')
d5 = agentd.AgentDaemon(SimpleNamespace(config=cfg5, api=FakeAPI()),
                        None, 'allow')
d5._process_updates([upd(1, 'Привет мир'), upd(2, 'второе сообщение')])
out = d5._harness_tool('chat_history', {'query': 'привет'})
check('тулз: диспетчер → выдача строкой с текстом',
      isinstance(out, str) and 'Привет мир' in out)
check('тулз: заголовок с фильтром query', 'query=' in out)
# удаление тулзом delete → метка в истории (хук op_delete)
d5._harness_tool('delete', {'chat': 100, 'mid': 1})
out = d5._harness_tool('chat_history', {'query': 'Привет мир'})
check('delete-хук: метка «[удалено:» в выдаче', '[удалено:' in out)
# п174: флаг deleted=True/False — на каждой записи выдачи
check('п174: удалённая запись — deleted=True', 'deleted=True' in out)
out2q = d5._harness_tool('chat_history', {'query': 'второе сообщение'})
check('п174: живая запись — deleted=False',
      'deleted=False' in out2q and 'deleted=True' not in out2q)
rs = rows(TMP / 'd5' / 'chat_history.db')
check('delete-хук: запись физически в истории (не удалена)',
      len(rs) == 2)
# limit кап: не падает
check('тулз: limit кап (200) — не падает',
      isinstance(d5._harness_tool('chat_history', {'limit': 999}), str))
# мусор since → CommandError
try:
    d5._harness_tool('chat_history', {'since': 'мусор'})
    check('тулз: мусор since — отказ', False)
except agentd.CommandError:
    check('тулз: мусор since — отказ', True)
# харнес выключен → отказ
try:
    d4._harness_tool('chat_history', {})
    check('тулз: харнес выключен — отказ', False)
except agentd.CommandError:
    check('тулз: харнес выключен — отказ', True)

# 21. Кап текста записи; поиск по всем чатам vs фильтр chat
long_text = 'д' * 2000
cfg6 = make_cfg('d6')
d6 = agentd.AgentDaemon(SimpleNamespace(config=cfg6, api=FakeAPI()),
                        None, 'allow')
d6._process_updates([upd(1, long_text)])
out = d6._harness_tool('chat_history', {'query': 'ддд'})
check('тулз: текст усечён до капа с «…»',
      '…' in out and long_text[:1000] in out and long_text not in out)
# два чата: без chat — все чаты, с chat — фильтр
cfg7 = make_cfg('d7')
d7 = agentd.AgentDaemon(SimpleNamespace(config=cfg7, api=FakeAPI()),
                        None, 'allow')
u1 = {'update_id': 1, 'message': {
    'message_id': 1, 'date': 1700000001,
    'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
    'from': {'id': 777, 'first_name': 'Юзер'}, 'text': 'в личке'}}
u2 = {'update_id': 2, 'message': {
    'message_id': 2, 'date': 1700000002,
    'chat': {'id': -100200, 'type': 'supergroup', 'title': 'Группа'},
    'from': {'id': 777, 'first_name': 'Юзер'}, 'text': 'в группе'}}
d7._process_updates([u1, u2])
out_all = d7._harness_tool('chat_history', {'query': 'в '})
check('тулз: без chat — поиск по всем чатам',
      'в личке' in out_all and 'в группе' in out_all)
out_one = d7._harness_tool('chat_history', {'chat': 100, 'query': 'в '})
check('тулз: фильтр chat — только чат 100',
      'в личке' in out_one and 'в группе' not in out_one)

# ---- фаза 3: исходящие (ответы бота) ------------------------------------------

# 22. _log_sent → история: исходящая запись (маркер out, автор —
#      бот, полный текст, origin), оба направления в одном файле
cfg8 = make_cfg('d8')
d8 = agentd.AgentDaemon(SimpleNamespace(config=cfg8, api=FakeAPI()),
                        None, 'allow')
d8._log_sent(100, {'message_id': 5, 'date': 1700000500},
             'ответ бота', 'answer')
rs = rows(TMP / 'd8' / 'chat_history.db')
check('исх.: запись есть (1)', len(rs) == 1)
data = json.loads(rs[0][3])
check('исх.: маркер out + origin',
      data.get('out') is True and data.get('origin') == 'answer')
check('исх.: ID в record JSON — строки (chat числом от вызывающего, '
      'author_id из getMe — число)',
      data.get('chat_id') == '100' and data.get('author_id') == '42')
check('исх.: автор — бот (getMe)',
      data.get('author') == 'ТестБот' and str(data.get('author_id')) == '42')
check('исх.: колонки (chat/mid/date)',
      rs[0][1] == '100' and rs[0][2] == 5
      and data.get('date') == 1700000500)
long_out = 'о' * 500
d8._log_sent(100, {'message_id': 6, 'date': 1700000501}, long_out, 'send')
rs = rows(TMP / 'd8' / 'chat_history.db')
check('исх.: полный текст (кап 200 — только RAM-кольцо)',
      json.loads(rs[1][3]).get('text') == long_out)
check('исх.: RAM-кольцо — текст усечён (прежнее поведение)',
      len(d8._store.sent_log[-1]['text']) == 201)
d8._log_sent(100, {'message_id': 5, 'date': 1700000502}, 'правка', 'edit')
rs = rows(TMP / 'd8' / 'chat_history.db')
data = json.loads(rs[2][3])
check('исх.: правка — edited-маркер + origin=edit',
      data.get('edited') is True and data.get('origin') == 'edit')
d8._log_sent(100, {}, 'текст', 'send')
rs = rows(TMP / 'd8' / 'chat_history.db')
check('исх.: нет даты в квитанции — текущее время (не 0)',
      json.loads(rs[3][3]).get('date', 0) > 0)
d8._process_updates([upd(1, 'входящее')])
rs = rows(TMP / 'd8' / 'chat_history.db')
check('исх.: входящие и исходящие вместе (5 записей)', len(rs) == 5)
out = d8._harness_tool('chat_history', {'query': 'ответ бота'})
check('исх.: поиск находит ответ бота', 'ответ бота' in out)
check('исх.: выдача — «[исх.]» у автора', '[исх.]' in out)

# 23. Харнес выключен: _log_sent не падает, файл истории не создан
d4._log_sent(100, {'message_id': 1, 'date': 1700000600}, 'текст', 'send')
check('исх.: харнес выключен — не падает, файл не создан',
      not (TMP / 'd4' / 'chat_history.db').exists())


# 24. Сбой getMe: запись без автора, конвейер жив
class BadAPINoMe(FakeAPI):
    def get_me(self):
        raise RuntimeError('сеть упала')


cfg9 = make_cfg('d9')
d9 = agentd.AgentDaemon(SimpleNamespace(config=cfg9, api=BadAPINoMe()),
                        None, 'allow')
d9._log_sent(100, {'message_id': 7, 'date': 1700000700}, 'текст', 'send')
rs = rows(TMP / 'd9' / 'chat_history.db')
data = json.loads(rs[0][3])
check('исх.: getMe упал — запись без автора, out цел',
      len(rs) == 1 and data.get('author') is None
      and data.get('out') is True)

# 25. Полный путь тула send: send_message → история
#     (confirm: False — секция проверяет путь тула send → история;
#     механизм подтверждения п95 — test_harness_send_approval.py)
cfg10 = make_cfg('d10', harness_extra={'confirm': False})
d10 = agentd.AgentDaemon(SimpleNamespace(config=cfg10, api=FakeAPI()),
                         None, 'allow')
d10._harness_tool('send', {'chat': 200, 'text': 'привет из тула'})
rs = rows(TMP / 'd10' / 'chat_history.db')
check('исх.: тулз send → запись в истории',
      len(rs) == 1 and rs[0][1] == '200'
      and json.loads(rs[0][3]).get('text') == 'привет из тула')

# 26. Метка удаления работает и для исходящих (таблица общая)
n = d10._store._chathistory.mark_deleted('200', 1, when=1700000800)
out = d10._harness_tool('chat_history', {'query': 'привет из тула'})
check('исх.: метка удаления — и для исходящих',
      n == 1 and '[удалено:' in out)

# ---- CLI agent chat-history (план HARNESS.md, 2026-12-20) ---------------------

# 27. Стор: автор — имя ИЛИ ID (решение владельца 2026-12-20);
#      count — total квитанции (тот же WHERE, что у search)
p = TMP / 'authid.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'от Тимура', name='Тимур'))
st.record(rec(2, 'от Артема', name='Артем', author='888'))
r = st.search(SearchFilter(author='тимур'))
check('author: имя (регистр не важен)', len(r) == 1 and r[0][2] == 1)
r = st.search(SearchFilter(author='888'))
check('author: ID находит', len(r) == 1 and r[0][2] == 2)
r = st.search(SearchFilter(author='Тимур'))
check('author: имя — точное совпадение', len(r) == 1)
check('count: без фильтров — все записи', st.count(SearchFilter()) == 2)
check('count: с фильтром', st.count(SearchFilter(author='888')) == 1)
check('count: нет совпадений — 0', st.count(SearchFilter(query='нет_такого')) == 0)
check('count: файла нет — 0',
      ChatHistoryStore(TMP / 'no_such_file.db').count(SearchFilter()) == 0)

# 28. op_history: чтение для CLI (квитанция, фильтры, гейт)
cfg11 = make_cfg('d11')
d11 = agentd.AgentDaemon(SimpleNamespace(config=cfg11, api=FakeAPI()),
                         None, 'allow')
d11._process_updates([upd(1, 'первое входящее')])
d11._log_sent(100, {'message_id': 2, 'date': 1700000002},
              'ответ бота', 'answer')
resp = d11.op_history({})
check('op_history: квитанция count/total/messages',
      resp['count'] == 2 and resp['total'] == 2
      and len(resp['messages']) == 2)
check('op_history: новые сверху',
      resp['messages'][0]['message_id'] == 2
      and resp['messages'][0]['out'] is True)
check('op_history: author_id строкой — исходящее (ID из getMe — число)',
      resp['messages'][0]['author_id'] == '42')
m = resp['messages'][1]
check('op_history: входящее (out False, автор, чат)',
      m['out'] is False and m['author'] == 'Юзер'
      and m['chat_id'] == '100' and m['message_id'] == 1)
check('op_history: author_id строкой — входящее', m['author_id'] == '777')
check('op_history: поля квитанции полные',
      sorted(m.keys()) == ['author', 'author_id', 'chat_id',
                           'date', 'deleted_at', 'id', 'message_id',
                           'origin', 'out', 'text'])
resp = d11.op_history({'query': 'ответ'})
check('op_history: query-фильтр + total',
      resp['count'] == 1 and resp['total'] == 1)
resp = d11.op_history({'chat': 200})
check('op_history: chat-фильтр — нет совпадений',
      resp['count'] == 0 and resp['messages'] == [] and resp['total'] == 0)
resp = d11.op_history({'author': 'ТестБот'})
check('op_history: author — имя бота (исходящие)', resp['count'] == 1)
resp = d11.op_history({'author': '42'})
check('op_history: author — ID бота', resp['count'] == 1)
resp = d11.op_history({'limit': 1})
check('op_history: limit — count < total',
      resp['count'] == 1 and resp['total'] == 2)
try:
    d11.op_history({'limit': 'мусор'})
    check('op_history: мусор limit — отказ', False)
except agentd.CommandError:
    check('op_history: мусор limit — отказ', True)
try:
    d11.op_history({'since': 'мусор'})
    check('op_history: мусор since — отказ', False)
except agentd.CommandError:
    check('op_history: мусор since — отказ', True)
try:
    d4.op_history({})
    check('op_history: харнес выключен — отказ', False)
except agentd.CommandError:
    check('op_history: харнес выключен — отказ', True)
# deleted_at в квитанции; текст — фолбэк на транскрипт
d11._store._chathistory.mark_deleted('100', 1, when=1700000600)
resp = d11.op_history({'query': 'первое входящее'})
check('op_history: deleted_at в квитанции',
      resp['messages'][0]['deleted_at'] == 1700000600)
d11._store._chathistory.record(rec(3, text=None, media='voice',
                            transcript='текст голосового'))
resp = d11.op_history({'query': 'голосового'})
check('op_history: text — фолбэк на транскрипт',
      resp['count'] == 1 and resp['messages'][0]['text'] == 'текст голосового')

# 29. reply_to исходящих: ответ-цитата виден в записи истории
#      (решение владельца 2026-12-20 — «это не порядок»); без
#      цитаты поля нет (семантика как у входящих: reply_to есть
#      только при ответе)
cfg12 = make_cfg('d12', harness_extra={'confirm': False})
# (confirm: False — секция проверяет reply_to в записи истории тула
#  send; механизм подтверждения п95 — test_harness_send_approval.py)


class FakeAPIMedia(FakeAPI):
    def send_photo(self, chat, src, caption=None, reply_id=None,
                   silent=None):
        return {'message_id': 9, 'date': 1700001000}


d12 = agentd.AgentDaemon(SimpleNamespace(config=cfg12, api=FakeAPIMedia()),
                         None, 'allow')
d12._log_sent(100, {'message_id': 10, 'date': 1700000900}, 'цитата',
              'send', SentExtra(reply_to=1037))
rs = rows(TMP / 'd12' / 'chat_history.db')
check('исх.: reply_to — в записи истории',
      json.loads(rs[0][3]).get('reply_to') == 1037)
d12._log_sent(100, {'message_id': 11, 'date': 1700000901}, 'обычное',
              'send')
rs = rows(TMP / 'd12' / 'chat_history.db')
check('исх.: без reply_to — поля нет (не None)',
      'reply_to' not in json.loads(rs[1][3]))
# полный путь тула send: reply_to плоско (схема тула)
d12._harness_tool('send', {'chat': 200, 'text': 'цитата из тула',
                           'reply_to': 1049})
rs = rows(TMP / 'd12' / 'chat_history.db')
check('исх.: тулз send + reply_to — номер в записи',
      json.loads(rs[2][3]).get('reply_to') == 1049)
# медиа: send_media с reply_to
d12.op_send_media({'kind': 'photo', 'chat': 200, 'source': 'x.jpg',
                   'caption': 'фото', 'reply_to': 1050})
rs = rows(TMP / 'd12' / 'chat_history.db')
check('исх.: медиа + reply_to — номер в записи',
      json.loads(rs[3][3]).get('reply_to') == 1050)
# отложенная: send_later c kwargs reply_to → очередь → тик
d12.op_send_later({'send_at': 0, 'chat': 300, 'text': 'отложенная',
                   'kwargs': {'reply_to': 55}})
d12._queue_tick()
rs = rows(TMP / 'd12' / 'chat_history.db')
check('исх.: отложенная + reply_to — номер в записи',
      json.loads(rs[4][3]).get('reply_to') == 55
      and json.loads(rs[4][3]).get('text') == 'отложенная')

# ---- фильтры истории: курсор before_id, reply_to-колонка, media ----
# (LLM-ревью #1081 + consultation #1082 + владелец, 2026-12-20)

# 30. Миграция reply_to-колонки: старая БД (без колонки) →
#      ALTER + разовый backfill из record JSON; новые записи —
#      колонка заполняется write-стороной
p = TMP / 'migrate.db'
conn = sqlite3.connect(str(p))
conn.execute(
    'CREATE TABLE chat_history ('
    'id INTEGER PRIMARY KEY AUTOINCREMENT, '
    'chat_id TEXT NOT NULL, '
    'message_id INTEGER, '
    'author_id TEXT, '
    'author TEXT, '
    'date REAL NOT NULL DEFAULT 0, '
    'record TEXT NOT NULL, '
    'deleted_at REAL)')
conn.execute(
    'INSERT INTO chat_history (chat_id, message_id, author_id, '
    'author, date, record) VALUES (?, ?, ?, ?, ?, ?)',
    ('100', 1, '777', 'Юзер', 1700000001,
     json.dumps({'chat_id': '100', 'message_id': 1, 'text': 'старое',
                 'reply_to': 42}, ensure_ascii=False)))
conn.execute(
    'INSERT INTO chat_history (chat_id, message_id, author_id, '
    'author, date, record) VALUES (?, ?, ?, ?, ?, ?)',
    ('100', 2, '777', 'Юзер', 1700000002,
     json.dumps({'chat_id': '100', 'message_id': 2,
                 'text': 'без ответа'}, ensure_ascii=False)))
conn.commit()
conn.close()
st = ChatHistoryStore(p, per_chat_limit=100)
conn = sqlite3.connect(str(p))
cols = [r[1] for r in conn.execute('PRAGMA table_info(chat_history)')]
vals = conn.execute('SELECT reply_to FROM chat_history '
                    'ORDER BY id').fetchall()
conn.close()
check('миграция: reply_to-колонка добавлена старой БД',
      'reply_to' in cols)
check('миграция: backfill из record JSON (42 и NULL)',
      vals[0][0] == 42 and vals[1][0] is None)
st.record(rec(3, 'новое', reply_to=7))
conn = sqlite3.connect(str(p))
v3 = conn.execute('SELECT reply_to FROM chat_history '
                  'WHERE message_id = 3').fetchone()[0]
conn.close()
check('миграция: новая запись — колонка заполняется', v3 == 7)
r = st.search(SearchFilter(), SearchExtra(reply_to=42))
check('фильтр reply_to: мигрированная запись находится',
      len(r) == 1 and r[0][2] == 1)

# 31. Фильтр reply_to: search + count + комбинации
p = TMP / 'replyto.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'первое'))
st.record(rec(2, 'ответ на первое', reply_to=1))
st.record(rec(3, 'ответ на первое ещё', reply_to=1))
st.record(rec(4, 'ответ на другое', reply_to=99))
r = st.search(SearchFilter(), SearchExtra(reply_to=1))
check('reply_to: все ответы на #1', sorted(x[2] for x in r) == [2, 3])
check('reply_to: нет такого — пусто', st.search(SearchFilter(), SearchExtra(reply_to=999)) == [])
check('count: reply_to', st.count(SearchFilter(), SearchExtra(reply_to=1)) == 2)
check('reply_to + chat: комбинация фильтров',
      st.search(SearchFilter(chat='200'), SearchExtra(reply_to=1)) == [])

# 32. Фильтр media: тип + 'any' (любое медиа)
p = TMP / 'media.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'текст'))
st.record(rec(2, media='voice', transcript='голосовое'))
st.record(rec(3, media='photo', file_id='fid'))
st.record(rec(4, media='document', file_name='doc.pdf'))
r = st.search(SearchFilter(), SearchExtra(media='voice'))
check('media: фильтр по типу', len(r) == 1 and r[0][2] == 2)
r = st.search(SearchFilter(), SearchExtra(media='photo'))
check('media: photo находит', len(r) == 1 and r[0][2] == 3)
r = st.search(SearchFilter(), SearchExtra(media='any'))
check('media: any — любое медиа', sorted(x[2] for x in r) == [2, 3, 4])
check('media: нет такого типа — пусто', st.search(SearchFilter(), SearchExtra(media='video')) == [])
check('count: media any', st.count(SearchFilter(), SearchExtra(media='any')) == 3)

# 33. Курсор before_id: id — 7-й элемент кортежа; страницы не
#      пересекаются (пагинация по внутреннему id)
p = TMP / 'cursor.db'
st = ChatHistoryStore(p, per_chat_limit=100)
for i in range(1, 6):
    st.record(rec(i, f'сообщение {i}'))
r = st.search(SearchFilter())
check('курсор: id — 7-й элемент, свежие первыми',
      all(len(x) == 7 for x in r) and [x[6] for x in r] == [5, 4, 3, 2, 1])
r = st.search(SearchFilter(), SearchExtra(before_id=4))
check('курсор: before_id — записи старше',
      [x[2] for x in r] == [3, 2, 1])
r1 = st.search(SearchFilter(), limit=2)
r2 = st.search(SearchFilter(), SearchExtra(before_id=r1[-1][6]), limit=2)
r3 = st.search(SearchFilter(), SearchExtra(before_id=r2[-1][6]), limit=2)
check('курсор: страницы не пересекаются и покрывают всё',
      [x[2] for x in r1] == [5, 4] and [x[2] for x in r2] == [3, 2]
      and [x[2] for x in r3] == [1])
check('курсор: за последней страницей — пусто',
      st.search(SearchFilter(), SearchExtra(before_id=r3[-1][6])) == [])

# 34. Исходящее медиа: send_media пишет поле media в запись
#      (раньше был только caption/маркер '[фото]' в тексте)
cfg13 = make_cfg('d13')
d13 = agentd.AgentDaemon(SimpleNamespace(config=cfg13,
                                         api=FakeAPIMedia()),
                         None, 'allow')
d13.op_send_media({'kind': 'photo', 'chat': 100, 'source': 'x.jpg',
                   'caption': 'фото'})
rs = rows(TMP / 'd13' / 'chat_history.db')
check('исх. медиа: поле media в записи (kind)',
      json.loads(rs[0][3]).get('media') == 'photo')
check('исх. медиа: фильтр media находит запись бота',
      len(d13._store._chathistory.search(SearchFilter(), SearchExtra(media='photo'))) == 1)
d13._log_sent(100, {'message_id': 2, 'date': 1700001001}, 'текст',
              'send')
rs = rows(TMP / 'd13' / 'chat_history.db')
check('исх. текст: media-поля нет (не None)',
      'media' not in json.loads(rs[1][3]))

# 35. op_history: новые фильтры + id в квитанции + валидация
resp = d13.op_history({})
check('op_history: id в квитанции (курсор)',
      all('id' in m for m in resp['messages']))
resp = d13.op_history({'media': 'photo'})
check('op_history: фильтр media', resp['count'] == 1)
resp = d13.op_history({'before_id': 100})
check('op_history: before_id — записи старше курсора',
      resp['count'] == 2)
for bad, name in (({'media': 'мусор'}, 'media'),
                  ({'reply_to': 'мусор'}, 'reply_to'),
                  ({'before_id': 'мусор'}, 'before_id')):
    try:
        d13.op_history(bad)
        check(f'op_history: мусор {name} — отказ', False)
    except agentd.CommandError:
        check(f'op_history: мусор {name} — отказ', True)

# 36. Выдача тула: фильтры в заголовке; футер с курсором при упоре
#      в limit; вторая страница по курсору
cfg14 = make_cfg('d14')
d14 = agentd.AgentDaemon(SimpleNamespace(config=cfg14, api=FakeAPI()),
                         None, 'allow')
for i in range(1, 6):
    d14._process_updates([upd(i, f'сообщение {i}')])
out = d14._harness_tool('chat_history', {'media': 'any'})
check('тулз: нет медиа — пусто, фильтры не мешают',
      'Ничего не найдено' in out)
out = d14._harness_tool('chat_history', {'limit': 2})
check('тулз: упор в limit — футер с курсором',
      'Следующая страница' in out and 'before_id=' in out)
cursor = d14._store._chathistory.search(SearchFilter(), limit=2)[-1][6]
out2 = d14._harness_tool('chat_history', {'limit': 2,
                                          'before_id': cursor})
check('тулз: вторая страница по курсору (фильтр в заголовке)',
      'before_id=' in out2 and 'сообщение 3' in out2
      and 'сообщение 5' not in out2)

# 37. regex: UDF сопоставляет по значимым полям record
#      (текст/транскрипт/цитата/автор), регистр не важен; настоящая
#     regex-функциональность (чередование, класс символов, точка =
#      любой символ); битый паттерн — re.error (честно, не пусто)
p = TMP / 'regex.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'кот спит'))
st.record(rec(2, 'Кот играет'))
st.record(rec(3, 'собака лает'))
st.record(rec(4, 'нет совпадений'))
r = st.search(SearchFilter(query='кот'), SearchExtra(regex=True))
check('regex: регистр не важен (кот и Кот)',
      sorted(x[2] for x in r) == [1, 2])
r = st.search(SearchFilter(query='кот|собак'), SearchExtra(regex=True))
check('regex: чередование находит оба',
      sorted(x[2] for x in r) == [1, 2, 3])
r = st.search(SearchFilter(query='к[ао]т'), SearchExtra(regex=True))
check('regex: класс символов', sorted(x[2] for x in r) == [1, 2])
check('regex: точка = любой символ (иначе чем подстрока)',
      st.search(SearchFilter(query='к.т')) == []
      and len(st.search(SearchFilter(query='к.т'), SearchExtra(regex=True))) == 2)
st.record(rec(5, 'обычный текст', name='RegexАвтор'))
r = st.search(SearchFilter(query='regexавтор'), SearchExtra(regex=True))
check('regex: матчит по автору', len(r) == 1 and r[0][2] == 5)
try:
    st.search(SearchFilter(query='['), SearchExtra(regex=True))
    check('regex: битый паттерн — re.error (честная ошибка)', False)
except re.error:
    check('regex: битый паттерн — re.error (честная ошибка)', True)
check('count: regex', st.count(SearchFilter(query='кот'), SearchExtra(regex=True)) == 2)

# 38. Тулз chat_history + op_history: regex-параметр — метка
#      сматчившегося поля в выдаче, токен regex в заголовке,
#      CommandError на битый паттерн (честная ошибка)
cfg15 = make_cfg('d15')
d15 = agentd.AgentDaemon(SimpleNamespace(config=cfg15, api=FakeAPI()),
                         None, 'allow')
d15._process_updates([upd(1, 'кот спит'), upd(2, 'собака лает'),
                      upd(3, 'обычный текст')])
out = d15._harness_tool('chat_history', {'query': 'кот', 'regex': True})
check('тулз regex: метка [match→текст] при матче текста',
      '[match→текст]' in out and 'собака' not in out)
check('тулз regex: токен regex в заголовке', 'regex' in out)
out = d15._harness_tool('chat_history', {'query': 'юзер', 'regex': True})
check('тулз regex: метка [match→автор] при матче автора',
      '[match→автор]' in out)
try:
    d15._harness_tool('chat_history', {'query': '[', 'regex': True})
    check('тулз regex: битый паттерн — отказ', False)
except agentd.CommandError:
    check('тулз regex: битый паттерн — отказ', True)
resp = d15.op_history({'query': 'кот', 'regex': True})
check('op_history regex: находит', resp['count'] == 1
      and resp['messages'][0]['message_id'] == 1)
try:
    d15.op_history({'query': '[', 'regex': True})
    check('op_history regex: битый паттерн — отказ', False)
except agentd.CommandError:
    check('op_history regex: битый паттерн — отказ', True)

# 39. stats(): агрегаты по автору/дню (count/chars/words), фильтры
#      chat/since/until, limit — потолок; голосовые — по транскрипту,
#      reply_text (цитата) НЕ считается; файла нет — []
p = TMP / 'stats.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'кот спит', name='Кот'))
st.record(rec(2, 'кот играет', name='Кот'))
st.record(rec(3, 'кот рядом', name='Кот'))
st.record(rec(4, 'собака лает', name='Пёс'))
st.record(rec(5, '', name='Пёс', transcript='голосовое привет'))
items = st.stats()
check('stats: по автору — 2 группы', len(items) == 2)
check('stats: автор — по убыванию count',
      items[0]['key'] == 'Кот' and items[0]['count'] == 3)
check('stats: chars/words текста (Кот)',
      items[0]['chars'] == 27 and items[0]['words'] == 6)
check('stats: голосовые — по транскрипту (Пёс)',
      items[1]['key'] == 'Пёс' and items[1]['count'] == 2
      and items[1]['chars'] == 27 and items[1]['words'] == 4)
st.record(rec(6, 'в другом чате', chat='200', name='Кот'))
check('stats: фильтр chat', len(st.stats(chat='200')) == 1
      and st.stats(chat='200')[0]['count'] == 1)
check('stats: фильтр since',
      sorted(g['key'] for g in st.stats(since=1700000004))
      == ['Кот', 'Пёс'])
check('stats: фильтр until',
      len(st.stats(until=1700000002)) == 1
      and st.stats(until=1700000002)[0]['count'] == 2)
check('stats: limit — потолок числа групп',
      len(st.stats(limit=1)) == 1)
st.record(rec(7, 'текст', name='Иван', reply_to=1,
              reply_text='цитата очень длинная'))
g = [x for x in st.stats() if x['key'] == 'Иван'][0]
check('stats: reply_text (цитата) не считается в chars',
      g['chars'] == 5 and g['words'] == 1)
check('stats: файла нет — []',
      ChatHistoryStore(TMP / 'stats_none.db').stats() == [])
# день: ключ — локальная дата (TZ-независимо сверяем со strftime)
p2 = TMP / 'stats_day.db'
st2 = ChatHistoryStore(p2, per_chat_limit=100)
ds1 = 1700000000
st2.record(rec(8, 'день первый', date=ds1))
st2.record(rec(9, 'день второй', date=ds1 + 172800))
st2.record(rec(10, 'день второй снова', date=ds1 + 172860))
items = st2.stats(group_by='day')
k1 = time.strftime('%Y-%m-%d', time.localtime(ds1))
k2 = time.strftime('%Y-%m-%d', time.localtime(ds1 + 172800))
check('stats: по дню — 2 группы, ключи — локальные даты',
      [g['key'] for g in items] == sorted([k1, k2]))
check('stats: по дню — count по дням',
      [g['count'] for g in items] == [1, 2])

# 40. Тулз chat_stats + опы stats/chat_stats: таблица «ключ: N
#      записей, X симв., Y слов», заголовок с группировкой;
#      квитанция оп stats {group_by, total_records, groups}; мусор
#      group_by/limit — отказ; харнес выключен — отказ
cfg16 = make_cfg('d16')
d16 = agentd.AgentDaemon(SimpleNamespace(config=cfg16, api=FakeAPI()),
                         None, 'allow')
d16._process_updates([upd(1, 'кот спит'), upd(2, 'кот играет'),
                      upd(3, 'собака лает')])
out = d16._harness_tool('chat_stats', {})
check('тулз chat_stats: заголовок с группировкой',
      out.startswith('chat_stats: групп 1 (author)'))
check('тулз chat_stats: строка группы (count/chars/words)',
      'Юзер: 3 записей, 29 симв., 6 слов' in out)
out = d16.op_chat_stats({'group_by': 'day'})
check('op chat_stats day: заголовок (day)', '(day)' in out)
resp = d16.op_stats({})
check('op stats: квитанция {group_by, total_records, groups}',
      resp['group_by'] == 'author' and resp['total_records'] == 3
      and len(resp['groups']) == 1
      and resp['groups'][0]['count'] == 3)
try:
    d16._harness_tool('chat_stats', {'group_by': 'week'})
    check('тулз chat_stats: мусор group_by — отказ', False)
except agentd.CommandError:
    check('тулз chat_stats: мусор group_by — отказ', True)
try:
    d16.op_stats({'limit': 'abc'})
    check('op stats: мусор limit — отказ', False)
except agentd.CommandError:
    check('op stats: мусор limit — отказ', True)
cfg17 = make_cfg('d17', harness_extra={'enabled': False})
d17 = agentd.AgentDaemon(SimpleNamespace(config=cfg17, api=FakeAPI()),
                         None, 'allow')
try:
    d17.op_stats({})
    check('op stats: харнес выключен — отказ', False)
except agentd.CommandError:
    check('op stats: харнес выключен — отказ', True)
try:
    d17._harness_tool('chat_stats', {})
    check('тулз chat_stats: харнес выключен — отказ', False)
except agentd.CommandError:
    check('тулз chat_stats: харнес выключен — отказ', True)

# 41. ReDoS-страховка (решение владельца 2026-12-20; предрегуляная
#      отсечка — 2026-12-21): adversarial паттерн ((a+)+$-класс)
#      отклоняется ДО запуска матча (дерево разбора: квантор внутри
#      квантора / пересекающиеся альтернативы) — честно, без потока
#      и ожидания (старый флейк была гонка join/is_alive после
#      позднего join: sre-бэктрекинг держит GIL на всю длину
#      матча); guard-поток с таймаутом — вторая линия (для
#      экзотических форм, пропущенных эвристикой); опы превращают
#      отказ в CommandError с объяснением (модель видит отказ,
#      а не пустоту)
from tg_cli import chathistory as ch41

_orig_to41 = ch41.REGEX_TIMEOUT_SEC
ch41.REGEX_TIMEOUT_SEC = 0.3
p = TMP / 'redos.db'
st = ChatHistoryStore(p, per_chat_limit=100)
st.record(rec(1, 'обычный текст'))
# адверсарий для (a+)+b: квантор внутри квантора — отсекается
# пре-проверкой до SQL (сама запись безвредна)
st.record(rec(2, 'a' * 24 + '!'))
try:
    st.search(SearchFilter(query='(a+)+b'), SearchExtra(regex=True))
    check('ReDoS: search — отказ сложного паттерна (честная ошибка)',
          False)
except (ch41.RegexTimeout, ch41.RegexTooComplex):
    check('ReDoS: search — отказ сложного паттерна (честная ошибка)',
          True)
try:
    st.count(SearchFilter(query='(a+)+b'), SearchExtra(regex=True))
    check('ReDoS: count — отказ сложного паттерна', False)
except (ch41.RegexTimeout, ch41.RegexTooComplex):
    check('ReDoS: count — отказ сложного паттерна', True)
check('ReDoS: обычный паттерн — не отсеян, поиск работает',
      len(st.search(SearchFilter(query='обычный'), SearchExtra(regex=True))) == 1)
# guard-таймаут детерминирован: fn на sleep (отпускает GIL) — join
# срабатывает вовремя, поток жив → RegexTimeout (без гонки с
# завершением потока: sre-бэктрекинг держит GIL — старый флейк)
try:
    ch41._regex_guarded(lambda: time.sleep(1.0))
    check('ReDoS: guard — тайм-аут (детерминированный)', False)
except ch41.RegexTimeout:
    check('ReDoS: guard — тайм-аут (детерминированный)', True)
# опы: отказ → CommandError с объяснением (для модели)
d16._process_updates([upd(4, 'a' * 24 + '!')])
try:
    d16.op_history({'query': '(a+)+b', 'regex': True})
    check('ReDoS: op_history — CommandError (тайм-аут)', False)
except agentd.CommandError as e:
    check('ReDoS: op_history — CommandError (тайм-аут)',
          'тайм-аут' in str(e))
try:
    d16.op_chat_history({'query': '(a+)+b', 'regex': True})
    check('ReDoS: op_chat_history — CommandError (тайм-аут)', False)
except agentd.CommandError as e:
    check('ReDoS: op_chat_history — CommandError (тайм-аут)',
          'тайм-аут' in str(e))
ch41.REGEX_TIMEOUT_SEC = _orig_to41

# 42. has(): проверка (чат, сообщение) для дедупа зеркальных исходящих
#      (решение владельца 2026-12-22): отправка демона уже записана —
#      дренаж user-очереди пропускает дубль (индекс idx_ch_mid)

p42 = TMP / 'has.db'
st42 = ChatHistoryStore(p42)
st42.record(rec(1, 'первое'))
st42.record(rec(2, 'второе', chat='200'))
check('has: запись есть (чат+message_id)', st42.has('100', 1))
check('has: message_id из другого чата — нет', not st42.has('200', 1))
check('has: нет сообщения в чате — нет', not st42.has('100', 3))
check('has: chat_id строкой — работает', st42.has('100', 1))
check('has: мусор (None/мусор) — False, без падения',
      not st42.has(None, 1) and not st42.has('100', None)
      and not st42.has('100', 'мусор'))
st_ram = ChatHistoryStore(None)
check('has: режим ОЗУ — False (record no-op)', not st_ram.has('100', 1))

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

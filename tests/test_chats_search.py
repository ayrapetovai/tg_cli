# -*- coding: utf-8 -*-
"""Юнит-тесты поиска команды chats (п208): колонка username реестра
(миграция существующей БД со старой схемой; remember_chat с username;
None — сохраняет имеющийся), _remember_chats передаёт username из
апдейта; _chats_search — поиск по названию/@username/chat_id,
транслит в обе стороны («Полина» ↔ «Polina»), расслабленный критерий
(подстрока в любом месте), порядок релевантности (чем релевантнее —
тем ниже в списке выдачи — формулировка владельца п208).

Запуск: python test_chats_search.py (cwd не важен).
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli.commands import _remember_chats  # noqa: E402
from tg_cli.commands_send import (_chats_search, _norm_text,  # noqa: E402
                                  _translit_variants, cmd_chats)
from tg_cli.runtime_store import RuntimeErrorStore  # noqa: E402

TMP = Path(tempfile.gettempdir()) / 'tgcli_chats_search_unit'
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


# 1. Миграция существующего реестра (старая схема без username)
old_db = TMP / 'old_runtime.db'
con = sqlite3.connect(str(old_db))
con.execute("CREATE TABLE chats (chat_id TEXT PRIMARY KEY, "
            "title TEXT NOT NULL DEFAULT '')")
con.execute("INSERT INTO chats VALUES ('1', 'Старый чат')")
con.commit()
con.close()
st = RuntimeErrorStore(old_db)          # __init__ → _connect → миграция
st.remember_chat('1', 'Старый чат', 'old_user')
st.remember_chat('2', 'Новый', 'new_user')
rows = {r[0]: r for r in st.get_chat_rows()}
check('миграция: username в существующей БД записан',
      rows.get('1') == ('1', 'Старый чат', 'old_user'))
st.remember_chat('1', 'Старый чат')     # username=None — сохранение
rows = {r[0]: r for r in st.get_chat_rows()}
check('remember_chat: username=None — значение не затёрто',
      rows.get('1') == ('1', 'Старый чат', 'old_user'))
check('get_chat_rows: порядок реестра (старые первыми)',
      [r[0] for r in st.get_chat_rows()] == ['1', '2'])
st.remember_chat('2', 'Новый 2', 'new_user2')
rows = {r[0]: r for r in st.get_chat_rows()}
check('remember_chat: смена title — запись + username обновлён',
      rows.get('2') == ('2', 'Новый 2', 'new_user2'))

# 2. _remember_chats передаёт username из апдейта
calls = []
ctx = SimpleNamespace(config=SimpleNamespace(
    remember_chat=lambda cid, title, username=None:
    calls.append((cid, title, username)) or True))
_remember_chats(ctx, [{'message': {
    'chat': {'id': 300, 'title': 'Группа', 'username': 'grp300'}}},
    {'message': {'chat': {'id': 301, 'first_name': 'Имя',
                          'last_name': 'Фамилия'}}}])
check('_remember_chats: username апдейта передан (нет — None)',
      calls == [(300, 'Группа', 'grp300'), (301, 'Имя Фамилия', None)])

# 3. Нормализация и транслит
check('_norm_text: регистр, ё→е, пробелы',
      _norm_text('  Пушистые  ЖивотикиЁж ') == 'пушистые животикиеж')
check('_translit_variants: без кириллицы — как есть',
      _translit_variants('Polina') == ['Polina'])
variants = _translit_variants('принц')
check('_translit_variants: Принц — базовый prints + альтернативы',
      'prints' in variants and 'princ' in variants and 'prins' in variants)

# 4. _chats_search: поля, транслит в обе стороны, порядок релевантности
ROWS = [
    ('716828753', 'Принц Кель', 'elqelinho'),
    ('1996364472', 'Polina', ''),
    ('473734258', 'Артем', 'ayrapetovai'),
    ('93372553', 'BotFather', ''),
    ('123456789', 'мой принц', ''),
]


def search(query):
    return [r[0] for r in _chats_search(ROWS, query)]


check('поиск: название — подстрока в любом месте (расслабленный)',
      search('кель') == ['716828753'])
check('поиск: @username — точное совпадение',
      search('elqelinho') == ['716828753'])
check('поиск: chat_id — точное совпадение',
      search('473734258') == ['473734258'])
check('поиск: chat_id — префикс', search('123') == ['123456789'])
check('поиск: транслит в обе стороны Polina→Полина',
      search('Полина') == ['1996364472'])
check('поиск: транслит в обе стороны polina→Polina',
      search('polina') == ['1996364472'])
check('поиск: нет совпадений — пустой список',
      search('несуществующее') == [])
check('поиск: порядок — чем релевантнее, тем ниже в списке',
      search('принц') == ['123456789', '716828753'])
check('поиск: несколько слов — один запрос',
      search('принц кель') == ['716828753'])
check('поиск: пустое поле (без username) — без ошибок',
      search('botfather') == ['93372553'])

# 5. cmd_chats: склейка аргументов, предупреждение, выдача без запроса
st.remember_chat('716828753', 'Принц Кель', 'elqelinho')


class _Ui:
    def __init__(self):
        self.tables = []
        self.warns = []

    def table(self, headers, rows):
        self.tables.append((headers, list(rows)))

    def warn(self, text):
        self.warns.append(text)


ui = _Ui()
ctx2 = SimpleNamespace(config=SimpleNamespace(runtime=st))
cmd_chats(ctx2, ['принц', 'кель'], ui)
check('cmd_chats: несколько аргументов — один запрос',
      ui.tables[-1][1] == [('716828753', 'Принц Кель')])
cmd_chats(ctx2, ['абракадабра'], ui)
check('cmd_chats: ничего не найдено — предупреждение',
      'ничего не найдено' in ui.warns[-1])
cmd_chats(ctx2, [], ui)
check('cmd_chats: без запроса — весь реестр, сортировка по chat_id',
      [r[0] for r in ui.tables[-1][1]] == ['1', '2', '716828753'])

if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(' -', n)
    sys.exit(1)
print(f'ВСЕ ПРОВЕРКИ ПРОШЛИ ({TOTAL})')
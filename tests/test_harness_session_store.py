# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 14 харнеса: персистентность SessionStore.

Проверяет: round-trip истории (включая tool_calls/tool-сообщения);
битая строка — пропуск без падения; отсутствие файла; ошибка persist
(путь — каталог) — цикл жив; upsert (одна строка на чат); TTL
удаляет старые и не трогает свежие; потолок размера — срезка самых
старых до лимита + VACUUM (файл реально сжимается); маленький
потолок удаляет всё; синхронизация с ОЗУ; режим ОЗУ (path=None)
без изменений; откат при LLMError сохраняется согласованным;
delete_chat (п101) — /wipe стирает все сессии чата (ключи авторов
группы).

Запуск: python test_harness_session_store.py (cwd не важен).
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.harness import Harness, LLMError, Session, SessionStore

TMP = Path(tempfile.gettempdir()) / 'tgcli_session_unit'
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


def hist_session(*messages):
    s = Session()
    s.history = list(messages)
    return s


RICH = [
    {'role': 'user', 'content': 'привет'},
    {'role': 'assistant', 'content': None,
     'tool_calls': [{'id': 'c1', 'name': 'status', 'arguments': {}}]},
    {'role': 'tool', 'tool_call_id': 'c1', 'content': '{"ok": true}'},
    {'role': 'assistant', 'content': 'готово'},
]

# 1. Round-trip: rich-история переживает «рестарт»
p = TMP / 'roundtrip.session'
st = SessionStore(p)
st.persist('42', hist_session(*RICH))
st2 = SessionStore(p)
check('round-trip: история восстановлена дословно',
      st2.get('42').history == RICH)
check('round-trip: файл создан', p.exists())

# 2. upsert: одна строка на чат, история обновляется
st2.get('42').history = [{'role': 'user', 'content': 'ещё раз'}]
st2.persist('42', st2.get('42'))
conn = sqlite3.connect(str(p))
n = conn.execute('SELECT count(*) FROM sessions').fetchone()[0]
conn.close()
st3 = SessionStore(p)
check('upsert: одна строка на чат, история обновлена',
      n == 1 and st3.get('42').history == [{'role': 'user',
                                            'content': 'ещё раз'}])

# 3. Битая строка — пропуск, остальные загружаются
p = TMP / 'broken.session'
st = SessionStore(p)
st.persist('good', hist_session({'role': 'user', 'content': 'ок'}))
conn = sqlite3.connect(str(p))
conn.execute('INSERT INTO sessions (chat_id, history, updated_at) '
             'VALUES (?, ?, ?)', ('bad', '{не json', time.time()))
conn.execute('INSERT INTO sessions (chat_id, history, updated_at) '
             'VALUES (?, ?, ?)',
             ('badrole', json.dumps([{'role': 'хакер', 'content': 'x'}]),
              time.time()))
conn.commit()
conn.close()
st2 = SessionStore(p)
check('битая строка: пропуск,good загружен, badrole пропущен',
      'good' in st2.chats() and 'bad' not in st2.chats()
      and 'badrole' not in st2.chats())

# 4. Отсутствие файла — пустое хранилище; persist создаёт
p = TMP / 'absent.session'
st = SessionStore(p)
check('отсутствующий файл: пустое хранилище', st.chats() == {})
st.persist('1', hist_session({'role': 'user', 'content': 'т'}))
check('отсутствующий файл: persist создаёт', p.exists())

# 5. Ошибка persist (путь — каталог): исключение не наружу, цикл жив
adir = TMP / 'adir'
adir.mkdir()
st = SessionStore(str(adir))
try:
    st.persist('1', hist_session({'role': 'user', 'content': 'т'}))
    check('ошибка persist: исключение не наружу', True)
except Exception:
    check('ошибка persist: исключение не наружу', False)

# 6. TTL: старые удаляются, свежие остаются; ОЗУ синхронизирован
p = TMP / 'ttl.session'
st = SessionStore(p, retention_days=30)
st.persist('old', hist_session({'role': 'user', 'content': 'стариное'}))
st.persist('fresh', hist_session({'role': 'user', 'content': 'свежее'}))
conn = sqlite3.connect(str(p))
conn.execute('UPDATE sessions SET updated_at = ? WHERE chat_id = ?',
             (time.time() - 40 * 86400, 'old'))
conn.commit()
conn.close()
st2 = SessionStore(p, retention_days=30)
check('TTL: старая сессия удалена, свежая цела',
      'old' not in st2.chats() and 'fresh' in st2.chats())
p0 = TMP / 'ttl0.session'
st = SessionStore(p0, retention_days=0)
st.persist('old', hist_session({'role': 'user', 'content': 'стариное'}))
conn = sqlite3.connect(str(p0))
conn.execute('UPDATE sessions SET updated_at = ? WHERE chat_id = ?',
             (time.time() - 40 * 86400, 'old'))
conn.commit()
conn.close()
st3 = SessionStore(p0, retention_days=0)   # 0 — по возрасту не удалять
check('TTL=0: по возрасту не удаляем', 'old' in st3.chats())

# 7. Потолок: срезка самых старых до лимита + VACUUM
p = TMP / 'cap.session'
CAP = 120 * 1024
big = 'x' * 40000
st = SessionStore(p, max_bytes=CAP)
for cid in ('c1', 'c2', 'c3'):
    s = st.get(cid)          # реальный поток: get → мутация → persist
    s.history = [{'role': 'user', 'content': cid + big}]
    st.persist(cid, s)
check('потолок: самая старая сессия срезана', 'c1' not in st.chats())
check('потолок: свежие остались',
      'c2' in st.chats() and 'c3' in st.chats())
size = os.path.getsize(p)
check('потолок: файл уложился в лимит (VACUUM)', size <= CAP)
st2 = SessionStore(p, max_bytes=CAP)
check('потолок: после перезагрузки — те же сессии',
      set(st2.chats()) == {'c2', 'c3'})

# 8. Крошечный потолок: удаляет всё (лимит есть лимит)
p = TMP / 'tiny.session'
st = SessionStore(p, max_bytes=100)
st.persist('c1', hist_session({'role': 'user', 'content': big}))
check('маленький потолок: все сессии срезаны', st.chats() == {})

# 9. Режим ОЗУ (path=None) — как раньше
st = SessionStore()
s = st.get('1')
s.history = [{'role': 'user', 'content': 'т'}]
st.persist('1', s)
check('ОЗУ: persist — no-op, сессия живёт', st.get('1').history
      and st.chats().keys() == {'1'})

# 10. Откат при LLMError сохраняется согласованным
class BoomLLM:
    def complete(self, messages, tools=None):
        raise LLMError('boom')


p = TMP / 'rollback.session'
st = SessionStore(p)
h = Harness(BoomLLM(), sessions=st)
try:
    h.handle('1', 'привет')
    check('откат: LLMError проброшен', False)
except LLMError:
    pass
st2 = SessionStore(p)
check('откат: неотвеченное сообщение не сохранено',
      st2.get('1').history == [])


class OkLLM:
    def complete(self, messages, tools=None):
        return {'text': 'ок', 'tool_calls': [],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                          'total_tokens': 2}}


p = TMP / 'handle.session'
st = SessionStore(p)
h = Harness(OkLLM(), sessions=st)
h.handle('7', 'привет')
st2 = SessionStore(p)
hist = st2.get('7').history
check('handle: история сохранена (user+assistant)',
      len(hist) == 2 and hist[0]['role'] == 'user'
      and hist[1]['role'] == 'assistant')

# 11. delete_chat (п101, изоляция сессий в группах): /wipe стирает
# ВСЕ сессии чата — точный ключ (личный чат / старая запись) и
# составные «chat_id:author_id»; соседний чат с похожим id не тронут
p = TMP / 'deletechat.session'
st = SessionStore(p)
for k32, txt32 in (('-100', 'старая'), ('-100:42', 'админ'),
                   ('-100:777', 'член'), ('-1000', 'сосед')):
    s32 = st.get(k32)      # реальный поток: get → мутация → persist
    s32.history = [{'role': 'user', 'content': txt32}]
    st.persist(k32, s32)
n32 = st.delete_chat('-100')
check('delete_chat: удалены точный ключ и составные (счётчик)',
      n32 == 3)
check('delete_chat: соседний чат не тронут', '-1000' in st.chats())
st2 = SessionStore(p)
check('delete_chat: из файла удалены те же строки',
      set(st2.chats()) == {'-1000'})
# ОЗУ-режим: работает без файла
st_mem = SessionStore()
s_mem = st_mem.get('-5')
s_mem.history = [{'role': 'user', 'content': 'а'}]
st_mem.persist('-5', s_mem)
s_mem2 = st_mem.get('-5:1')
s_mem2.history = [{'role': 'user', 'content': 'б'}]
st_mem.persist('-5:1', s_mem2)
check('delete_chat: ОЗУ-режим — без файла', st_mem.delete_chat('-5') == 2
      and st_mem.chats() == {})

# 12. Роль round-trip (фикс 2026-12-25): роль последнего хода переживает
# «рестарт» — иначе после рестарта context_usage считал бы админ-чат по
# user-окну (потолок/промпт не совпадали с реальным ходом)
p = TMP / 'role.session'
st = SessionStore(p)
s_adm = st.get('adm')
s_adm.history = [{'role': 'user', 'content': 'привет'}]
s_adm.role = 'admin'
st.persist('adm', s_adm)
st.persist('usr', hist_session({'role': 'user', 'content': 'хай'}))
st2 = SessionStore(p)
check('роль: admin переживает рестарт', st2.get('adm').role == 'admin')
check('роль: user переживает рестарт', st2.get('usr').role == 'user')
check('роль: дефолт новой сессии — user', Session().role == 'user')

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

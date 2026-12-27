# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 15 харнеса: интеграция персистентности сессий.

Проверяет: демон создаёт файл harness.session рядом с конфигом и
сохраняет историю после сообщения; «рестарт» (новое хранилище из
того же файла) восстанавливает сессию; аудит безопасности покрывает
harness.session*; кастомный session_path (абсолютный и относительный
путь) используется демоном и накрывается аудитом.

Запуск: python test_harness_persistence.py (cwd не важен).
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

from tg_cli import agentd, security
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_persist_unit'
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


class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)

    def complete(self, messages, tools=None):
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return item


def txt(text):
    return {'text': text, 'tool_calls': [],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1,
                      'total_tokens': 2}}


def upd(uid, text):
    return {'update_id': uid, 'message': {
        'message_id': uid, 'date': 1700000000 + uid,
        'chat': {'id': 100, 'type': 'private', 'first_name': 'Юзер'},
        'from': {'id': 777, 'first_name': 'Юзер'}, 'text': text}}


def wait_for(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def make_cfg():
    p = TMP / 'cfg.json'
    p.write_text(json.dumps(
        {'token': 'x', 'owner_id': ADMIN_ID,
         'harness': {'enabled': True, 'model': 'm', 'workdir': str(TMP)}},
        ensure_ascii=False), encoding='utf-8')
    return Config(p)


# 1. Демон: сообщение → файл harness.session рядом с конфигом
cfg = make_cfg()
sess_file = TMP / 'harness.session'
d = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                       None, 'allow')
check('демон: хранилище сессий указывает на harness.session',
      d._core.harness.sessions._path == str(sess_file))
d._core.harness._llm.client = FakeLLM([txt('ок')])
threading.Thread(target=d._harness_loop, daemon=True).start()
d._process_updates([upd(1, 'первое сообщение')])
ok = wait_for(lambda: sess_file.exists())
check('демон: файл harness.session создан после сообщения', ok)
hist = d._core.harness.sessions.get(CHAT).history
check('демон: история в ОЗУ (user+assistant)',
      len(hist) == 2
      and hist[0]['content'] == '[сообщение #1] первое сообщение')

# 2. «Рестарт»: новое хранилище из того же файла восстанавливает сессию
d2 = agentd.AgentDaemon(SimpleNamespace(config=cfg, api=FakeAPI()),
                        None, 'allow')
hist2 = d2._core.harness.sessions.get(CHAT).history
check('рестарт: сессия восстановлена из файла',
      len(hist2) == 2
      and hist2[0]['content'] == '[сообщение #1] первое сообщение'
      and hist2[1]['role'] == 'assistant')

# 3. Аудит безопасности: harness.session* в чувствительных путях
SEC = TMP / 'sec'
SEC.mkdir()
sec_cfg = SEC / 'cfg.json'
sec_cfg.write_text('{}', encoding='utf-8')
sec_sess = SEC / 'harness.session'
sec_sess.write_bytes(b'x')
targets = security.sensitive_targets(SimpleNamespace(path=sec_cfg))
names = {Path(t).name for t in targets}
check('аудит: harness.session накрывается аудитом',
      'harness.session' in names and 'sec' in names)

# 4. Кастомный session_path (доработка LLM; владелец 2026-12-18:
#    оставить и довести до полноты — HARNESS.md «Где хранить»)
p4 = TMP / 'cfg_custom.json'
custom_sess = TMP / 'custom' / 'my_sessions.db'
p4.write_text(json.dumps(
    {'token': 'x', 'owner_id': ADMIN_ID,
     'harness': {'enabled': True, 'model': 'm', 'workdir': str(TMP),
                 'session_path': str(custom_sess)}},
    ensure_ascii=False), encoding='utf-8')
cfg4 = Config(p4)
d4 = agentd.AgentDaemon(SimpleNamespace(config=cfg4, api=FakeAPI()),
                        None, 'allow')
check('демон: кастомный session_path — хранилище указывает на файл',
      d4._core.harness.sessions._path == str(custom_sess))
# Относительный путь — от каталога конфига
p5 = TMP / 'cfg_rel.json'
p5.write_text(json.dumps(
    {'token': 'x', 'owner_id': ADMIN_ID,
     'harness': {'enabled': True, 'model': 'm', 'workdir': str(TMP),
                 'session_path': 'rel_dir/sess.db'}},
    ensure_ascii=False), encoding='utf-8')
d5 = agentd.AgentDaemon(SimpleNamespace(config=Config(p5), api=FakeAPI()),
                        None, 'allow')
check('демон: относительный session_path — от каталога конфига',
      d5._core.harness.sessions._path == str(TMP / 'rel_dir' / 'sess.db'))
# Аудит накрывает кастомный файл (glob по имени + sidecar'ы SQLite)
custom_sess.parent.mkdir(parents=True, exist_ok=True)
custom_sess.write_bytes(b'x')
(custom_sess.parent / 'my_sessions.db-wal').write_bytes(b'x')
targets4 = security.sensitive_targets(cfg4)
names4 = {Path(t).name for t in targets4}
check('аудит: кастомный session_path накрывается (файл + sidecar)',
      'my_sessions.db' in names4 and 'my_sessions.db-wal' in names4)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

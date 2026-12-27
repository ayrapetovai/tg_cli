# -*- coding: utf-8 -*-
"""Юнит-тесты дробления длинного ответа харнеса на части (п147).

Инцидент 2026-12-27: ответ модели 5434 символа — лимит sendMessage
Telegram 4096 (TG_TEXT_CAP); постоянное отклонение «Bad Request:
message is too long» ретраилось как сетевой сбой, ответ ушёл в
очередь отложенной отправки и получил метку error — демон «онемел»
на длинном ответе. Фикс: дробление до отправки (_split_tg_text —
границы по переносам строк, открытые теги закрываются/переоткрываются
на границе), ретрай у каждой части свой; недоставленный остаток —
отдельные записи очереди (доставленные части не дублируются).

Проверяется: сплиттер (границы строк, жёсткий разрез слишком длинной
строки, теги не рвутся, <pre>-блок самодостаточен, plain-режим) и интеграция
_send_answer (части ≤ cap, очередь остатка, короткие ответы —
прежнее поведение, пауза между частями п158 — по паузе на границу,
первая часть сразу).

Запуск: python test_harness_send_split.py (cwd не важен).
"""
import json
import re
import shutil
import sys
import tempfile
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
from tg_cli.agentd_harness import _split_tg_text
from tg_cli.agentd_util import TG_TEXT_CAP
from tg_cli.api import TelegramError
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_send_split'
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


class FailAtAPI:
    """send_message: вызовы из fail_calls бросают TelegramError (постоянный
    отказ — имитация отклонения Telegram, не сетевого сбоя)."""

    def __init__(self, fail_calls=()):
        self.fail_calls = set(fail_calls)
        self.calls = 0
        self.sent = []        # (chat, text, kwargs)

    def send_message(self, chat, text, **kw):
        self.calls += 1
        if self.calls in self.fail_calls:
            raise TelegramError(f'отклонено: вызов {self.calls}')
        self.sent.append((chat, text, kw))
        return {'message_id': self.calls, 'text': text}

    def send_chat_action(self, chat):
        return True


_cfg_n = [0]


def make_daemon(api, send_md=True):
    # каждый демон — свой подкаталог: runtime.db (очередь отложенной
    # отправки, п108.2) резолвится от пути конфига — секции не должны
    # видеть очереди/состояние других демонов (прецедент:
    # test_harness_send_retry.py)
    _cfg_n[0] += 1
    d = TMP / f'cfg{_cfg_n[0]}'
    d.mkdir(parents=True, exist_ok=True)
    p = d / 'cfg.json'
    data = {'token': 'x',
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}}
    if not send_md:
        data['send_md'] = False
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    cfg = Config(p)
    ctx = SimpleNamespace(config=cfg, api=api)
    return agentd.AgentDaemon(ctx, None, 'open')


# Независимая проверка паритета тегов в части (не из продуктового кода)
_TAG = re.compile(r'</?(?:b|i|s|code|pre|a)(?:\s[^>]*)?>')


def is_balanced(chunk):
    """Все теги части закрыты (стек пуст на конце)."""
    stack = []
    for m in _TAG.finditer(chunk):
        tok = m.group(0)
        if tok.startswith('</'):
            if not stack:
                return False
            stack.pop()
        else:
            stack.append(tok)
    return not stack


# --- A. Юнит сплиттера ---------------------------------------------------
check('split: короткий текст — одна часть (идентичность)',
      _split_tg_text('ответ') == ['ответ'])

lines = [f'строка {i}: ' + 'данные ' * 10 for i in range(60)]
text = '\n'.join(lines)                    # ~5.4К — больше TG_TEXT_CAP
chunks = _split_tg_text(text)
check('split: длинный текст — все части ≤ TG_TEXT_CAP',
      all(len(c) <= TG_TEXT_CAP for c in chunks))
check('split: длинный текст — частей ≥ 2', len(chunks) >= 2)
check('split: длинный текст — склейка восстанавливает текст',
      ''.join(chunks) == text)
check('split: границы — по переносам строк (часть не обрывается '
      'посреди строки)',
      all(c.endswith('\n') or c.split('\n')[-1] in lines
          for c in chunks[:-1]))

# Многострочный <pre>-блок (код/таблицы md_to_html) через границу части:
# закрытие/переоткрытие — каждая часть самодостаточна для парсинга
pre = ['<pre><code class="language-python">']
pre += [f'def f{i}(x): return x + {i}  # комментарий' for i in range(100)]
pre.append('</code></pre>')
text_pre = 'Вступление.\n' + '\n'.join(pre) + '\nХвост.'
chunks_pre = _split_tg_text(text_pre, cap=300)
check('split: <pre>-блок — все части с паритетом тегов',
      all(is_balanced(c) for c in chunks_pre))
check('split: <pre>-блок — все части ≤ cap',
      all(len(c) <= 300 for c in chunks_pre))
check('split: <pre>-блок — содержимое сохранено',
      'def f50(x)' in ''.join(chunks_pre))
check('split: <pre>-блок — переоткрытие с классом языка',
      any(c.startswith('<pre><code class="language-python">')
          for c in chunks_pre[1:]))

# Переворот <pre> на границе: закрытие не влезает — куски переносятся,
# часть всё равно ≤ cap и с паритетом
tight = '<pre>' + '\n'.join('y' * 90 for _ in range(50)) + '</pre>'
chunks_tight = _split_tg_text(tight, cap=100)
check('split: плотный <pre> — части ≤ cap',
      all(len(c) <= 100 for c in chunks_tight))
check('split: плотный <pre> — паритет тегов',
      all(is_balanced(c) for c in chunks_tight))

# Длинная строка без переносов (base64-подобная) — жёсткий разрез
long_line = 'x' * 9500
chunks_ll = _split_tg_text(long_line, cap=1000)
check('split: слишком длинная строка — части ≤ cap',
      all(len(c) <= 1000 for c in chunks_ll))
check('split: слишком длинная строка — склейка восстанавливает',
      ''.join(chunks_ll) == long_line)
check('split: слишком длинная строка — частей ≥ 10', len(chunks_ll) >= 10)

# Тег у места жёсткого разреза — не рвётся
tag_line = 'a' * 950 + '<b>важный тег</b>' + 'b' * 950
chunks_tag = _split_tg_text(tag_line, cap=1000)
check('split: тег не разрезан жёстким разделом',
      any('<b>важный тег</b>' in c for c in chunks_tag))
check('split: тег у разреза — части с паритетом',
      all(is_balanced(c) for c in chunks_tag))

# Plain-режим (tag_safe=False): теги — литералы, вставок нет
plain = ('<b>литерал</b>\n' + 'x' * 200 + '\n') * 25
chunks_plain = _split_tg_text(plain, tag_safe=False)
check('split: plain-режим — без теговых вставок (склейка == текст)',
      ''.join(chunks_plain) == plain)
check('split: plain-режим — части ≤ TG_TEXT_CAP',
      all(len(c) <= TG_TEXT_CAP for c in chunks_plain))

# --- B. Интеграция: _send_answer ------------------------------------------
# time.sleep — в журнал (паузы ретрая не ждём по-настоящему)
_real_sleep = time.sleep
slept = []
time.sleep = lambda s: slept.append(s)
try:
    # B1. Длинный ответ — все части доставлены
    api = FailAtAPI()
    d = make_daemon(api)
    text = '\n'.join(f'вопрос {i}: ' + 'подробности ' * 12
                     for i in range(80))          # ~10.3К — 3 части
    ok = d._send_answer('100', text)
    check('интеграция: длинный ответ — все части доставлены', ok is True)
    check('интеграция: длинный ответ — сообщений ≥ 2',
          len(api.sent) >= 2)
    check('интеграция: каждая часть ≤ TG_TEXT_CAP',
          all(len(t) <= TG_TEXT_CAP for _c, t, _k in api.sent))
    check('интеграция: склейка частей == текст',
          ''.join(t for _c, t, _k in api.sent) == text)
    check('интеграция: очередь пуста после успеха', d._run.queue == [])
    # п158: пауза на каждую границу частей (первая часть — сразу:
    # в журнале нет паузы перед ней)
    check('п158: пауза между частями — по паузе на границу',
          slept == [agentd.ANSWER_CHUNK_PAUSE] * (len(api.sent) - 1))

    # B2. Вторая часть отклонена — остаток в очереди (без дублей)
    api = FailAtAPI(fail_calls={2, 3, 4})
    d = make_daemon(api)
    ok = d._send_answer('100', text)
    expected = _split_tg_text(text)
    check('интеграция: сбой части — False', ok is False)
    check('интеграция: доставлена только первая часть',
          len(api.sent) == 1)
    check('интеграция: остаток — по записи на недоставленную часть',
          len(d._run.queue) == len(expected) - 1)
    rec = d._run.queue[0]
    check('интеграция: запись очереди — текст второй части',
          rec['text'] == expected[1])
    check('интеграция: запись очереди — поля (tries=2, parse_mode)',
          rec['chat'] == '100' and rec['tries'] == 2
          and rec['kwargs'] == {'parse_mode': 'HTML'}
          and rec['send_at'] > time.time())

    # B3. Транзиентный сбой первой части — ретрай доставляет всё
    slept.clear()
    api = FailAtAPI(fail_calls={1})
    d = make_daemon(api)
    ok = d._send_answer('100', text)
    check('интеграция: транзиентный сбой — ретрай, все части доставлены',
          ok is True and len(api.sent) >= 2)
    # п158: пауза ретрая + пауза на каждую границу частей
    check('интеграция: транзиентный сбой — пауза ретрая и паузы частей',
          slept == ([agentd.HARNESS_SEND_RETRY_DELAY]
                    + [agentd.ANSWER_CHUNK_PAUSE] * (len(api.sent) - 1)))

    # B4. Короткий ответ — прежнее поведение (одно сообщение/запись)
    slept.clear()
    api = FailAtAPI(fail_calls={1, 2, 3})
    d = make_daemon(api)
    ok = d._send_answer('100', 'короткий ответ')
    check('интеграция: короткий ответ — попытки исчерпаны, одна запись',
          ok is False and api.calls == agentd.HARNESS_SEND_RETRIES
          and len(d._run.queue) == 1
          and d._run.queue[0]['text'] == 'короткий ответ')
    # п158: одна часть — паузы между частями нет (на месте паузы
    # ретрая с backoff: 5, 10)
    check('п158: одна часть — паузы между частями нет',
          slept == [agentd.HARNESS_SEND_RETRY_DELAY,
                    agentd.HARNESS_SEND_RETRY_DELAY * 2])
finally:
    time.sleep = _real_sleep

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
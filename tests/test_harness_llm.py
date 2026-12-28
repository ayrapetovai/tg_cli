# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 2 харнеса: клиент LLM (tg_cli.harness_llm.LLMClient).

Два слоя проверки:
  1. Контракт нормализации на сценарном транспорте: текст, tool_calls
     (валидный и кривой JSON в arguments), content-список, пустой
     текст, ошибка провайдера в 200, пустые choices, мусор, usage;
     поле payload температуры (п57); timings — числовое подмножество
     для окна скоростей (п161).
  2. Реальный путь urllib на локальном HTTP-сервере-заглушке:
     200 (полный цикл complete + URL/auth/тело запроса), 401 (ключ
     отклонён), 500 (сообщение провайдера), не-JSON, таймаут.
  3. Ретраи провайдера (п53 ч.1): транзиентный сбой (429/5xx/сеть/
     таймаут) повторяется с backoff до трёх попыток; Retry-After
     уважается; /stop прерывает паузу; 4xx/кривой ответ — без повтора.

Запуск: python test_harness_llm.py (cwd не важен).
"""
import http.server
import json
import socket
import os
import sys
import threading
import time
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# клиент LLM переехал в harness_llm (п82.2): мишени патчей констант
# ретраев — там; из harness имена работают через реэкспорт
import tg_cli.harness_llm as llm_mod
from tg_cli.harness import (ClientOpts, LLMClient, LLMError, LLMAbort,
                            TurnInterrupted)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


def scripted(resp=None, exc=None):
    """Транспорт-заглушка: отдать заготовленный ответ или бросить."""
    def t(url, payload, timeout):
        if exc is not None:
            raise exc
        return resp
    return t


MSG = lambda **kw: {'choices': [{'message': kw}]}  # noqa: E731

# --- 1. Контракт нормализации (сценарный транспорт) --------------------------

# 1a. Текстовый ответ
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'привет'}}],
     'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
               'total_tokens': 15}})))
r = c.complete([{'role': 'user', 'content': 'hi'}])
check('текст: text нормализован', r['text'] == 'привет')
check('текст: tool_calls пуст', r['tool_calls'] == [])
check('текст: usage разобран',
      r['usage'] == {'prompt_tokens': 10, 'completion_tokens': 5,
                     'total_tokens': 15, 'cached_tokens': 0})

# 1b. tool_calls: валидный JSON-строка аргументов -> dict
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {
        'content': None,
        'tool_calls': [{'id': 'call_1',
                        'function': {'name': 'send',
                                     'arguments': '{"chat": 1, "text": "привет"}'}}],
    }}]})))
r = c.complete([{'role': 'user', 'content': 'hi'}])
check('tool_calls: текст None при вызове инструмента', r['text'] is None)
check('tool_calls: id/name разобраны',
      r['tool_calls'][0]['id'] == 'call_1'
      and r['tool_calls'][0]['name'] == 'send')
check('tool_calls: arguments — dict',
      r['tool_calls'][0]['arguments'] == {'chat': 1, 'text': 'привет'})

# 1c. tool_calls: кривой JSON в arguments — остаётся строкой
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {
        'tool_calls': [{'id': 'c', 'function': {'name': 'f',
                                                'arguments': '{сломалось'}}]}}]})))
r = c.complete([])
check('tool_calls: кривой JSON — строка сохранена',
      r['tool_calls'][0]['arguments'] == '{сломалось')

# 1d. content — список частей (некоторые провайдеры)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': [{'text': 'раз '},
                                          {'text': 'два'}]}}]})))
r = c.complete([])
check('content-список: части склеены', r['text'] == 'раз два')

# 1e. Пустой/отсутствующий контент (tool-call без текста) — None
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    MSG(content='   '))))
check('пустой текст: None', c.complete([])['text'] is None)

# 1f. Ошибка провайдера в ответе 200
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'error': {'message': 'moderation blocked'}})))
try:
    c.complete([])
    check('ошибка в 200: LLMError', False)
except LLMError as e:
    check('ошибка в 200: LLMError с сообщением',
          'moderation blocked' in str(e))

# 1g. Пустые choices / не-dict / мусор в usage
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted({'choices': []})))
try:
    c.complete([])
    check('пустые choices: LLMError', False)
except LLMError:
    check('пустые choices: LLMError', True)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted('мусор')))
try:
    c.complete([])
    check('ответ-мусор: LLMError', False)
except LLMError:
    check('ответ-мусор: LLMError', True)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 'много', 'total_tokens': None}})))
r = c.complete([])
check('usage-мусор: нули', r['usage']['prompt_tokens'] == 0
      and r['usage']['total_tokens'] == 0
      and r['usage']['cached_tokens'] == 0)

# 1g-б. Кэш-чтения промпта (п71): формат нашего сервера
# (prompt_tokens_details.cached_tokens), фолбэк на верхний уровень,
# отсутствие — ноль, зажим не больше prompt_tokens
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 100, 'completion_tokens': 5,
               'total_tokens': 105,
               'prompt_tokens_details': {'cached_tokens': 90}}})))
r = c.complete([])
check('кэш: prompt_tokens_details разобран',
      r['usage']['cached_tokens'] == 90)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 50, 'completion_tokens': 2,
               'total_tokens': 52, 'cached_tokens': 40}})))
r = c.complete([])
check('кэш: фолбэк на верхний уровень',
      r['usage']['cached_tokens'] == 40)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 30, 'completion_tokens': 3,
               'total_tokens': 33}})))
r = c.complete([])
check('кэш: нет поля — ноль', r['usage']['cached_tokens'] == 0)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 20, 'completion_tokens': 1,
               'total_tokens': 21,
               'prompt_tokens_details': {'cached_tokens': 999}}})))
r = c.complete([])
check('кэш: зажим не больше prompt_tokens',
      r['usage']['cached_tokens'] == 20)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 20, 'completion_tokens': 1,
               'total_tokens': 21,
               'prompt_tokens_details': 'мусор'}})))
r = c.complete([])
check('кэш: мусор в details — ноль',
      r['usage']['cached_tokens'] == 0)

# 1h. Транспорт бросает не-LLMError — обёртка в LLMError (демон жив)
c = LLMClient('http://x/v1', 'k', 'm',
              opts=ClientOpts(transport=scripted(exc=RuntimeError('внезапное'))))
try:
    c.complete([])
    check('сбой транспорта: обёртка LLMError', False)
except LLMError as e:
    check('сбой транспорта: обёртка LLMError', 'внезапное' in str(e))

# 1i. Температура (п57): поле payload — только если задана
seen_payloads = []


def capture_transport(url, payload, timeout):
    seen_payloads.append(payload)
    return MSG(content='ok')


c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=capture_transport,
              temperature=0.5))
c.complete([{'role': 'user', 'content': 'hi'}])
check('п57: температура задана — поле в payload',
      seen_payloads[-1].get('temperature') == 0.5)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=capture_transport))
c.complete([{'role': 'user', 'content': 'hi'}])
check('п57: температура не задана — поля в payload нет',
      'temperature' not in seen_payloads[-1])

# 1j. п161: timings провайдера — числовое подмножество для усреднения
# скоростей; блока нет/мусор/нет полей скоростей — None (другие
# провайдеры timings не шлют)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'timings': {'prompt_n': 100, 'prompt_ms': 250.0,
                 'predicted_n': 20, 'predicted_ms': 400.0,
                 'prompt_per_second': 400.0, 'cache_n': 50}})))
r = c.complete([])
check('п161: timings — числовое подмножество',
      r['timings'] == {'prompt_n': 100, 'prompt_ms': 250.0,
                       'predicted_n': 20, 'predicted_ms': 400.0})
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    MSG(content='x'))))
check('п161: блока timings нет — None',
      c.complete([])['timings'] is None)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}], 'timings': 'мусор'})))
check('п161: timings — мусор, None',
      c.complete([])['timings'] is None)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'timings': {'cache_n': 5, 'read_ms': 10.0}})))
check('п161: timings без полей скоростей — None',
      c.complete([])['timings'] is None)

# 1j. Уровень усилия размышлений (п111): поле payload — только когда
#     effort передан (значение вычисляет харнес: лишь ходы админа)
c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=capture_transport))
c.complete([{'role': 'user', 'content': 'hi'}], effort='high')
check('п111: effort передан — поле reasoning_effort в payload',
      seen_payloads[-1].get('reasoning_effort') == 'high')
c.complete([{'role': 'user', 'content': 'hi'}])
check('п111: effort не передан — поля reasoning_effort в payload нет',
      'reasoning_effort' not in seen_payloads[-1])

# --- 2. Реальный путь urllib: локальный сервер-заглушка ----------------------

STATE = {'mode': 'ok', 'seen': []}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n)
        STATE['seen'].append({'path': self.path,
                              'auth': self.headers.get('Authorization'),
                              'body': json.loads(raw.decode('utf-8'))})
        mode = STATE['mode']
        if mode == 'slow':
            time.sleep(1.5)
        if mode == '401':
            return self._send(401, {'error': {'message': 'Invalid key'}})
        if mode == '500':
            return self._send(500, {'error': {'message': 'boom'}})
        if mode == '503once':
            # п53 ч.1: первый запрос — транзиентный 503, дальше успех
            STATE['n503'] = STATE.get('n503', 0) + 1
            if STATE['n503'] == 1:
                return self._send(503, {'error': {'message': 'boom'}})
        if mode == 'notjson':
            self.send_response(200)
            self.send_header('Content-Length', '6')
            self.end_headers()
            self.wfile.write(b'<html>')
            return
        self._send(200, {'choices': [{'message': {'content': 'ok-server'}}],
                         'usage': {'prompt_tokens': 1,
                                   'completion_tokens': 2,
                                   'total_tokens': 3}})


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f'http://127.0.0.1:{PORT}/v1'

try:
    # п53 ч.1: ретраи включены — в тестах не ждём реальный backoff
    # (секция 3 проверяет его план и Retry-After отдельно)
    ORIG_DELAYS = llm_mod.RETRY_DELAYS
    llm_mod.RETRY_DELAYS = (0.01, 0.01)

    # 2a. Полный цикл: URL, auth, тело запроса, нормализация ответа
    c = LLMClient(BASE, 'sk-test', 'test-model')
    r = c.complete([{'role': 'user', 'content': 'hi'}],
                   tools=[{'type': 'function', 'function': {'name': 'send'}}])
    check('сервер 200: текст дошёл', r['text'] == 'ok-server')
    seen = STATE['seen'][-1]
    check('сервер: путь /v1/chat/completions',
          seen['path'] == '/v1/chat/completions')
    check('сервер: Authorization Bearer', seen['auth'] == 'Bearer sk-test')
    check('сервер: модель и инструменты в теле',
          seen['body']['model'] == 'test-model'
          and seen['body']['tools'][0]['function']['name'] == 'send')

    # 2b. 401 — ключ отклонён; п53 ч.1: 4xx без ретрая — один вызов
    STATE['mode'] = '401'
    seen_before = len(STATE['seen'])
    try:
        LLMClient(BASE, 'bad-key', 'm').complete([])
        check('401: LLMError', False)
    except LLMError as e:
        check('401: код и подсказка', '401' in str(e)
              and 'ключ отклонён' in str(e))
    check('401: без ретрая — один запрос',
          len(STATE['seen']) - seen_before == 1)

    # 2c. 500 — сообщение провайдера в ошибке; п53 ч.1: 5xx —
    # транзиентный сбой, ретраим (RETRY_ATTEMPTS попыток), финальная
    # ошибка честная как раньше
    STATE['mode'] = '500'
    seen_before = len(STATE['seen'])
    try:
        LLMClient(BASE, 'k', 'm').complete([])
        check('500: LLMError', False)
    except LLMError as e:
        check('500: код и сообщение провайдера',
              '500' in str(e) and 'boom' in str(e))
    check('500: ретраи — попыток ровно RETRY_ATTEMPTS',
          len(STATE['seen']) - seen_before == llm_mod.RETRY_ATTEMPTS)

    # 2d. Не-JSON в ответе
    STATE['mode'] = 'notjson'
    try:
        LLMClient(BASE, 'k', 'm').complete([])
        check('не-JSON: LLMError', False)
    except LLMError as e:
        check('не-JSON: понятная ошибка', 'не JSON' in str(e))

    # 2e. Таймаут: сервер молвит 1.5 c, клиент ждёт 0.3 c; п53 ч.1:
    # таймаут — транзиентный сбой, три попытки
    STATE['mode'] = 'slow'
    seen_before = len(STATE['seen'])
    t0 = time.time()
    try:
        LLMClient(BASE, 'k', 'm', opts=ClientOpts(timeout=0.3)).complete([])
        check('таймаут: LLMError', False)
    except LLMError as e:
        check('таймаут: понятная ошибка', 'таймаут' in str(e))
    check('таймаут: ретраи — три попытки',
          len(STATE['seen']) - seen_before == llm_mod.RETRY_ATTEMPTS)
    check('таймаут: не висит вечно (< 3 c с ретраями)',
          time.time() - t0 < 3.0)

    # 2f. п53 ч.1: реальный путь — 503 однажды (транзиентный), затем
    # успех: ретрай дошёл до второго запроса
    STATE['mode'] = '503once'
    STATE['n503'] = 0
    seen_before = len(STATE['seen'])
    r = LLMClient(BASE, 'k', 'm').complete([])
    check('503→200: ретрай дошёл до успеха', r['text'] == 'ok-server')
    check('503→200: сервер получил два запроса',
          STATE['n503'] == 2 and len(STATE['seen']) - seen_before == 2)
finally:
    llm_mod.RETRY_DELAYS = ORIG_DELAYS
    srv.shutdown()
    srv.server_close()

# --- 3. Ретраи транзиентного сбоя провайдера (п53 ч.1) -----------------------

# Сценарный транспорт: ретраи без реальных пауз (план backoff и
# Retry-After проверяются точечно ниже)
ORIG_DELAYS33 = llm_mod.RETRY_DELAYS
llm_mod.RETRY_DELAYS = (0.01, 0.01)
try:
    # 3a. Транзиентный сбой (сеть) — повтор успешен
    calls33 = []

    def flaky33(url, payload, timeout):
        calls33.append(1)
        if len(calls33) == 1:
            raise LLMError('сбой соединения: временный', retryable=True)
        return MSG(content='после ретрая')

    c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=flaky33))
    r = c.complete([])
    check('3a. ретрай: успех на 2-й попытке',
          r['text'] == 'после ретрая' and len(calls33) == 2)

    # 3b. Исчерпание попыток — финальная ошибка честная, как без
    # ретраев; вызовов ровно RETRY_ATTEMPTS
    calls33b = []

    def dead33(url, payload, timeout):
        calls33b.append(1)
        raise LLMError('HTTP 503 (провайдер временно недоступен)',
                       status=503, retryable=True)

    c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=dead33))
    try:
        c.complete([])
        check('3b. исчерпание: LLMError', False)
    except LLMError as e:
        check('3b. исчерпание: финальная ошибка — та же, что без ретраев',
              '503' in str(e))
    check('3b. исчерпание: попыток ровно RETRY_ATTEMPTS',
          len(calls33b) == llm_mod.RETRY_ATTEMPTS)

    # 3c. Нетранзиентный (401) — без ретрая
    calls33c = []

    def auth33(url, payload, timeout):
        calls33c.append(1)
        raise LLMError('HTTP 401 (ключ отклонён провайдером)',
                       status=401, retryable=False)

    c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=auth33))
    try:
        c.complete([])
        check('3c. 401: LLMError', False)
    except LLMError:
        check('3c. 401: без ретрая — один вызов', len(calls33c) == 1)

    # 3d. Жёсткое прерывание (п50) — насквозь, без ретрая
    calls33d = []

    def stop33(url, payload, timeout):
        calls33d.append(1)
        raise TurnInterrupted('llm')

    c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=stop33))
    try:
        c.complete([])
        check('3d. прерывание: пройдёт насквозь', False)
    except TurnInterrupted:
        check('3d. прерывание: насквозь, без ретрая',
              len(calls33d) == 1)

    # 3e. Транспорт бросил не-LLMError — обёртка, без ретрая
    calls33e = []

    def weird33(url, payload, timeout):
        calls33e.append(1)
        raise RuntimeError('внезапное')

    c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=weird33))
    try:
        c.complete([])
        check('3e. не-LLMError: обёртка', False)
    except LLMError as e:
        check('3e. не-LLMError: обёртка в LLMError, один вызов',
              'внезапное' in str(e) and len(calls33e) == 1)

    # 3f. Retry-After уважается вместо плана backoff: провайдер просит
    # 0 секунд — не ждём 2/6 из плана (план заведомо огромен)
    calls33f = []

    def ra33(url, payload, timeout):
        calls33f.append(1)
        if len(calls33f) == 1:
            raise LLMError('HTTP 429 (лимит запросов провайдера)',
                           status=429, retry_after=0.0, retryable=True)
        return MSG(content='ok')

    llm_mod.RETRY_DELAYS = (99.0, 99.0)
    t0 = time.time()
    c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=ra33))
    r = c.complete([])
    check('3f. Retry-After уважается (план backoff не сработал)',
          r['text'] == 'ok' and time.time() - t0 < 5.0)
    llm_mod.RETRY_DELAYS = (0.01, 0.01)

    # 3g. /stop в паузе между попытками — жёсткое прерывание (п50):
    # ход не ждёт свой backoff
    ab33 = LLMAbort()

    def flaky_stop33(url, payload, timeout):
        ab33.fire()   # /stop успел прилететь до паузы
        raise LLMError('сбой соединения: временный', retryable=True)

    c = LLMClient('http://x/v1', 'k', 'm', opts=ClientOpts(transport=flaky_stop33,
                  abort=ab33))
    try:
        c.complete([])
        check('3g. /stop в паузе: TurnInterrupted', False)
    except TurnInterrupted as e:
        check('3g. /stop в паузе: TurnInterrupted(phase=llm)',
              e.phase == 'llm')

    # 3h. Retry-After из заголовка: секунды — числа, дата/мусор/
    # отсутствие — None (ретрай по плану backoff)
    check('3h. Retry-After: секунды разобраны',
          llm_mod._retry_after_seconds('5') == 5.0
          and llm_mod._retry_after_seconds('0.5') == 0.5
          and llm_mod._retry_after_seconds(' 7 ') == 7.0)
    check('3h. Retry-After: дата/мусор/нет — None',
          llm_mod._retry_after_seconds(
              'Wed, 21 Oct 2026 07:28:00 GMT') is None
          and llm_mod._retry_after_seconds('много') is None
          and llm_mod._retry_after_seconds(None) is None)

    # 3i. Retry-After с потолком: провайдер просит минуту — ждём не
    # больше RETRY_AFTER_MAX (минуты не вешают ход)
    c33i = LLMClient('http://x/v1', 'k', 'm')
    check('3i. Retry-After: зажим RETRY_AFTER_MAX',
          c33i._retry_delay(LLMError('x', retry_after=999.0), 0)
          == llm_mod.RETRY_AFTER_MAX)
finally:
    llm_mod.RETRY_DELAYS = ORIG_DELAYS33

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

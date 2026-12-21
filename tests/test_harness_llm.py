# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 2 харнеса: клиент LLM (tg_cli.harness.LLMClient).

Два слоя проверки:
  1. Контракт нормализации на сценарном транспорте: текст, tool_calls
     (валидный и кривой JSON в arguments), content-список, пустой
     текст, ошибка провайдера в 200, пустые choices, мусор, usage;
     поле payload температуры (п57).
  2. Реальный путь urllib на локальном HTTP-сервере-заглушке:
     200 (полный цикл complete + URL/auth/тело запроса), 401 (ключ
     отклонён), 500 (сообщение провайдера), не-JSON, таймаут.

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

from tg_cli.harness import LLMClient, LLMError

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
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': 'привет'}}],
     'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
               'total_tokens': 15}}))
r = c.complete([{'role': 'user', 'content': 'hi'}])
check('текст: text нормализован', r['text'] == 'привет')
check('текст: tool_calls пуст', r['tool_calls'] == [])
check('текст: usage разобран',
      r['usage'] == {'prompt_tokens': 10, 'completion_tokens': 5,
                     'total_tokens': 15, 'cached_tokens': 0})

# 1b. tool_calls: валидный JSON-строка аргументов -> dict
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {
        'content': None,
        'tool_calls': [{'id': 'call_1',
                        'function': {'name': 'send',
                                     'arguments': '{"chat": 1, "text": "привет"}'}}],
    }}]}))
r = c.complete([{'role': 'user', 'content': 'hi'}])
check('tool_calls: текст None при вызове инструмента', r['text'] is None)
check('tool_calls: id/name разобраны',
      r['tool_calls'][0]['id'] == 'call_1'
      and r['tool_calls'][0]['name'] == 'send')
check('tool_calls: arguments — dict',
      r['tool_calls'][0]['arguments'] == {'chat': 1, 'text': 'привет'})

# 1c. tool_calls: кривой JSON в arguments — остаётся строкой
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {
        'tool_calls': [{'id': 'c', 'function': {'name': 'f',
                                                'arguments': '{сломалось'}}]}}]}))
r = c.complete([])
check('tool_calls: кривой JSON — строка сохранена',
      r['tool_calls'][0]['arguments'] == '{сломалось')

# 1d. content — список частей (некоторые провайдеры)
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': [{'text': 'раз '},
                                          {'text': 'два'}]}}]}))
r = c.complete([])
check('content-список: части склеены', r['text'] == 'раз два')

# 1e. Пустой/отсутствующий контент (tool-call без текста) — None
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    MSG(content='   ')))
check('пустой текст: None', c.complete([])['text'] is None)

# 1f. Ошибка провайдера в ответе 200
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'error': {'message': 'moderation blocked'}}))
try:
    c.complete([])
    check('ошибка в 200: LLMError', False)
except LLMError as e:
    check('ошибка в 200: LLMError с сообщением',
          'moderation blocked' in str(e))

# 1g. Пустые choices / не-dict / мусор в usage
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted({'choices': []}))
try:
    c.complete([])
    check('пустые choices: LLMError', False)
except LLMError:
    check('пустые choices: LLMError', True)
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted('мусор'))
try:
    c.complete([])
    check('ответ-мусор: LLMError', False)
except LLMError:
    check('ответ-мусор: LLMError', True)
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 'много', 'total_tokens': None}}))
r = c.complete([])
check('usage-мусор: нули', r['usage']['prompt_tokens'] == 0
      and r['usage']['total_tokens'] == 0
      and r['usage']['cached_tokens'] == 0)

# 1g-б. Кэш-чтения промпта (п71): формат нашего сервера
# (prompt_tokens_details.cached_tokens), фолбэк на верхний уровень,
# отсутствие — ноль, зажим не больше prompt_tokens
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 100, 'completion_tokens': 5,
               'total_tokens': 105,
               'prompt_tokens_details': {'cached_tokens': 90}}}))
r = c.complete([])
check('кэш: prompt_tokens_details разобран',
      r['usage']['cached_tokens'] == 90)
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 50, 'completion_tokens': 2,
               'total_tokens': 52, 'cached_tokens': 40}}))
r = c.complete([])
check('кэш: фолбэк на верхний уровень',
      r['usage']['cached_tokens'] == 40)
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 30, 'completion_tokens': 3,
               'total_tokens': 33}}))
r = c.complete([])
check('кэш: нет поля — ноль', r['usage']['cached_tokens'] == 0)
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 20, 'completion_tokens': 1,
               'total_tokens': 21,
               'prompt_tokens_details': {'cached_tokens': 999}}}))
r = c.complete([])
check('кэш: зажим не больше prompt_tokens',
      r['usage']['cached_tokens'] == 20)
c = LLMClient('http://x/v1', 'k', 'm', transport=scripted(
    {'choices': [{'message': {'content': 'x'}}],
     'usage': {'prompt_tokens': 20, 'completion_tokens': 1,
               'total_tokens': 21,
               'prompt_tokens_details': 'мусор'}}))
r = c.complete([])
check('кэш: мусор в details — ноль',
      r['usage']['cached_tokens'] == 0)

# 1h. Транспорт бросает не-LLMError — обёртка в LLMError (демон жив)
c = LLMClient('http://x/v1', 'k', 'm',
              transport=scripted(exc=RuntimeError('внезапное')))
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


c = LLMClient('http://x/v1', 'k', 'm', transport=capture_transport,
              temperature=0.5)
c.complete([{'role': 'user', 'content': 'hi'}])
check('п57: температура задана — поле в payload',
      seen_payloads[-1].get('temperature') == 0.5)
c = LLMClient('http://x/v1', 'k', 'm', transport=capture_transport)
c.complete([{'role': 'user', 'content': 'hi'}])
check('п57: температура не задана — поля в payload нет',
      'temperature' not in seen_payloads[-1])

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

    # 2b. 401 — ключ отклонён
    STATE['mode'] = '401'
    try:
        LLMClient(BASE, 'bad-key', 'm').complete([])
        check('401: LLMError', False)
    except LLMError as e:
        check('401: код и подсказка', '401' in str(e)
              and 'ключ отклонён' in str(e))

    # 2c. 500 — сообщение провайдера в ошибке
    STATE['mode'] = '500'
    try:
        LLMClient(BASE, 'k', 'm').complete([])
        check('500: LLMError', False)
    except LLMError as e:
        check('500: код и сообщение провайдера',
              '500' in str(e) and 'boom' in str(e))

    # 2d. Не-JSON в ответе
    STATE['mode'] = 'notjson'
    try:
        LLMClient(BASE, 'k', 'm').complete([])
        check('не-JSON: LLMError', False)
    except LLMError as e:
        check('не-JSON: понятная ошибка', 'не JSON' in str(e))

    # 2e. Таймаут: сервер молвит 1.5 c, клиент ждёт 0.3 c
    STATE['mode'] = 'slow'
    t0 = time.time()
    try:
        LLMClient(BASE, 'k', 'm', timeout=0.3).complete([])
        check('таймаут: LLMError', False)
    except LLMError as e:
        check('таймаут: понятная ошибка', 'таймаут' in str(e))
    check('таймаут: не висит вечно (< 2 c)', time.time() - t0 < 2.0)
finally:
    srv.shutdown()
    srv.server_close()

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

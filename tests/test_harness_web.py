# -*- coding: utf-8 -*-
"""Юнит-тесты веб-инструментов (п48 PROPOSALS.md): harness_tools.
web_fetch / web_search / web_execute, WebSearchBudget, свойства
Config, диспетчер _harness_tool демона. Сеть застаблена
(urllib.request.urlopen) — настоящих запросов нет. Проверяет:
HTML→текст, усечение, фильтр схем, типы контента, адаптер Tavily
(keyless/Bearer-заголовки, нормализация, ошибки), реестр
провайдеров, дневной потолок, диспетч, аудит client.log."""
import io
import json
import logging
import shutil
import sys
import tempfile
import unittest.mock
import urllib.error
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd, harness_tools
from tg_cli.commands import CommandError
from tg_cli.config import Config
from tg_cli.harness import WebSearchBudget
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_web_test'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)


class FakeResp:
    """Фейковый ответ urlopen: тело + Content-Type."""

    def __init__(self, body, ctype='text/html; charset=utf-8'):
        self._body = body if isinstance(body, bytes) else body.encode('utf-8')
        self.headers = {'Content-Type': ctype}

    def read(self, n=-1):
        return self._body[:n] if n and n > 0 else self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


CAPTURED = []


def with_net(resp=None, exc=None):
    """Патч urllib.request.urlopen: запрос записывается, возвращается
    resp или поднимается exc."""
    CAPTURED.clear()

    def fake(req, timeout=None):
        CAPTURED.append(req)
        if exc is not None:
            raise exc
        return resp

    return unittest.mock.patch('urllib.request.urlopen', fake)


# 1. HTML → текст: теги сняты, script/style вырезаны, сущности раскрыты
html = ('<html><head><title>Тест</title>'
        '<style>.x{color:red}</style>'
        '<script>var s = 1; alert("hack");</script></head>'
        '<body><h1>Заголовок</h1><p>Первый &amp; абзац</p>'
        '<div>Второй<div>Третий</div></div></body></html>')
p = harness_tools._HtmlToText()
p.feed(html)
p.close()
text = p.text()
assert 'Заголовок' in text and 'Первый & абзац' in text, text
assert 'var s' not in text and 'alert' not in text, text   # script дословно
assert 'color:red' not in text, text                       # style вырезан
assert '<p>' not in text and '</div>' not in text, text
assert 'Второй' in text and 'Третий' in text, text
print('1. HTML→текст OK: теги сняты, script/style вырезаны дословно,'
      ' сущности раскрыты')

# 2. web_fetch: успех — HTML, усечение, text/plain и json, User-Agent
html = ('<html><body><script>bad()</script><p>'
        + 'x' * 500 + '</p></body></html>')
with with_net(resp=FakeResp(html)):
    out = harness_tools.web_fetch({'url': 'https://example.com'},
                                  fetch_max_chars=100)
assert 'bad()' not in out, out
assert out.startswith('x' * 100) and 'truncated' in out, out
with with_net(resp=FakeResp('простой текст', ctype='text/plain')):
    out = harness_tools.web_fetch({'url': 'https://example.com/t.txt'})
assert out == 'простой текст', out
with with_net(resp=FakeResp('{"a": 1}', ctype='application/json')):
    out = harness_tools.web_fetch({'url': 'https://example.com/api'})
assert out == '{"a": 1}', out
# urllib капитализирует имена заголовков ('User-agent') — HTTP не
# чувствителен к регистру
assert CAPTURED[-1].get_header('User-agent'), 'User-Agent не отправлен'
print('2. web_fetch OK: HTML→текст, усечение с пометкой, text/plain'
      ' и json как есть, User-Agent есть')

# 3. web_fetch: ошибки — схемы, без url, бинарь, HTTP 404, сеть, пусто
for bad_url in ('file:///c:/windows/win.ini', 'ftp://example.com',
                'javascript:alert(1)'):
    try:
        harness_tools.web_fetch({'url': bad_url})
        raise AssertionError(f'схема прошла: {bad_url}')
    except harness_tools.ToolError:
        pass
try:
    harness_tools.web_fetch({})
    raise AssertionError('пустой url прошёл')
except harness_tools.ToolError:
    pass
with with_net(resp=FakeResp(b'\x89PNG', ctype='image/png')):
    try:
        harness_tools.web_fetch({'url': 'https://example.com/i.png'})
        raise AssertionError('бинарный контент прошёл')
    except harness_tools.ToolError as e:
        assert 'не текстовый' in str(e), e
err404 = urllib.error.HTTPError('https://example.com', 404, 'Not Found',
                                {}, io.BytesIO(b'no page'))
with with_net(exc=err404):
    try:
        harness_tools.web_fetch({'url': 'https://example.com'})
        raise AssertionError('HTTP 404 прошёл')
    except harness_tools.ToolError as e:
        assert '404' in str(e), e
with with_net(exc=urllib.error.URLError('connection refused')):
    try:
        harness_tools.web_fetch({'url': 'https://example.com'})
        raise AssertionError('сетевая ошибка прошла')
    except harness_tools.ToolError as e:
        assert 'сетевая ошибка' in str(e), e
with with_net(resp=FakeResp('<html><body></body></html>')):
    out = harness_tools.web_fetch({'url': 'https://example.com'})
assert 'пуста' in out, out
print('3. web_fetch OK: фильтр схем (file/ftp/js), без url — ошибка,'
      ' бинарь отклонён, HTTP 404, сетевая ошибка, пустая страница')

# 4. web_search: keyless (без ключа), нормализация, усечение snippet
tavily_body = json.dumps({'query': 'asyncio', 'results': [
    {'title': 'Про asyncio', 'url': 'https://docs.example/asyncio',
     'content': 'asyncio.run', 'score': 0.9},
    {'title': 'Второй', 'url': 'https://docs.example/2',
     'content': 'z' * 800},
]}).encode('utf-8')
with with_net(resp=FakeResp(tavily_body, ctype='application/json')):
    out = harness_tools.web_search({'query': 'asyncio'})
data = json.loads(out)
assert data['query'] == 'asyncio' and data['provider'] == 'tavily'
assert data['count'] == 2, data
assert data['results'][0] == {'title': 'Про asyncio',
                              'url': 'https://docs.example/asyncio',
                              'snippet': 'asyncio.run'}, data
assert len(data['results'][1]['snippet']) == \
    harness_tools.WEB_SEARCH_SNIPPET_LIMIT, data
req = CAPTURED[-1]
assert req.get_header('X-tavily-access-mode') == 'keyless', req.headers
assert req.get_header('Authorization') is None, req.headers
assert req.full_url == harness_tools.WEB_SEARCH_URL
body = json.loads(req.data.decode('utf-8'))
assert body == {'query': 'asyncio', 'max_results': 5}, body
print('4. web_search OK: keyless-заголовок без ключа (Bearer нет),'
      ' нормализация {title,url,snippet}, snippet тронут, дефолт 5')

# 5. web_search: с ключом — Bearer, keyless-заголовок не ставится
with with_net(resp=FakeResp(tavily_body, ctype='application/json')):
    harness_tools.web_search({'query': 'q'}, api_key='tvly-TEST')
req = CAPTURED[-1]
assert req.get_header('Authorization') == 'Bearer tvly-TEST', req.headers
assert req.get_header('X-tavily-access-mode') is None, req.headers
print('5. web_search OK: с ключом — Authorization Bearer,'
      ' keyless-заголовок не отправляется')

# 6. web_search: ошибки — 429 с телом, не-JSON, провайдер, запрос, лимит
err429 = urllib.error.HTTPError(
    harness_tools.WEB_SEARCH_URL, 429, 'Too Many Requests', {},
    io.BytesIO(b'rate limit exceeded'))
with with_net(exc=err429):
    try:
        harness_tools.web_search({'query': 'q'})
        raise AssertionError('429 прошёл')
    except harness_tools.ToolError as e:
        assert '429' in str(e) and 'rate limit' in str(e), e
with with_net(resp=FakeResp('not json', ctype='text/html')):
    try:
        harness_tools.web_search({'query': 'q'})
        raise AssertionError('не-JSON прошёл')
    except harness_tools.ToolError as e:
        assert 'JSON' in str(e), e
try:
    harness_tools.web_search({'query': 'q'}, provider='exa')
    raise AssertionError('неизвестный провайдер прошёл')
except harness_tools.ToolError as e:
    assert 'tavily' in str(e), e
try:
    harness_tools.web_search({})
    raise AssertionError('пустой запрос прошёл')
except harness_tools.ToolError:
    pass
try:
    harness_tools.web_search({'query': 'q', 'max_results': 0})
    raise AssertionError('max_results=0 прошёл')
except harness_tools.ToolError:
    pass
with with_net(resp=FakeResp(tavily_body, ctype='application/json')):
    harness_tools.web_search({'query': 'q', 'max_results': 999})
body = json.loads(CAPTURED[-1].data.decode('utf-8'))
assert body['max_results'] == 10, body
print('6. web_search OK: 429 с телом в ошибке, не-JSON, неизвестный'
      ' провайдер, пустой запрос, max_results 0 — ошибка / 999→10')

# 7. Реестр провайдеров и диспетч web_execute
assert 'tavily' in harness_tools._WEBSEARCH_PROVIDERS
assert harness_tools.WEB_TOOL_NAMES == frozenset({'webfetch',
                                                  'websearch'})
with with_net(resp=FakeResp('<html><body><p>страница</p></body></html>')):
    out = harness_tools.web_execute('webfetch',
                                    {'url': 'https://example.com'})
assert 'страница' in out, out
with with_net(resp=FakeResp(tavily_body, ctype='application/json')):
    out = harness_tools.web_execute('websearch', {'query': 'q'},
                                    provider='tavily')
assert json.loads(out)['count'] == 2, out
try:
    harness_tools.web_execute('bogus', {})
    raise AssertionError('неизвестное имя прошло')
except harness_tools.ToolError:
    pass
print('7. реестр и диспетч OK: tavily в реестре, web_execute '
      'маршрутизирует, неизвестное имя — ToolError')

# 8. WebSearchBudget: потолок, учёт сверх, смена даты, 0 — без потолка
day = ['2026-12-18']
b = WebSearchBudget(2, day_fn=lambda: day[0])
assert b.allowed() and b.allowed()
b.add()
b.add()
assert b.used_today() == 2
assert not b.allowed(), 'потолок не сработал'
b.add()                       # попытка сверх потолка учитывается
assert b.used_today() == 3
day[0] = '2026-12-19'         # смена даты — сброс
assert b.allowed() and b.used_today() == 0
b0 = WebSearchBudget(0)       # 0 — не ограничен
for _ in range(50):
    assert b0.allowed()
    b0.add()
print('8. WebSearchBudget OK: потолок, учёт сверх потолка, сброс'
      ' при смене даты, 0 — не ограничен')

# 9. Свойства Config: дефолты, переопределения, мусор
#    (ключ websearch — keyring, п106: в секции harness поля нет)
p = TMP / 'cfg_web.json'
p.write_text(json.dumps({}), encoding='utf-8')
c = Config(str(p))
assert c.harness_websearch_provider == 'tavily'
assert c.harness_websearch_api_key is None
assert c.harness_websearch_max_per_day == 100
assert c.harness_webfetch_max_chars == 20000
p.write_text(json.dumps({'harness': {
    'websearch_provider': ' Exa ',
    'websearch_max_per_day': 5, 'webfetch_max_chars': 1000}}),
    encoding='utf-8')
c = Config(str(p))
assert c.harness_websearch_provider == 'exa', c.harness_websearch_provider
secrets_store.default_store().set('websearch_api_key', ' tvly-X ')
c = Config(str(p))
assert c.harness_websearch_api_key == 'tvly-X'
assert c.harness_websearch_max_per_day == 5
assert c.harness_webfetch_max_chars == 1000
secrets_store.default_store().delete('websearch_api_key')
p.write_text(json.dumps({'harness': {
    'websearch_provider': '',
    'websearch_max_per_day': 'мусор', 'webfetch_max_chars': -5}}),
    encoding='utf-8')
c = Config(str(p))
assert c.harness_websearch_provider == 'tavily'
assert c.harness_websearch_api_key is None
assert c.harness_websearch_max_per_day == 100
assert c.harness_webfetch_max_chars == 20000
print('9. Config OK: websearch/webfetch — дефолты, переопределения '
      '(ключ из keyring, strip/нижний регистр), мусор → дефолты')

# 10. Демон: схемы, диспетчер _harness_tool, дневной потолок, аудит
WEB_ADMIN = '777'


class FakeAPI:
    def send_message(self, chat, text, **kw):
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


p10 = TMP / 'cfg_daemon.json'
p10.write_text(json.dumps({'token': 'x', 'admin_user_id': WEB_ADMIN,
                           'harness': {'enabled': True, 'model': 'm',
                                       'workdir': str(TMP),
                                       'websearch_max_per_day': 2}}),
               encoding='utf-8')
d = agentd.AgentDaemon(SimpleNamespace(config=Config(p10), api=FakeAPI()),
                       {WEB_ADMIN}, 'allow')
names = {s['function']['name'] for s in agentd.HARNESS_TOOL_SCHEMAS}
check_names = ('webfetch' in names and 'websearch' in names
               and 'webfetch' in agentd.HARNESS_TOOL_NAMES
               and 'websearch' in agentd.HARNESS_TOOL_NAMES)
assert check_names, names
d._harness_chat = '99'

# Аудит: записи в журнале tg_cli (образец shell-аудита)
records = []


class Capture(logging.Handler):
    def emit(self, record):
        records.append(record.getMessage())


log = logging.getLogger('tg_cli')
log.setLevel(logging.INFO)
h = Capture()
log.addHandler(h)
try:
    with with_net(resp=FakeResp('<html><body><p>страница-демон</p>'
                                '</body></html>')):
        r = d._harness_tool('webfetch', {'url': 'https://example.com'})
    assert 'страница-демон' in r, r
    with with_net(resp=FakeResp(tavily_body, ctype='application/json')):
        r = d._harness_tool('websearch', {'query': 'asyncio'})
    assert json.loads(r)['count'] == 2, r
    # Потолок: websearch_max_per_day=2 — второй поиск тратит
    # остаток потолка, третья попытка отклоняется ДО сети
    with with_net(resp=FakeResp(tavily_body, ctype='application/json')):
        d._harness_tool('websearch', {'query': 'ещё'})
    try:
        with with_net(exc=AssertionError('сеть тронута после потолка')):
            d._harness_tool('websearch', {'query': 'сверх потолка'})
        raise AssertionError('потолок websearch не сработал')
    except CommandError as e:
        assert 'потолок websearch' in str(e), e
    # webfetch под потолок не входит
    with with_net(resp=FakeResp('<html><body><p>ок</p></body></html>')):
        r = d._harness_tool('webfetch', {'url': 'https://example.com'})
    assert 'ок' in r, r
finally:
    log.removeHandler(h)
assert any('harness webfetch: старт' in m and 'example.com' in m
           for m in records), records
assert any('harness websearch' in m and 'результатов=2' in m
           for m in records), records
print('10. Демон OK: схемы в наборе, диспетчер маршрутизирует, '
      'дневной потолок (2 поиска, webfetch не тратит), аудит в журнале')

# 11. Достройка цепочки при сбое верификации (п48.1):
#     _RedirectRecorder + _open_with_chain_fix (сеть застаблена)
import ssl  # noqa: E402
import urllib.request  # noqa: E402

# 11a. _RedirectRecorder записывает URL редиректов
rec = harness_tools._RedirectRecorder()
req0 = urllib.request.Request('https://a.example/')
rec.redirect_request(req0, None, 302, 'Found', {},
                     'https://b.example/x')
assert rec.visited == ['https://b.example/x'], rec.visited
print('11a. _RedirectRecorder OK: URL редиректа записан')

# 11b. сбой верификации → цепочка достроена → повтор успешен
ssl_err = ssl.SSLCertVerificationError(
    20, 'unable to get local issuer certificate')
calls = {'urlopen': 0, 'anchors': [], 'build': 0}


def fake_urlopen_ssl(req, timeout=None):
    calls['urlopen'] += 1
    raise urllib.error.URLError(ssl_err)


class FakeOpener:
    def open(self, req, timeout=None):
        calls['build'] += 1
        return FakeResp('<html><body><p>после достройки</p>'
                        '</body></html>')


def fake_build_opener(*handlers):
    return FakeOpener()


def fake_anchors(host):
    calls['anchors'].append(host)
    return [b'-----BEGIN CERTIFICATE-----\nAAAA\n'
            b'-----END CERTIFICATE-----\n']


with unittest.mock.patch('urllib.request.urlopen', fake_urlopen_ssl), \
        unittest.mock.patch('urllib.request.build_opener',
                            fake_build_opener), \
        unittest.mock.patch.object(
            harness_tools.system_chain, 'anchors_for_host',
            fake_anchors):
    ctype, data = harness_tools._open_with_chain_fix(
        'https://broken.example/page')
assert calls['urlopen'] == 1 and calls['build'] == 1, calls
assert calls['anchors'] == ['broken.example'], calls
assert 'после достройки' in data.decode('utf-8'), data
print('11b. достройка цепочки OK: верификация упала → якоря ОС → '
      'повтор через opener успешен')

# 11c. цепочку достроить нельзя (пустой реестр) — понятная ошибка
with unittest.mock.patch('urllib.request.urlopen', fake_urlopen_ssl), \
        unittest.mock.patch.object(
            harness_tools.system_chain, 'anchors_for_host',
            lambda host: []):
    try:
        harness_tools._open_with_chain_fix('https://broken.example/')
        raise AssertionError('ошибка не поднялась')
    except harness_tools.ToolError as e:
        assert 'сертификат' in str(e), e
print('11c. без якорей OK: ToolError «не удалось проверить '
      'сертификат сайта»')

# 12. system_chain (п48.1): платформенный гейт + офлайн FFI
from tg_cli import system_chain  # noqa: E402

# 12a. crypt32 недоступен (вне Windows) — [] без сети
with unittest.mock.patch.object(system_chain, '_crypt32', None):
    assert system_chain.anchors_for_host('example.com') == []
print('12a. гейт платформы OK: без crypt32 anchors_for_host == []')

# 12b. офлайн FFI: сертификаты системных хранилищ через _chain_ders
#     (без сети; на Windows — реальный crypt32)
if system_chain._crypt32 is not None:
    total = ok_n = 0
    for store in ('CA', 'Root'):
        for c in ssl.enum_certificates(store):
            der = c[0] if isinstance(c, tuple) else c
            ok, ders = system_chain._chain_ders(der)
            total += 1
            assert isinstance(ok, bool) and isinstance(ders, list)
            if ok:
                ok_n += 1
            for d in ders:
                assert isinstance(d, bytes) and d
                ssl.DER_cert_to_PEM_cert(d)   # DER валиден
    assert total > 0 and ok_n > 0, (total, ok_n)
    print(f'12b. офлайн FFI OK: {total} сертификатов хранилищ, '
          f'доверие у {ok_n}, FFI не падает, DER валидны')
else:
    print('12b. пропуск (crypt32 недоступен на этой платформе)')

shutil.rmtree(TMP, ignore_errors=True)
print('ВСЕ ЮНИТ-ТЕСТЫ ПРОШЛИ')

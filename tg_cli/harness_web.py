# -*- coding: utf-8 -*-
"""Веб-инструменты харнеса (п82.4, 2026-12-25, дословный перенос из
harness_tools): webfetch/websearch (п48) — HTML→текст на html.parser,
Tavily-поиск, достройка SSL-цепочки через chain-движок Windows
(system_chain, п48.1), SSRF-фильтр webfetch (п51, 2026-12-26).
Зависит от harness_kernel (ToolError, _pos_int) однонаправленно;
harness_tools реэкспортирует имена — старые импорты работают как
прежде."""

import ipaddress
import json
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from . import system_chain
from .harness_kernel import ToolError, _pos_int
from .logging_setup import get_logger


# Веб-инструменты (п48 PROPOSALS.md, по образцу opencode webfetch/
# websearch): отдельные имена — не файловые (в TOOL_NAMES не входят);
# маршрутизация — agentd._harness_tool (веб-ветка) + web_execute ниже
WEB_TOOL_NAMES = frozenset({'webfetch', 'websearch'})

# webfetch: таймаут, потолок чтения (байты), User-Agent (нейтральный,
# но не python-urllib — часть сайтов режет дефолтный)
WEB_FETCH_TIMEOUT = 30.0
WEB_FETCH_MAX_BYTES = 1024 * 1024
WEB_FETCH_USER_AGENT = 'tg-cli-harness/1.0 (+Mozilla/5.0 compatible)'
# Дефолт усечения текста страницы (символы); реальный потолок —
# конфиг harness.webfetch_max_chars
WEB_FETCH_DEFAULT_CHARS = 20000

# websearch (п48): Tavily — провайдер v1 (docs.tavily.com); без ключа
# — keyless-режим (X-Tavily-Access-Mode: keyless, бесплатно с
# рейт-лимитом; с ключом — Authorization: Bearer, приоритет ключа).
# Лимиты выдачи — как в схеме инструмента (1..10, дефолт 5)
WEB_SEARCH_URL = 'https://api.tavily.com/search'
WEB_SEARCH_TIMEOUT = 30.0
WEB_SEARCH_DEFAULT_RESULTS = 5
WEB_SEARCH_MAX_RESULTS = 10
WEB_SEARCH_SNIPPET_LIMIT = 500


# ---- веб-инструменты (п48 PROPOSALS.md) -------------------------------------
# webfetch / websearch — по образцу opencode (docs/tools «Web»): чтение
# страницы и поиск. Реализация — только стандартная библиотека
# (urllib + html.parser). Аудит — logs.jsonl (как shell). Ошибки —
# ToolError (текст уходит модели строкой «Ошибка инструмента: ...»).
# webfetch при сбое верификации сертификата достраивает цепочку через
# chain-движок Windows (system_chain, п48.1) и повторяет запрос.


class _HtmlToText(HTMLParser):
    """HTML → текст: теги снимаются, script/style/noscript/template
    вырезаются дословно, блочные теги — перевод строки, пробелы
    сворачиваются (суть webfetch — скормить модели текст, не разметку;
    сущности раскрываются convert_charrefs)."""

    _SKIP = frozenset({'script', 'style', 'noscript', 'template'})
    _BLOCK = frozenset({'p', 'div', 'li', 'ul', 'ol', 'tr', 'td', 'th',
                        'table', 'section', 'article', 'header', 'footer',
                        'nav', 'aside', 'main', 'h1', 'h2', 'h3', 'h4',
                        'h5', 'h6', 'blockquote', 'pre', 'br', 'hr'})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self._parts.append('\n')

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self._parts.append('\n')

    def handle_data(self, data):
        if not self._skip_depth:
            self._parts.append(data)

    def text(self):
        """text: собранный простой текст страницы."""
        raw = ''.join(self._parts)
        lines = [re.sub(r'[ \t\r\f\v]+', ' ', ln).strip()
                 for ln in raw.splitlines()]
        return '\n'.join(ln for ln in lines if ln)


def _http_error_text(e):
    """Тело HTTPError (короткое) — для ToolError: у Tavily при лимите
    приходит инструкция текстом, её полезно показать модели."""
    try:
        body = e.read().decode('utf-8', 'replace')
    except (OSError, ValueError):
        return ''
    body = re.sub(r'\s+', ' ', body).strip()
    return body[:500]


class _SsrfBlocked(ToolError):
    """Блокировка SSRF-фильтра (п51): ToolError с отдельным маркером —
    web_fetch логирует блокировку (чат/url) в журнал отдельно от
    прочих сбоев запроса."""


def _addr_is_public(addr):
    """Адрес публичный (п51): is_global и не multicast; IPv4-mapped
    IPv6 разворачивается в mapped-адрес (::ffff:127.0.0.1 — блокируем,
    ::ffff:публичный — пропускаем). Проверено на CPython: is_global
    покрывает 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16, CGNAT
    100.64/10, fc00::/7, fe80::/10, ::1, unspecified и документационные
    диапазоны, но НЕ multicast (ff00::/8) — поэтому is_multicast явно."""
    if isinstance(addr, ipaddress.IPv6Address):
        mapped = addr.ipv4_mapped
        if mapped is not None:
            addr = mapped
    return addr.is_global and not addr.is_multicast


def _resolve_host_addrs(host):
    """Адреса хоста для SSRF-фильтра (п51): IP-literal — напрямую;
    спец-кодировки (decimal 2130706433, octal 0177.0.0.1, короткая
    127.1) — семантика inet_aton; хостнейм — все результаты
    getaddrinfo. [] — резолвер упал/пуст: запрос и так упадёт на
    соединении тем же резолвером, фильтр обхода не создаёт."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        return [ipaddress.IPv4Address(socket.inet_aton(host))]
    except (OSError, ValueError, AttributeError):
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, ValueError, UnicodeError):
        return []
    addrs = []
    for info in infos:
        try:
            addrs.append(ipaddress.ip_address(info[4][0]))
        except (ValueError, IndexError):
            continue
    return addrs


def _check_url_ssrf(url, allow_private=False):
    """SSRF-фильтр (п51, решение владельца 2026-12-26): webfetch ходит
    только на публичные адреса — веб-контент недостоверен (правило
    промпта), инъекция со страницы может толкать модель к сокету
    демона, LAN-сервисам и cloud metadata. Проверяется начальный URL
    (web_fetch) и каждый хоп редиректа (_RedirectRecorder). Блокировка
    — _SsrfBlocked (ToolError): loopback, приватные (10/8, 172.16/12,
    192.168/16, CGNAT 100.64/10), link-local (169.254/16, fe80::/10),
    fc00::/7, multicast, unspecified — включая спец-кодировки IP
    (decimal/octal/short через inet_aton, IPv4-mapped). Ограничение v1
    (задокументировано): DNS rebinding — между резолвом и соединением
    DNS может вернуть другой адрес; allow_private=True
    (harness.webfetch_allow_private) — фильтр выключен (локальные
    эндпоинты владельца)."""
    if allow_private:
        return
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        raise _SsrfBlocked(f'url: некорректный URL: {url[:200]}') from None
    if not host:
        raise _SsrfBlocked(f'url: хост не задан: {url[:200]}')
    for addr in _resolve_host_addrs(host):
        if not _addr_is_public(addr):
            raise _SsrfBlocked(
                f'url: {host} → {addr} — частный/loopback-адрес — '
                f'webfetch заблокирован (harness.webfetch_allow_private)')


class _RedirectRecorder(urllib.request.HTTPRedirectHandler):
    """Записывает URL редиректов: упавшая верификация может случиться
    на сайте-цели редиректа (другой CA — п48.1). Каждый хоп также
    проверяет SSRF-фильтр (п51): частный адрес — _SsrfBlocked до
    соединения (редирект на приватный не выполняется)."""

    def __init__(self, allow_private=False):
        self.visited = []
        self._allow_private = allow_private

    # Сигнатура продиктована urllib: HTTPRedirectHandler.redirect_request
    # вызывается стандартной библиотекой позиционно — изменить нельзя
    # (п155 R0917/R0913 — точечный disable)
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.visited.append(newurl)
        _check_url_ssrf(newurl, self._allow_private)
        return super().redirect_request(req, fp, code, msg, headers,
                                        newurl)


def _open_with_chain_fix(url, allow_private=False):
    """GET страницы с достройкой цепочки при сбое верификации
    (п48.1). Попытка 1 — стандартный контекст; при
    SSLCertVerificationError — цепочка строится ОС (system_chain,
    только Windows), нелистовые сертификаты грузятся якорями в
    SSL-контекст, запрос повторяется через opener с записью
    редиректов (упасть можно и на цели редиректа — достраиваем и
    её). Потолок — 3 попытки, каждый хост достраивается один раз;
    без достройки — исходная ошибка. Все попытки идут через opener
    с redirect-обработчиком: каждый хоп проверяет SSRF-фильтр
    (п51) — до п51 attempt 1 ходил через urlopen глобальным
    opener'ом и редиректы не проверялись вовсе. Бросает
    ToolError/HTTP-ошибки как раньше."""
    context = None
    handler = _RedirectRecorder(allow_private=allow_private)
    fixed = set()
    for _ in range(3):
        req = urllib.request.Request(
            url, headers={'User-Agent': WEB_FETCH_USER_AGENT,
                          'Accept': '*/*'})
        handlers = [handler]
        if context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=context))
        try:
            # п156 R0914: opener/timeout — инлайн (одноиспользуемые)
            with urllib.request.build_opener(*handlers).open(
                    req, timeout=WEB_FETCH_TIMEOUT) as resp:
                return (resp.headers.get('Content-Type') or '',
                        resp.read(WEB_FETCH_MAX_BYTES + 1))
        except urllib.error.HTTPError as e:
            detail = _http_error_text(e)
            raise ToolError(f'HTTP {e.code} {e.reason}'
                            + (f': {detail}' if detail else
                               ' — страница не получена')) from e
        except urllib.error.URLError as e:
            reason = e.reason
            if not isinstance(reason, ssl.SSLCertVerificationError):
                raise ToolError(f'сетевая ошибка: {reason}') from e
            # сбой верификации — достроить цепочку упавшего сайта
            failed_url = (handler.visited[-1] if handler.visited
                          else url)
            host = urllib.parse.urlsplit(failed_url).hostname
            if host and host not in fixed:
                ders = system_chain.anchors_for_host(host)
                if ders:
                    fixed.add(host)
                    if context is None:
                        context = ssl.create_default_context()
                    for der in ders:
                        try:
                            context.load_verify_locations(cadata=der)
                        except ssl.SSLError:
                            pass    # якорь не загрузился — повтор
                                    # покажет причину
                    get_logger().info(
                        'harness webfetch: цепочка достроена хост=%s '
                        'якорей=%d', host, len(ders))
                    continue
            raise ToolError(f'не удалось проверить сертификат сайта: '
                            f'{reason}') from e
        except OSError as e:      # таймаут socket и прочее
            raise ToolError(f'не удалось получить страницу: {e}') from e
    raise ToolError('не удалось проверить сертификат сайта')


def web_fetch(arguments, fetch_max_chars=WEB_FETCH_DEFAULT_CHARS,
              chat_id=None, allow_private=False):
    """webfetch: страница по URL как текст (п48). Только http/https;
    SSRF-фильтр (п51): loopback/приватные/link-local-адреса —
    ToolError (allow_private=True — выключен, конфиг
    harness.webfetch_allow_private); User-Agent; таймаут
    WEB_FETCH_TIMEOUT; чтение до WEB_FETCH_MAX_BYTES; HTML — текст
    (script/style вырезаны); усечение до fetch_max_chars символов с
    пометкой. Бинарный контент (картинки/архивы/видео) — ToolError.
    При сбое верификации сертификата цепочка достраивается ОС
    (п48.1). Аудит — logs.jsonl (блокировки SSRF — отдельной строкой)."""
    if not isinstance(arguments, dict):
        arguments = {}
    url = str(arguments.get('url') or '').strip()
    if not url:
        raise ToolError('url: URL не задан')
    if not url.lower().startswith(('http://', 'https://')):
        raise ToolError('url: схемы http/https не поддерживаются')
    log = get_logger()
    try:
        _check_url_ssrf(url, allow_private)
    except _SsrfBlocked as e:
        log.info('harness webfetch: заблокирован адрес чат=%s '
                 'url=%.300s (%s)', chat_id, url, e)
        raise
    # Старт — до запроса: висящий запрос виден в диагностике (как shell)
    log.info('harness webfetch: старт чат=%s url=%.300s', chat_id, url)
    try:
        ctype, data = _open_with_chain_fix(url,
                                           allow_private=allow_private)
    except _SsrfBlocked as e:
        # хоп редиректа — SSRF-фильтр (п51); URL исходный, хоп — в тексте
        log.info('harness webfetch: заблокирован хоп редиректа чат=%s '
                 'url=%.300s (%s)', chat_id, url, e)
        raise
    ctype = ctype.lower()
    # Только текстовый контент: image/*, audio/*, application/
    # octet-stream и т.п. — отклоняем (бинарь модели не нужен)
    text_like = (not ctype
                 or ctype.startswith(('text/', 'application/json',
                                      'application/xml',
                                      'application/xhtml',
                                      'application/javascript'))
                 or 'xml' in ctype)
    if not text_like:
        raise ToolError(f'контент не текстовый ({ctype}) — webfetch '
                        'читает только текст')
    raw = data.decode('utf-8', errors='replace')
    head = raw[:500].lower()
    if 'html' in ctype or head.lstrip().startswith(('<!doctype html',
                                                    '<html')):
        parser = _HtmlToText()
        parser.feed(raw)
        parser.close()
        raw = parser.text()
    if fetch_max_chars and len(raw) > fetch_max_chars:
        raw = (raw[:fetch_max_chars]
               + f'\n...(truncated: показаны первые {fetch_max_chars} '
                 'символов текста страницы)')
    log.info('harness webfetch: чат=%s url=%.300s символов=%d',
             chat_id, url, len(raw))
    return raw or '(страница пуста — после вырезания разметки текста нет)'


def _tavily_search(query, max_results, api_key):
    """Адаптер Tavily (п48): POST https://api.tavily.com/search.
    Без ключа — keyless-режим (заголовок X-Tavily-Access-Mode:
    keyless; бесплатно с рейт-лимитом); с ключом — Authorization:
    Bearer (ключ имеет приоритет — docs.tavily.com/documentation/
    keyless). Результаты нормализуются в {title, url, snippet}."""
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    else:
        headers['X-Tavily-Access-Mode'] = 'keyless'
    body = json.dumps({'query': query,
                       'max_results': max_results}).encode('utf-8')
    req = urllib.request.Request(WEB_SEARCH_URL, data=body,
                                 headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=WEB_SEARCH_TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        detail = _http_error_text(e)
        raise ToolError(f'Tavily: HTTP {e.code} {e.reason}'
                        + (f': {detail}' if detail else '')) from e
    except urllib.error.URLError as e:
        raise ToolError(f'Tavily: сетевая ошибка: {e.reason}') from e
    except OSError as e:
        raise ToolError(f'Tavily: не удалось выполнить запрос: {e}') from e
    except ValueError as e:
        raise ToolError('Tavily: ответ не JSON') from e
    if not isinstance(data, dict):
        raise ToolError('Tavily: неожиданный формат ответа')
    results = []
    for result in data.get('results') or []:
        if not isinstance(result, dict):
            continue
        results.append({
            'title': str(result.get('title') or ''),
            'url': str(result.get('url') or ''),
            'snippet': str(result.get('content') or '')[:WEB_SEARCH_SNIPPET_LIMIT],
        })
    return results


# Реестр провайдеров (конфиг harness.websearch_provider): новый
# провайдер — функция (query, max_results, api_key) → [{title, url,
# snippet}] и запись здесь (п48: Exa/Perplexity — позже без переделки)
_WEBSEARCH_PROVIDERS = {'tavily': _tavily_search}


def web_search(arguments, provider=None, api_key=None, chat_id=None):
    """websearch: поиск в интернете (п48). Провайдер — конфиг
    harness.websearch_provider (дефолт tavily); без ключа — keyless.
    Результат — JSON {query, provider, count, results:[{title, url,
    snippet}]}. Дневной потолок — на стороне демона (_harness_tool).
    Аудит — logs.jsonl."""
    if not isinstance(arguments, dict):
        arguments = {}
    query = str(arguments.get('query') or '').strip()
    if not query:
        raise ToolError('query: поисковый запрос не задан')
    max_results = WEB_SEARCH_DEFAULT_RESULTS
    if arguments.get('max_results') is not None:
        max_results = _pos_int(arguments.get('max_results'), 'max_results')
        max_results = min(max_results, WEB_SEARCH_MAX_RESULTS)
    prov = str(provider or '').strip().lower() or 'tavily'
    fn = _WEBSEARCH_PROVIDERS.get(prov)
    if fn is None:
        raise ToolError(f'неизвестный провайдер websearch: {prov} '
                        '(доступны: ' + ', '.join(sorted(_WEBSEARCH_PROVIDERS))
                        + ')')
    log = get_logger()
    log.info('harness websearch: старт чат=%s провайдер=%s запрос=%.200s',
             chat_id, prov, query)
    results = fn(query, max_results, api_key)
    log.info('harness websearch: чат=%s провайдер=%s запрос=%.200s '
             'результатов=%d', chat_id, prov, query, len(results))
    return json.dumps({'query': query, 'provider': prov,
                       'count': len(results), 'results': results},
                      ensure_ascii=False)


class WebOpts:
    """Опции веб-инструментов для диспетча web_execute (п155
    R0917): provider/api_key — провайдер websearch (конфиг демона
    harness.websearch_*), fetch_max_chars — обрезка страницы webfetch,
    chat_id — чат для аудита, allow_private — разрешение приватных
    адресов (п51)."""

    def __init__(self, provider=None, api_key=None,
                 fetch_max_chars=WEB_FETCH_DEFAULT_CHARS, chat_id=None,
                 allow_private=False):
        self.provider = provider
        self.api_key = api_key
        self.fetch_max_chars = fetch_max_chars
        self.chat_id = chat_id
        self.allow_private = allow_private


def web_execute(name, arguments, opts=None):
    """Диспетч веб-инструмента по имени (п48): webfetch / websearch.
    Вызывается из agentd._harness_tool (параметры — из конфига
    демона). Неизвестное имя — ToolError."""
    opts = opts or WebOpts()
    key = str(name or '')
    if key == 'webfetch':
        return web_fetch(arguments, fetch_max_chars=opts.fetch_max_chars,
                         chat_id=opts.chat_id,
                         allow_private=opts.allow_private)
    if key == 'websearch':
        return web_search(arguments, provider=opts.provider,
                          api_key=opts.api_key, chat_id=opts.chat_id)
    raise ToolError(f'неизвестный веб-инструмент: {name!r}')

# -*- coding: utf-8 -*-
"""LLM-клиент харнеса: OpenAI-совместимый API (chat.completions).

Дословный перенос из harness.py (п82.2, 2026-12-25). Реэкспорт из
harness.py сохранён: имена работают как прежде (harness.LLMClient и
остальные).

Чистая стандартная библиотека (http.client + json — зависимостей нет;
с 2026-12-21, п50 — http.client вместо urllib: соединение держится
до блокирующего чтения, жёсткое прерывание рвёт сокет). Клиент за
интерфейсом: один метод complete(messages, tools) и нормализованный
ответ; в тестах транспорт подменяется сценарным, клиент — FakeLLM.
Ошибки и таймауты — LLMError: цикл честно передаёт их в чат, демон
не падает; п53 ч.1 — транзиентный сбой (429/5xx/сеть/таймаут)
повторяется с backoff до трёх попыток.
"""

import http.client
import json
import socket
import time
import urllib.parse
from functools import partial

from .logging_setup import get_logger

_log = get_logger()

# Таймаут одного вызова провайдера, сек (сеть молчит — честная ошибка)
DEFAULT_TIMEOUT = 60.0

# Ретраи вызова провайдера (п53 ч.1, решение владельца 2026-12-22):
# транзиентный сбой — 429 (лимит запросов), 5xx (провайдер временно
# недоступен), сеть/таймаут — повторяем с backoff; прочие 4xx (ключ,
# endpoint) и кривые ответы сразу в чат (повтор не поможет). Паузы:
# ~2 с перед второй попыткой, ~6 с перед третьей (суммарно ~8 с);
# Retry-After провайдера уважается, но не больше RETRY_AFTER_MAX —
# минуты от провайдера не должны вешать ход.
RETRY_ATTEMPTS = 3            # всего попыток (1 + 2 повтора)
RETRY_DELAYS = (2.0, 6.0)     # пауза перед попыткой 2 и 3, сек
RETRY_AFTER_MAX = 30.0        # потолок Retry-After из заголовка, сек


class LLMError(Exception):
    """Ошибка вызова провайдера: сеть, таймаут, HTTP, кривой ответ.

    Атрибуты классификации (п53 ч.1 — ретраи): status — HTTP-код
    ответа (если ошибка кодовая, иначе None); retry_after — секунды
    из заголовка Retry-After (запрос провайдера, None если не прислан
    или не разобран); retryable — транзиентный сбой (сеть/таймаут/
    429/5xx): вызов повторяется с backoff, остальное — честно в чат."""

    def __init__(self, msg, status=None, retry_after=None,
                 retryable=False):
        super().__init__(msg)
        self.status = status
        self.retry_after = retry_after
        self.retryable = retryable


class TurnInterrupted(Exception):
    """Жёсткое прерывание хода (п50): стоп-слово /stop от админа.

    phase — чекпоинт, на котором прерывание распознано: 'boundary'
    (граница итерации), 'tool' (перед исполнением тула), 'llm'
    (блокирующий вызов модели — транспорт распознал закрытый сокет
    или уже поднятый abort). tool — имя тула (phase='tool');
    iterations — число завершённых раундов инструментов."""

    def __init__(self, phase, iterations=None, tool=None):
        super().__init__(f'ход прерван: phase={phase}')
        self.phase = phase
        self.iterations = iterations
        self.tool = tool


class LLMAbort:
    """Ручка жёсткого прерывания блокирующего вызова LLM (п50).

    Транспорт (http.client) регистрирует shutdown сокета до
    блокирующего чтения; обработчик /stop (поток демона) вызывает
    fire() — shutdown размораживает блокированный recv, вызов падает
    сетевой ошибкой, а транспорт по флагу fired распознаёт её как
    прерывание (не сбой провайдера). Если fire() случился до
    register — следующий complete() сразу поднимет TurnInterrupted
    (запрос не отправляется). reset() — в начале хода.

    Замечание: ручка принадлежит клиенту сессии демона; если модель
    суммаризации не задана, summary-клиент — тот же клиент, и
    фоновая компактификация тоже может быть отрезана (компактификация
    best-effort)."""

    def __init__(self):
        self.fired = False
        self._close = None

    def reset(self):
        """reset: сброс ручки прерывания (в начале хода)."""
        self.fired = False
        self._close = None

    def register(self, close_fn):
        """register: привязать close-функцию транспорта."""
        self._close = close_fn

    def unregister(self):
        """unregister: отвязать close-функцию транспорта."""
        self._close = None

    def fire(self):
        """fire: прерывание — флаг fired + закрытие транспорта."""
        self.fired = True
        fn = self._close
        if fn is not None:
            try:
                fn()
            except Exception:
                pass   # гонка: сокет уже закрыт или ещё не создан —
                       # флаг fired авторитетен, транспорт распознает
                       # прерывание по нему


# Квитанция прерывания хода (п50): честный текст в чат — системный
# (п66/п84: доставляется всегда)
INTERRUPT_TEXT = ('⏹ Ход прерван командой /stop '
                  '(итерация {n}: {where}). '
                  'Промежуточный результат хода откачен.')


def _interrupt_where(ti):
    """Где распознано прерывание — человекочитаемое описание для
    квитанции (п50)."""
    if ti.phase == 'llm':
        return 'вызов модели'
    if ti.phase == 'tool':
        return f'инструмент «{ti.tool}»' if ti.tool else 'инструмент'
    return 'граница итераций'


def interrupt_text(ti):
    """Текст квитанции прерывания хода (п50) — для чата и ask-слотов.
    ti — TurnInterrupted с заполненными phase/iterations/tool."""
    return INTERRUPT_TEXT.format(n=ti.iterations or 0,
                                 where=_interrupt_where(ti))


def _http_conn(url, timeout, api_key):
    """HTTP(S)-соединение, заголовки и path из url (перенос дословный
    из _http_transport): https vs http, port, query."""
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ''
    if parsed.scheme == 'https':
        conn = http.client.HTTPSConnection(host, parsed.port, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(host, parsed.port, timeout=timeout)
    path = parsed.path or '/'
    if parsed.query:
        path += '?' + parsed.query
    return conn, headers, path


def _http_transport(url, payload, timeout, api_key=None, abort=None):
    """POST через http.client: JSON в — разобранный dict наружу.

    Соединение держится до блокирующего чтения — жёсткое прерывание
    (п50) закрывает его через abort.fire(): shutdown сокета
    размораживает блокированный recv, сетевая ошибка распознаётся
    флагом abort.fired как прерывание (TurnInterrupted), а не сбой
    провайдера.

    Ошибки мапятся в LLMError с человеческим описанием: HTTP-коды —
    с подсказкой и сообщением провайдера, таймаут — отдельно."""
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    conn, headers, path = _http_conn(url, timeout, api_key)
    # Прерывание до отправки: /stop успел прилететь до запроса —
    # соединение не открываем, вызов не начинаем
    if abort is not None and abort.fired:
        conn.close()
        raise TurnInterrupted('llm')
    def _abort_close():
        # Разрыв для жёсткого прерывания (п50): shutdown сокета
        # размораживает блокирующий recv (close одного не хватает —
        # на Windows blocked recv не пробуждается), затем close.
        # Сокета ещё нет (до connect) — close no-op: флаг fired
        # авторитетен, транспорт распознает прерывание по нему
        sock = getattr(conn, 'sock', None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        conn.close()

    try:
        # Регистрация до блокирующих операций: fire() между здесь и
        # recv закрывает сокет — recv падает, ниже распознаётся
        if abort is not None:
            abort.register(_abort_close)
        conn.request('POST', path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        code = resp.status
        # Retry-After (п53 ч.1): провайдер просит подождать до повтора
        retry_hdr = resp.headers.get('Retry-After')
    except OSError as e:
        if abort is not None and abort.fired:
            # сокет закрыт abort.fire() — жёсткое прерывание (п50),
            # не сбой провайдера
            raise TurnInterrupted('llm') from e
        if isinstance(e, (TimeoutError, socket.timeout)):
            # socket.timeout — TimeoutError с 3.10; до него — отдельный
            # класс (перечислены оба)
            raise LLMError(f'таймаут вызова модели ({timeout:g} c)',
                           retryable=True) from e
        raise LLMError(f'сбой соединения: {e}', retryable=True) from e
    except http.client.HTTPException as e:
        if abort is not None and abort.fired:
            # shutdown разорвал поток ответа (EOF/недочитанный ответ) —
            # жёсткое прерывание (п50), не сбой провайдера
            raise TurnInterrupted('llm') from e
        # недочитанный ответ и прочее — сетевой сбой (п53 ч.1:
        # retryable — транспорт в сети живёт не первый раз)
        raise LLMError(f'сбой соединения: {e}', retryable=True) from e
    finally:
        if abort is not None:
            # снимаем регистрацию ПЕРЕД закрытием: fire() после
            # close() не застанет сокет (и fire сам защищён —
            # OSError гонки проглатывается)
            abort.unregister()
        conn.close()
    if code >= 400:
        # п53 ч.1: 429 (лимит запросов) и 5xx (провайдер временно
        # недоступен) — транзиентный сбой, ретраим; прочие 4xx —
        # честная ошибка (повтор не поможет: ключ/endpoint/запрос)
        raise LLMError(_http_error_text(code, raw),
                       status=code,
                       retry_after=_retry_after_seconds(retry_hdr),
                       retryable=code == 429 or 500 <= code < 600)
    try:
        return json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as e:
        raise LLMError('провайдер вернул не JSON') from e


def _http_error_text(code, body):
    """Человеческое описание HTTP-ошибки провайдера (код + подсказка +
    сообщение из тела, если есть)."""
    hints = {401: 'ключ отклонён провайдером', 403: 'доступ запрещён',
             404: 'endpoint или модель не найдены',
             429: 'лимит запросов провайдера'}
    hint = hints.get(code)
    detail = ''
    try:
        text = body.decode('utf-8', 'replace')[:300]
        msg = (json.loads(text).get('error') or {}).get('message')
        if msg:
            detail = ': ' + str(msg)[:200]
    except (ValueError, TypeError, AttributeError):
        pass
    return f'HTTP {code}' + (f' ({hint})' if hint else '') + detail


def _retry_after_seconds(value):
    """Retry-After из заголовка ответа (п53 ч.1): целые/дробные
    секунды; HTTP-дата или мусор — None (ретрай по своему backoff-
    плану RETRY_DELAYS)."""
    if value is None:
        return None
    try:
        return max(0.0, float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _usage_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _cached_tokens(usage):
    """Кэш-чтения промпта (п71): usage.prompt_tokens_details.
    cached_tokens — формат нашего сервера (проба 2026-12-19:
    prompt_tokens включает кэш, cached_tokens — его доля); фолбэк —
    верхний уровень cached_tokens (другие провайдеры). Мусор — ноль."""
    if not isinstance(usage, dict):
        return 0
    det = usage.get('prompt_tokens_details')
    if isinstance(det, dict):
        value = _usage_int(det.get('cached_tokens'))
        if value > 0:
            return value
    return _usage_int(usage.get('cached_tokens'))


# п161: поля timings, достаточные для усреднения скоростей (окно
# SpeedStats): чтение промпта — prompt_n/prompt_ms, генерация —
# predicted_n/predicted_ms (сервер basalt считает фазы сам)
_TIMINGS_KEYS = ('prompt_n', 'prompt_ms', 'predicted_n', 'predicted_ms')


def _timings_subset(timings):
    """Блок timings ответа провайдера → подмножество для скоростей
    (п161). Блока нет/мусор (другие провайдеры timings не шлют) —
    None; нечисловые поля отбрасываются."""
    if not isinstance(timings, dict):
        return None
    out = {}
    for k in _TIMINGS_KEYS:
        value = timings.get(k)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[k] = value
    return out or None


def _normalize_calls(msg):
    """tool_calls сообщения → нормализованный список (id/name/
    arguments; кривой JSON аргументов — оставляем строкой). Перенос
    дословный из _normalize (п156 R0914)."""
    tool_calls = []
    raw_calls = msg.get('tool_calls')
    if not isinstance(raw_calls, list):
        return tool_calls
    for tc in raw_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get('function') or {}
        args = fn.get('arguments')
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass           # кривой JSON — оставляем строкой
        tool_calls.append({'id': tc.get('id'),
                           'name': fn.get('name'),
                           'arguments': args
                           if args is not None else {}})
    return tool_calls


class ClientOpts:
    """Опции вызова LLMClient (п155 R0917): timeout — HTTP-таймаут
    вызова, transport — транспорт url/payload/timeout -> разобранный
    ответ (по умолчанию — http.client; в тестах подставляется
    сценарный), abort — ручка жёсткого прерывания (п50; None — своя),
    temperature — температура сэмплирования (п57; None — не передавать)."""

    def __init__(self, timeout=DEFAULT_TIMEOUT, transport=None,
                 abort=None, temperature=None):
        self.timeout = timeout
        self.transport = transport
        self.abort = abort
        self.temperature = temperature


class LLMClient:
    """Клиент OpenAI-совместимого API: chat.completions + инструменты."""

    def __init__(self, base_url, api_key, model, opts=None):
        # Хвост опций — холдер ClientOpts (п155 R0917); дефолты
        # дословно из старой сигнатуры.
        opts = opts or ClientOpts()
        self.base_url = (base_url or '').rstrip('/')
        self.api_key = api_key
        self.model = model
        self.timeout = opts.timeout
        # Температура сэмплирования (п57): None — не передавать
        # (серверный дефолт endpoint); значение — поле payload
        # каждого вызова (компактификация наследует)
        self.temperature = opts.temperature
        # Жёсткое прерывание вызова (п50): ручка демона — fire()
        # закрывает сокет блокирующего вызова. Не задана — своя
        # (клиент живёт без прерывания: fire некому позвать)
        self.abort = opts.abort if opts.abort is not None else LLMAbort()
        # transport(url, payload, timeout) -> разобранный ответ (dict);
        # по умолчанию — http.client; в тестах подставляется сценарный
        self._transport = opts.transport or partial(_http_transport,
                                                   api_key=api_key,
                                                   abort=self.abort)

    def complete(self, messages, tools=None, effort=None):
        """Один вызов модели. Нормализованный ответ:

        {'text': строка|None,
         'tool_calls': [{'id', 'name', 'arguments'}],
         'timings': None|{'prompt_n', 'prompt_ms', 'predicted_n',
                          'predicted_ms'},
         'usage': {'prompt_tokens', 'completion_tokens', 'total_tokens',
                   'cached_tokens'}}

        text — текст ответа (None, если модель вызвала инструменты);
        arguments — разобранный dict (кривой JSON — исходная строка).
        Любая ошибка — LLMError (демон жив, цикл отвечает в чат).
        Транзиентный сбой (п53 ч.1: 429/5xx/сеть/таймаут) — до
        RETRY_ATTEMPTS попыток с backoff; прочее — сразу в чат.

        effort (п111; п112 — max/xhigh) — уровень усилия размышлений
        вызова (low/medium/high/max/xhigh): поле payload только если
        передан. Роль клиенту неизвестна — значение вычисляет харнес
        (handle: effort лишь для ходов админа); служебные вызовы
        (суммаризация) effort не несут.
        """
        payload = {'model': self.model, 'messages': messages}
        if tools:
            payload['tools'] = tools
        if self.temperature is not None:
            payload['temperature'] = self.temperature
        if effort is not None:
            # Уровень усилия размышлений (п111): значение вычисляет
            # handle (роль клиенту неизвестна — только ходы админа)
            payload['reasoning_effort'] = effort
        attempts = max(1, RETRY_ATTEMPTS)
        resp = None
        for attempt in range(attempts):
            try:
                resp = self._transport(f'{self.base_url}/chat/completions',
                                       payload, self.timeout)
                break
            except TurnInterrupted:
                # прерывание хода (п50) — НЕ ошибка провайдера: насквозь
                raise
            except LLMError as e:
                # п53 ч.1: ретраим только транзиентный сбой и только
                # если попытка не последняя — финальный сбой честно
                # наверх (цикл отвечает в чат, как и раньше)
                if not e.retryable or attempt == attempts - 1:
                    raise
                delay = self._retry_delay(e, attempt)
                _log.warning('harness: вызов модели не удался: %s — '
                             'повтор %d из %d через %.1f с',
                             e, attempt + 1, attempts - 1, delay)
                self._retry_sleep(delay)
            except Exception as e:      # всё прочее — честно ошибкой, не падением
                raise LLMError(f'сбой вызова модели: {e}') from e
        return self._normalize(resp)

    def _retry_delay(self, err, attempt):
        """Пауза перед повтором (п53 ч.1): Retry-After провайдера —
        если прислан (с потолком RETRY_AFTER_MAX), иначе план
        backoff RETRY_DELAYS (индекс — номер неудавшейся попытки)."""
        retry_after = getattr(err, 'retry_after', None)
        if retry_after is not None:
            return min(retry_after, RETRY_AFTER_MAX)
        return RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]

    def _retry_sleep(self, sec):
        """Пауза между ретраями, прерываемая /stop (п50): спим
        чанками по 0.2 с — fire() между чанками распознаётся флагом
        fired как жёсткое прерывание (ход прерван, а не ждёт свой
        backoff)."""
        deadline = time.monotonic() + sec
        while True:
            if self.abort.fired:
                raise TurnInterrupted('llm')
            remain = deadline - time.monotonic()
            if remain <= 0:
                return
            time.sleep(min(0.2, remain))

    def _normalize(self, resp):
        """Ответ провайдера -> нормализованный вид; кривой — LLMError."""
        if not isinstance(resp, dict):
            raise LLMError('провайдер вернул неожиданный формат ответа')
        err = resp.get('error')
        if isinstance(err, dict) and err.get('message'):
            raise LLMError(f'провайдер: {str(err["message"])[:200]}')
        choices = resp.get('choices')
        if not isinstance(choices, list) or not choices:
            raise LLMError('провайдер вернул пустой ответ (нет choices)')
        msg = (choices[0] or {}).get('message') or {}
        text = msg.get('content')
        if isinstance(text, list):     # некоторые провайдеры: список частей
            text = ''.join(part.get('text', '') for part in text
                           if isinstance(part, dict))
        if not isinstance(text, str) or not text.strip():
            text = None
        # tool_calls — _normalize_calls (перенос дословный)
        tool_calls = _normalize_calls(msg)
        usage = resp.get('usage') or {}
        prompt = _usage_int(usage.get('prompt_tokens'))
        completion = _usage_int(usage.get('completion_tokens'))
        total = _usage_int(usage.get('total_tokens'))
        if not total:
            total = prompt + completion    # провайдер не прислал — считаем
        # п71: кэш-чтения промпта — часть prompt_tokens, не больше её
        cached = _cached_tokens(usage)
        if prompt:
            cached = min(cached, prompt)
        cached = max(0, cached)
        return {'text': text,
                'tool_calls': tool_calls,
                'timings': _timings_subset(resp.get('timings')),
                'usage': {'prompt_tokens': prompt,
                          'completion_tokens': completion,
                          'total_tokens': total,
                          'cached_tokens': cached}}

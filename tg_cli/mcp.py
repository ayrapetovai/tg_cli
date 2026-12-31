# -*- coding: utf-8 -*-
"""MCP-клиент: локальные серверы через stdio (HARNESS.md «MCP: план
поддержки», фазы 2-3).

JSON-RPC 2.0 построчно (UTF-8; протокол MCP, protocolVersion
2025-03-26 — решение плана): stdout занят только протоколом, stderr
— отдельная труба в лог. Handshake: initialize → ответ →
notifications/initialized → tools/list (с пагинацией nextCursor);
protocolVersion из ответа принимаем как есть (иначе — предупреждение
в лог, не разрыв — решение плана). Вызов — tools/call с потолком
harness.mcp_call_timeout (0 — без потолка). Смерть сервера (EOF/
обрыв) — состояние «соединение потеряно»: ожидающие вызовы падают
McpError, перезапуск — только новый start(). Уведомление
tools/list_changed → перезапрос списка тулов в отдельном потоке
(reader не блокируем). Остановка — EOF на stdin → terminate → добив
ание дерева harness_tools._kill_tree (паттерн shell-инструмента).
Потоки: reader stdout/stderr — daemon-потоки на весь жизненный цикл
клиента; запись в stdin и регистрация ожидающих — под локом.

Фаза 3 (мост к харнесу): McpManager — клиенты настроенных серверов,
имена тулов модели `mcp__<сервер>__<тул>` (санитизация как у
opencode, лимит 64 с усечкой+хэшем), схемы в формате OpenAI function
calling, реестр для диспетчера, аудит вызова в logs.jsonl.
"""

import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from . import harness_tools
from . import jsonc
from .commands import CommandError
from .logging_setup import get_logger
from .mcp_state import McpClientOpts, McpManagerOpts

PROTOCOL_VERSION = '2025-03-26'
HANDSHAKE_TIMEOUT = 10.0   # сек: handshake + tools/list (локальный spawn)
STOP_GRACE = 5.0           # сек на terminate перед добиванием дерева
MCP_TOOL_PREFIX = 'mcp__'  # префикс имён тулов модели: изолирует
                           # MCP-пространство от встроенных тулов и
                           # даёт диспетчеру гейт (план, решение 2)
MCP_NAME_MAX = 64          # потолок длины имени тула модели
# Живучесть (фаза 4; числа — opencode resilience.ts/index.ts):
GRACE = 2.0                # grace хода для новых серверов (сек;
                           # STARTUP_GRACE_MS — жёсткая константа)
COLD_ATTEMPTS = 6          # попыток холодного старта (сервер ни разу
                           # не коннектился), затем капитуляция до
                           # правки конфига и рестарта демона
COLD_BACKOFF = (2, 8, 32, 128, 512)  # пауза перед попыткой после k-го
                                     # холодного провала (сек): 2 × 4ᵏ⁻¹
LOST_BACKOFF_CAP = 10      # потолок реконнекта после потери связи (сек)
POLL = 0.5                 # опрос живости сервера супервайзером (сек)
RETAINED_TTL_DAYS = 30     # TTL отложенных тулов (SAVED_TTL_MS)
# Старое имя файла кэша отложенных тулов (до п124, 2026-12-26):
# при старте мигрирует в mcp-config.jsonc (best effort)
LEGACY_RETAINED_NAME = 'harness.mcp.json'


def cold_retry_delay(failures):
    """Пауза (сек) перед попыткой после холодного провала №failures
    (failures — число провалов подряд, сервер ни разу не коннектился):
    2с × 4ᵏ⁻¹ (числа opencode resilience.ts); None — капитуляция
    (failures >= COLD_ATTEMPTS)."""
    if failures >= COLD_ATTEMPTS:
        return None
    return float(COLD_BACKOFF[failures - 1]) if failures > 0 else 0.0


def lost_retry_delay(failures):
    """Пауза (сек) перед реконнектом после потери связи №failures:
    1/2/4/8 с, потолок 10 (числа opencode resilience.ts)."""
    return min(float(2 ** (failures - 1)), float(LOST_BACKOFF_CAP))


class McpError(Exception):
    """Ошибка MCP: JSON-RPC error от сервера, таймаут или потеря
    соединения."""


class _McpSpec:
    """Конфиг MCP-сервера клиента; name и _lock — пряыми (п154 R0902)."""

    def __init__(self, command, env, cwd, call_timeout, on_tools_changed):
        self.command = command
        self.env = env
        self.cwd = cwd
        self.call_timeout = call_timeout
        self.on_tools_changed = on_tools_changed


class _McpConn:
    """Соединение/процесс клиента (п154 R0902)."""

    def __init__(self):
        self.proc = None
        self.dead = False
        self.closed = False


class _McpIO:
    """Тулы и очередь запросов клиента (п154 R0902)."""

    def __init__(self):
        self.tools_lock = threading.Lock()   # сериализация tools/list
        self.next_id = 0
        self.pending = {}      # id запроса → Queue для ответа
        self.tools = []        # тулы последнего tools/list


class McpClient:
    """Один процесс MCP-сервера: stdio + JSON-RPC. Потокобезопасен:
    вызовы из цикла харнеса и обновление списка по list_changed
    (отдельный поток) могут идти параллельно — у каждого запроса
    своя очередь по id."""

    def __init__(self, name, command, opts=None):
        self.name = str(name)
        # Хвост опций — холдер McpClientOpts (п155 R0917).
        opts = opts or McpClientOpts()
        # Группировка атрибутов (п154 R0902): конфиг → _spec, соединение
        # → _conn, тулы/очередь → _io; name и _lock — пряыми.
        self._spec = _McpSpec([str(item) for item in command],
                              dict(opts.env or {}), opts.cwd,
                              float(opts.call_timeout or 0),
                              opts.on_tools_changed)
        self._lock = threading.Lock()
        self._conn = _McpConn()
        self._io = _McpIO()

    # ---- жизненный цикл ------------------------------------------------

    def start(self):
        """Spawn процесса + handshake + tools/list. McpError — отказ
        запуска (сервер не стартовал/умер на handshake): процесс
        добит, состояние чистое."""
        with self._lock:
            if self._conn.proc is not None:
                raise McpError(f'mcp {self.name}: уже запущен')
        env = dict(os.environ)
        env.update(self._spec.env)
        kwargs = {}
        if sys.platform != 'win32':
            # группа процессов — killpg при добивании (паттерн shell)
            kwargs['start_new_session'] = True
        # Сервер — console-app: detached-демону без CREATE_NO_WINDOW
        # каждый спавн всплывало окно (тот же класс, что
        # harness_tools._NO_WINDOW; на POSIX 0 — no-op)
        kwargs['creationflags'] = harness_tools._NO_WINDOW
        try:
            # сервер-процесс живёт в self._conn.proc (убивается при close) —
            # «with» закрыл бы цикл жизни раньше
            self._conn.proc = subprocess.Popen(  # pylint: disable=consider-using-with
                self._spec.command, cwd=self._spec.cwd, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, **kwargs)
        except OSError as e:
            raise McpError(
                f'mcp {self.name}: не удалось запустить сервер: {e}') from e
        self._conn.dead = False
        self._conn.closed = False
        proc = self._conn.proc
        for target, label in ((self._read_stdout, 'out'),
                              (self._read_stderr, 'err')):
            thread = threading.Thread(target=target, args=(proc,),
                                      daemon=True, name=f'mcp-{self.name}-{label}')
            thread.start()
        try:
            self._handshake()
            self._list_tools()
        except McpError:
            self.stop()
            raise

    def stop(self):
        """Остановить сервер: EOF на stdin → terminate → добивание
        дерева (паттерн shell). Идемпотентна."""
        self._conn.closed = True
        proc = self._conn.proc
        if proc is None:
            return
        self._conn.proc = None
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()   # EOF: сервер обычно уходит сам
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=STOP_GRACE)
            except subprocess.TimeoutExpired:
                harness_tools._kill_tree(proc)
                try:
                    proc.wait(timeout=STOP_GRACE)
                except subprocess.TimeoutExpired:
                    get_logger().warning(
                        'mcp %s: процесс не дожил до добивания (pid=%s)',
                        self.name, proc.pid)

    @property
    def alive(self):
        """Сервер жив (процесс запущен и не мёртв, соединение цела)."""
        return (not self._conn.dead and self._conn.proc is not None
                and self._conn.proc.poll() is None)

    @property
    def tools(self):
        """Тулы последнего tools/list (список dict: name/description/
        inputSchema — как отдал сервер)."""
        return list(self._io.tools)

    # ---- публичный вызов --------------------------------------------------

    def call_tool(self, name, arguments=None):
        """tools/call: потолок — call_timeout (0 — без потолка).
        Результат — dict от сервера (isError/content интерпретирует
        вызывающая сторона — фаза 3); McpError — ошибка соединения/
        таймаут/JSON-RPC error."""
        timeout = self._spec.call_timeout if self._spec.call_timeout > 0 else None
        params = {'name': str(name), 'arguments': arguments or {}}
        return self._request('tools/call', params, timeout=timeout)

    # ---- handshake и список тулов ----------------------------------------

    def _handshake(self):
        result = self._request('initialize', {
            'protocolVersion': PROTOCOL_VERSION,
            'capabilities': {},
            'clientInfo': {'name': 'tg-cli', 'version': __version__},
        }, timeout=HANDSHAKE_TIMEOUT)
        version = (result or {}).get('protocolVersion') \
            if isinstance(result, dict) else None
        if version != PROTOCOL_VERSION:
            # принимаем как есть (решение плана): расхождение —
            # предупреждение в лог, не разрыв
            get_logger().warning(
                'mcp %s: protocolVersion сервера=%s (клиент предложил '
                '%s) — принимаем как есть', self.name, version,
                PROTOCOL_VERSION)
        self._notify('notifications/initialized')

    def _list_tools(self):
        """tools/list с пагинацией (nextCursor — решение плана):
        результат — в self._io.tools. Под локом: старт и обновление по
        list_changed могут идти параллельно — без сериализации
        ответы переплутываются и последним записывается устаревший
        список (гонка поймана полным прогоном тестов)."""
        with self._io.tools_lock:
            tools = []
            cursor = None
            while True:
                params = {'cursor': cursor} if cursor else None
                result = self._request('tools/list', params,
                                       timeout=HANDSHAKE_TIMEOUT)
                if not isinstance(result, dict):
                    raise McpError(
                        f'mcp {self.name}: tools/list — неожиданный ответ')
                batch = result.get('tools')
                if isinstance(batch, list):
                    tools.extend(tool for tool in batch if isinstance(tool, dict))
                cursor = result.get('nextCursor')
                if not cursor:
                    break
            self._io.tools = tools

    def _refresh_tools(self):
        """tools/list_changed: перезапрос списка (отдельный поток —
        reader не блокируем; параллельно с вызовами безопасно: у
        каждого запроса своя очередь по id). Успех — callback
        (менеджер пересобирает схемы демона; схемы текущего хода не
        меняются — список читается на старте следующего)."""
        try:
            self._list_tools()
        except McpError as e:
            get_logger().warning('mcp %s: обновление списка тулов не '
                                 'удалось: %s', self.name, e)
            return
        if self._spec.on_tools_changed is not None:
            try:
                self._spec.on_tools_changed(self)
            except Exception as e:   # callback — чужой код, не роняем поток
                get_logger().warning('mcp %s: сбой callback обновления '
                                     'схем: %s', self.name, e)

    # ---- транспорт JSON-RPC ------------------------------------------------

    def _send(self, msg):
        """Запись сообщения в stdin процесса (посрочно UTF-8, \\n —
        разграничение). Обрыв — состояние «соединение потеряно»."""
        proc = self._conn.proc
        if proc is None or proc.stdin is None or proc.stdin.closed:
            raise McpError(f'mcp {self.name}: соединение потеряно')
        try:
            data = json.dumps(msg, ensure_ascii=False) + '\n'
            proc.stdin.write(data.encode('utf-8'))
            proc.stdin.flush()
        except (OSError, ValueError) as e:
            self._on_dead(proc)
            raise McpError(
                f'mcp {self.name}: запись серверу не удалась: {e}') from e

    def _notify(self, method, params=None):
        msg = {'jsonrpc': '2.0', 'method': method}
        if params is not None:
            msg['params'] = params
        self._send(msg)

    def _request(self, method, params, timeout):
        """Запрос с id: ожидание ответа до timeout сек (None — без
        потолка). McpError — JSON-RPC error/таймаут/потеря связи."""
        with self._lock:
            if self._conn.dead:
                raise McpError(f'mcp {self.name}: соединение потеряно')
            self._io.next_id += 1
            rid = self._io.next_id
            q = queue.Queue()
            self._io.pending[rid] = q
        msg = {'jsonrpc': '2.0', 'id': rid, 'method': method}
        if params is not None:
            msg['params'] = params
        try:
            self._send(msg)
        except McpError:
            with self._lock:
                self._io.pending.pop(rid, None)
            raise
        try:
            resp = q.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._io.pending.pop(rid, None)
            raise McpError(f'mcp {self.name}: {method} не ответил за '
                           f'{timeout:g} с') from None
        if resp is None:
            raise McpError(f'mcp {self.name}: соединение потеряно')
        err = resp.get('error')
        if isinstance(err, dict):
            raise McpError(f'mcp {self.name}: {method}: '
                           f'{err.get("message") or err}')
        return resp.get('result')

    # ---- reader-потоки -----------------------------------------------------

    def _read_stdout(self, proc):
        """Reader stdout: построчный JSON-RPC. Ответы по id — в
        очереди ожидающих; уведомления — в лог/list_changed."""
        log = get_logger()
        while True:
            raw = proc.stdout.readline()
            if not raw:
                break                       # EOF: сервер умер
            line = raw.decode('utf-8', 'replace').strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                log.warning('mcp %s: мусор в stdout (не JSON): %.100s',
                            self.name, line)
                continue
            if not isinstance(msg, dict):
                log.warning('mcp %s: не-объект в stdout: %.100s',
                            self.name, line)
                continue
            if 'id' in msg and ('result' in msg or 'error' in msg):
                try:
                    rid = int(msg['id'])
                except (TypeError, ValueError):
                    log.warning('mcp %s: ответ с нечисловым id: %.100s',
                                self.name, line)
                    continue
                with self._lock:
                    q = self._io.pending.pop(rid, None)
                if q is not None:
                    q.put(msg)
                # ответа-ожидания нет: поздний/чужой — в лог
                else:
                    log.debug('mcp %s: ответ без ожидания (id=%s)',
                              self.name, rid)
                continue
            method = msg.get('method')
            if method == 'notifications/tools/list_changed':
                threading.Thread(target=self._refresh_tools, daemon=True,
                                 name=f'mcp-{self.name}-refresh').start()
            else:
                log.debug('mcp %s: уведомление: %s', self.name, method)
        self._on_dead(proc)

    def _read_stderr(self, proc):
        """Reader stderr: строки в лог (stdout занят протоколом)."""
        log = get_logger()
        while True:
            raw = proc.stderr.readline()
            if not raw:
                break
            line = raw.decode('utf-8', 'replace').rstrip()
            if line:
                log.info('mcp %s stderr: %.200s', self.name, line)

    def _on_dead(self, proc):
        """Соединение потеряно: пометить мёртвыми и завалить всех
        ожидающих (штатная остановка — не пугаем никого)."""
        if self._conn.closed:
            return
        with self._lock:
            if self._conn.dead:
                return
            self._conn.dead = True
            pendings = list(self._io.pending.values())
            self._io.pending.clear()
        for q in pendings:
            q.put(None)
        get_logger().warning('mcp %s: соединение потеряно '
                             '(сервер умер, pid=%s)', self.name,
                             getattr(proc, 'pid', None))


# ---- имена тулов модели (фаза 3) ------------------------------------------------

def sanitize_name(name):
    """Санитизация имени сервера/тула (opencode runtime.ts
    normalizedName): всё кроме [a-zA-Z0-9_-] → «_»."""
    return re.sub(r'[^a-zA-Z0-9_-]', '_', str(name))


def mcp_tool_name(server, tool):
    """Имя тула для модели: mcp__<сервер>__<тул> (план, решение 2).
    Разделитель — двойное подчёркивание: префикс изолирует
    MCP-пространство от встроенных тулов и даёт диспетчеру гейт;
    одиночный «_» коллидирует (сервер foo + тул bar_baz ≡ сервер
    foo_bar + тул baz). Имя длиннее MCP_NAME_MAX — усечка с
    хвостом-хэшем (страховка: у opencode лимита нет, но он
    мультипровайдерный)."""
    full = (MCP_TOOL_PREFIX + sanitize_name(server) + '__'
            + sanitize_name(tool))
    if len(full) > MCP_NAME_MAX:
        tail = hashlib.sha256(full.encode('utf-8')).hexdigest()[:8]
        full = full[:MCP_NAME_MAX - 9] + '_' + tail
    return full


def result_text(result):
    """Результат tools/call → текст для модели (фаза 3): text-блоки
    склеиваются переносами; не-текст (картинки и прочее) — не
    поддерживается (отсрочка фазы 5: tool-сообщения OpenAI API
    текстовые). Возвращает (текст, флаг не-текста)."""
    if not isinstance(result, dict):
        return '', result is not None
    blocks = result.get('content')
    if blocks is None:
        return '', False
    texts = []
    nontext = False
    if isinstance(blocks, list):
        for block in blocks:
            if (isinstance(block, dict) and block.get('type') == 'text'
                    and isinstance(block.get('text'), str)):
                texts.append(block['text'])
            else:
                nontext = True
    else:
        nontext = True
    return '\n'.join(texts), nontext


class _McpCfg:
    """Контекст/конфиг MCP-менеджера; _log — прямым (п154 R0902)."""

    def __init__(self, call_timeout, workdir, base, sink, started_at):
        self.call_timeout = call_timeout
        self.workdir = workdir
        self.base = base                  # встроенные схемы (копия)
        self.sink = sink                  # список демона (тот же объект)
        self.started_at = started_at      # окно grace хода


class _McpReg:
    """Реестр серверов/клиентов + отложенные тулы и лок (п154 R0902)."""

    def __init__(self, servers, retained_path):
        self.servers = servers
        self.retained_path = retained_path   # файл отложенных тулов
        self.retained = {}     # сервер → тулы последнего удачного списка
        self.clients = {}      # сервер → McpClient (живые соединения)
        self.states = {}       # сервер → состояние для status/grace
        self.registry = {}     # имя модели → (сервер, клиент|None, тул)
        self.lock = threading.Lock()   # _clients/_states/_retained


class _McpConc:
    """Потоки/синхронизация жизненного цикла (п154 R0902)."""

    def __init__(self):
        self.sync_lock = threading.Lock()    # сериализация _sync
        self.stop = threading.Event()
        self.threads = {}      # сервер → поток-супервайзер


class McpManager:
    """MCP-серверы харнеса (HARNESS.md «MCP: план поддержки»,
    фазы 3-4): клиенты настроенных серверов, схемы тулов в формате
    OpenAI function calling (inputSchema сервера — уже JSON Schema,
    передаётся как есть), реестр имён для диспетчера.

    Живучесть (фаза 4): подключение серверов — параллельные потоки-
    супервайзеры (асинхронный старт; ход ждёт новые серверы grace'ом
    wait_grace — до 2 с от старта демона); отказ холодного старта —
    backoff 2с × 4ⁿ, 6 попыток и капитуляция; потеря связи —
    реконнект 1/2/4/8 с, потолок 10. Отложенные тулзы (retained):
    удачный tools/list сохраняется в mcp-config.jsonc рядом с
    конфигом (JSONC; п124 2026-12-26 — переименование из
    harness.mcp.json, миграция при старте; TTL 30 дней) и читается
    при старте ДО соединений — схемы доступны
    сразу, даже если сервер лежит; вызов неподключённого сервера —
    честная ошибка модели, не падение хода.

    Синхронизация схем: демон передаёт свою КОПИЮ списка схем
    (модульный HARNESS_TOOL_SCHEMAS не мутируем — тесты его
    импортируют); менеджер заменяет записи в месте (sink[:] = ...) —
    харнес читает список каждый ход, изменения между ходами видны
    модели. Отказ сервера не останавливает остальные."""

    def __init__(self, servers, opts=None):
        # Хвост опций — холдер McpManagerOpts (п155 R0917).
        opts = opts or McpManagerOpts()
        # Группировка атрибутов (п154 R0902): конфиг → _cfg, реестр/
        # отложенные тулы → _reg, потоки/синхронизация → _conc; _log —
        # прямым (горячий). Значения и комментарии — дословно в холдерах.
        self._cfg = _McpCfg(float(opts.call_timeout or 0), opts.workdir,
                            list(opts.base_schemas or []), opts.sink,
                            time.time())
        self._reg = _McpReg({str(k): dict(value or {})
                             for k, value in (servers or {}).items()},
                            opts.retained_path)
        self._conc = _McpConc()
        self._log = get_logger()
        self._load_retained()
        # схемы из отложенных тулов — сразу (даже до первого старта)
        self._sync()

    # ---- жизненный цикл ------------------------------------------------

    def start_all(self):
        """Запустить настроенные серверы: потоки подключения —
        параллельно с основным циклом демона (фаза 4 — асинхронно;
        первый ход ждёт новые серверы grace'ом wait_grace).
        disabled — пропуск; отказ — backoff-повторы супервайзера,
        остальные серверы стартуют независимо."""
        for name in sorted(self._reg.servers):
            if self._reg.servers[name].get('disabled'):
                self._log.info('mcp %s: disabled — не запускаем', name)
                continue
            with self._reg.lock:
                self._reg.states[name] = {'status': 'connecting', 'tools': 0,
                                      'attempts': 0, 'error': None}
            thread = threading.Thread(target=self._supervise, args=(name,),
                                      daemon=True, name=f'mcp-{name}-sup')
            self._conc.threads[name] = thread
            thread.start()
        self._sync()

    def stop_all(self):
        """Остановить всех MCP-дочек (стоп/рестарт демона — иначе
        сироты при дренаже; паттерн — как у shell-инструмента).
        Супервайзеры гасятся ПЕРВЫМИ: убитый сервер не восстёт."""
        self._conc.stop.set()
        for thread in self._conc.threads.values():
            # супервайзер может висеть на handshake (до 10 с) —
            # даём ему дойти до проверки _stop и добить своего ребёнка
            thread.join(timeout=HANDSHAKE_TIMEOUT + STOP_GRACE)
        self._conc.threads.clear()
        with self._reg.lock:
            clients = list(self._reg.clients.values())
            self._reg.clients.clear()
            for st in self._reg.states.values():
                st['status'] = 'stopped'
        for client in clients:
            client.stop()
            # аудит-запись: какой сервер погашен при дренаже/рестарте
            # (иначе останов молчал — проверка живого цикла по логам
            # невозможна; команда владельца 2026-12-19)
            self._log.info('mcp %s: остановлен', client.name)
        self._sync()

    def wait_grace(self):
        """Grace хода (фаза 4): ждать серверы с идущей ПЕРВОЙ попыткой
        подключения, пока не истечёт окно GRACE от старта менеджера
        (суммарно, не на каждый сервер). На backoff-повторах и
        серверах с отложенными схемами не ждём — медленный сервер не
        блокирует сессию (число — opencode STARTUP_GRACE_MS)."""
        deadline = self._cfg.started_at + GRACE
        while not self._conc.stop.is_set():
            remain = deadline - time.time()
            if remain <= 0:
                return
            with self._reg.lock:
                pending = any(st.get('status') == 'connecting'
                              and st.get('attempts', 0) <= 1
                              for st in self._reg.states.values())
            if not pending:
                return
            self._conc.stop.wait(min(remain, 0.05))

    def _supervise(self, name):
        """Жизненный цикл сервера (поток): холодные попытки (до
        COLD_ATTEMPTS, backoff 2с × 4ⁿ, затем капитуляция) и
        реконнект после потери связи (1/2/4/8 с, потолок 10).
        Между попытками схемы закрыты отложенными тулзами — модель
        инструменты не теряет."""
        ever_connected = False
        cold_failures = 0     # холодные провалы подряд (ни разу жив)
        lost_failures = 0     # потери связи после подключения
        attempt_no = 0
        while not self._conc.stop.is_set():
            client = self._reg.clients.get(name)
            if client is not None and client.alive:
                if self._conc.stop.wait(POLL):
                    break
                continue
            # сервера нет (или он мёртв) — (ре)подключение
            if client is not None:
                # потеря связи — провал №N для backoff реконнекта
                # (1/2/4/8 с, потолок 10); неудачная попытка
                # реконнекта увеличивает счётчик тем же
                lost_failures += 1
                self._drop_dead_client(name, client)
            # пауза перед попыткой: расписание — _retry_delay;
            # None — капитуляция (холодные попытки исчерпаны)
            delay = self._retry_delay(name, ever_connected,
                                      cold_failures, lost_failures)
            if delay is None:
                break
            if delay > 0 and self._conc.stop.wait(delay):
                break
            # попытка: spawn + handshake + tools/list
            attempt_no += 1
            srv = self._reg.servers[name]
            self._set_state(name,
                            status=('reconnecting' if ever_connected
                                    else 'connecting'),
                            attempts=attempt_no, error=None)
            client = McpClient(name, srv.get('command') or [],
                               opts=McpClientOpts(
                                   env=srv.get('env'),
                                   cwd=self._resolve_cwd(srv.get('cwd')),
                                   call_timeout=self._cfg.call_timeout,
                                   on_tools_changed=self._on_tools_changed))
            try:
                client.start()
            except Exception as e:   # попытка — произвольный код детей;
                # супервайзер не имеет права умереть: любой сбой —
                # провал попытки (backoff повторит). Статус: холодный
                # провал — failed (повторы не держат grace), провал
                # реконнекта — reconnecting
                if ever_connected:
                    lost_failures += 1
                else:
                    cold_failures += 1
                self._log.warning('mcp %s: запуск не удался: %s', name, e)
                self._set_state(
                    name, error=str(e),
                    status=('reconnecting' if ever_connected
                            else 'failed'))
                continue
            if self._conc.stop.is_set():
                client.stop()
                break
            # успех: связь установлена, отложенные тулзы свежи
            with self._reg.lock:
                self._reg.clients[name] = client
            ever_connected = True
            cold_failures = 0
            lost_failures = 0
            self._save_retained(name, client.tools)
            self._set_state(name, status='connected', error=None,
                            tools=len(client.tools))
            self._log.info('mcp %s: запущен, тулов=%d', name,
                           len(client.tools))
            self._sync()

    def _drop_dead_client(self, name, client):
        """Потеря связи: остановить клиента, убрать из реестра, статус
        reconnecting, лог, синхронизация схем. Счётчик провалов связи
        увеличивает вызывающий. Перенос дословный из _supervise."""
        client.stop()
        with self._reg.lock:
            self._reg.clients.pop(name, None)
        self._set_state(name, status='reconnecting')
        self._log.warning('mcp %s: связь потеряна — переподключаемся',
                          name)
        self._sync()

    def _retry_delay(self, name, ever_connected, cold_failures,
                     lost_failures):
        """Пауза перед попыткой: холодный старт — 2с × 4ⁿ (капитуляция
        после COLD_ATTEMPTS); реконнект после потери связи — 1/2/4/8 с,
        потолок 10. None — холодные попытки исчерпаны, капитуляция
        (статус failed ставится здесь). Перенос дословный из _supervise."""
        if ever_connected:
            return lost_retry_delay(lost_failures)
        delay = cold_retry_delay(cold_failures)
        if delay is None:
            self._set_state(
                name, status='failed',
                error=('попыток исчерпано — капитуляция до правки '
                       'конфига и рестарта демона'))
            self._log.warning('mcp %s: попыток холодного старта '
                              'исчерпано (%s) — капитуляция',
                              name, COLD_ATTEMPTS)
        return delay

    def _set_state(self, name, **fields):
        """Обновить состояние сервера (под локом)."""
        with self._reg.lock:
            st = self._reg.states.setdefault(name, {})
            st.update(fields)

    def status(self):
        """Состояние серверов для agent status (фаза 4): {сервер:
        {status, tools}}; status: connected/connecting/failed/
        reconnecting/stopped; tools — тулов в реестре (живые или
        отложенные)."""
        with self._reg.lock:
            counts = {}
            for server, _client, _tool in self._reg.registry.values():
                counts[server] = counts.get(server, 0) + 1
            return {name: {'status': st.get('status', 'connecting'),
                           'tools': counts.get(name, 0)}
                    for name, st in sorted(self._reg.states.items())}

    def _on_tools_changed(self, client):
        """Уведомление клиента о tools/list_changed: обновить
        отложенные тулзы и пересобрать схемы в копии демона
        (текущий ход не трогаем — список читается на старте
        следующего)."""
        self._log.info('mcp %s: список тулов изменился — обновляем схемы',
                       client.name)
        self._save_retained(client.name, client.tools)
        self._sync()

    def _resolve_cwd(self, cwd):
        """cwd сервера (семантика конфига): абсолютный — как есть;
        относительный — от harness.workdir; не задан — None (текущий
        каталог демона)."""
        if not cwd:
            return None
        if os.path.isabs(cwd) or not self._cfg.workdir:
            return cwd
        return os.path.join(self._cfg.workdir, cwd)

    # ---- схемы и реестр ---------------------------------------------------

    def _build(self):
        """Схемы тулов: живые тулы подключённых клиентов, иначе
        отложенные (сервер лежит — схема модели видна, вызов даст
        честную ошибку); inputSchema — как есть; детерминированный
        порядок (серверы отсортированы, тулы — в порядке tools/list);
        коллизия имён (санитизация сливает разных серверов) —
        предупреждение в лог, тул пропускается (первый выиграл)."""
        with self._reg.lock:
            clients = dict(self._reg.clients)
            retained = dict(self._reg.retained)
        schemas = []
        registry = {}
        for name in sorted(self._reg.servers):
            if self._reg.servers[name].get('disabled'):
                continue    # отключённый сервер: схемы из отложенных
                # тулзов не воскрешаем (семантика disabled — как в фазе 3)
            client = clients.get(name)
            if client is not None and client.alive:
                tools, src = client.tools, client
            elif name in retained:
                tools, src = retained[name], None
            else:
                continue    # нет живого соединения и отложенных тулов
            for tool in tools:
                tname = tool.get('name')
                if not isinstance(tname, str) or not tname.strip():
                    continue
                full = mcp_tool_name(name, tname)
                if full in registry:
                    self._log.warning('mcp %s: коллизия имени тула (%s) — '
                                      'тул пропущен', name, full)
                    continue
                desc = tool.get('description')
                schema = tool.get('inputSchema')
                schemas.append({
                    'type': 'function',
                    'function': {
                        'name': full,
                        'description': (desc if isinstance(desc, str)
                                        and desc.strip()
                                        else '(без описания)'),
                        'parameters': schema if isinstance(schema, dict)
                        else {'type': 'object', 'properties': {}}}})
                registry[full] = (name, src, tname)
        return schemas, registry

    def _sync(self):
        """Пересобрать схемы и заменить записи в копии демона
        (in-place: харнес держит тот же список). Под локом:
        супервайзеры синхронизируются параллельно — реестр и sink
        должны обновиться согласованно."""
        with self._conc.sync_lock:
            schemas, registry = self._build()
            self._reg.registry = registry
            if self._cfg.sink is not None:
                self._cfg.sink[:] = self._cfg.base + schemas

    @property
    def tool_count(self):
        """Число тулов в реестре (для диагностики/тестов)."""
        return len(self._reg.registry)

    @property
    def failed(self):
        """Серверы с отказом запуска (капитуляция или провал попытки;
        диагностика/статус)."""
        with self._reg.lock:
            return [name for name, st in sorted(self._reg.states.items())
                    if st.get('status') == 'failed']

    def resolve(self, full_name):
        """Диспетчер: имя модели → (сервер, клиент|None, тул-имя на
        сервере); None — такого тула нет. Клиент None — тул из
        отложенных (сервер не подключён)."""
        return self._reg.registry.get(full_name)

    # ---- отложенные тулзы (retained, фаза 4) ----------------------------------

    def _load_retained(self):
        """Читать отложенные тулзы при старте ДО соединений: схемы
        доступны сразу, даже если сервер лежит. Протухшие записи
        (TTL RETAINED_TTL_DAYS — число opencode) выбрасываются при
        чтении; битый файл/запись — предупреждение в лог.

        п124 (решение владельца 2026-12-26): файл — mcp-config.jsonc
        (JSONC — комментарии допустимы); старое имя harness.mcp.json
        мигрирует: если нового файла нет, а старый есть — содержимое
        переформатируется (indent; старый файл всегда писался
        плоским json.dumps — комментариев в нём не было) и переносится
        на новый путь. Сбой миграции — предупреждение в лог, чтение
        со старого файла (кэш не теряем)."""
        if not self._reg.retained_path:
            return
        path = Path(self._reg.retained_path)
        src = path
        legacy = path.with_name(LEGACY_RETAINED_NAME)
        if not path.exists() and legacy.is_file():
            try:
                data = jsonc.loads(legacy.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    raise ValueError('не объект')
                tmp = str(path) + '.tmp'
                Path(tmp).write_text(
                    json.dumps(data, ensure_ascii=False, indent=2),
                    encoding='utf-8')
                os.replace(tmp, str(path))
                legacy.unlink()
            except (OSError, ValueError) as e:
                self._log.warning('mcp: не удалось мигрировать файл '
                                  'отложенных тулов %s → %s: %s '
                                  '(читаю со старого)', legacy.name,
                                  path.name, e)
                src = legacy
        try:
            raw = jsonc.loads(src.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            self._log.warning('mcp: не удалось прочитать файл отложенных '
                              'тулов %s: %s', src, e)
            return
        if not isinstance(raw, dict):
            self._log.warning('mcp: мусор в файле отложенных тулов — '
                              'игнорируем')
            return
        cutoff = time.time() - RETAINED_TTL_DAYS * 86400
        out = {}
        for name, rec in raw.items():
            if not isinstance(rec, dict):
                continue
            ts = rec.get('ts')
            tools = rec.get('tools')
            if not (isinstance(ts, (int, float)) and ts >= cutoff
                    and isinstance(tools, list)):
                continue
            tools = [tool for tool in tools if isinstance(tool, dict)
                     and isinstance(tool.get('name'), str)
                     and tool['name'].strip()]
            if tools:
                out[str(name)] = tools
        self._reg.retained = out

    def _save_retained(self, name, tools):
        """Сохранить удачный tools/list сервера (отложенные тулзы:
        схемы переживут лежание сервера и рестарт демона). Запись —
        через tmp+replace (атомарно). Всё чтение-изменение-запись
        файла — под локом: два сервера, подключающихся одновременно
        (параллельные супервайзеры), иначе затёрли бы записи друг
        друга. Реестр в памяти обновляем сразу — схемы не должны
        зависеть от удачи записи файла.

        п124: файл — JSONC (mcp-config.jsonc). Запись — хирургическая
        (jsonc.sync_text: комментарии неизменённых фрагментов
        выживают — образец Config.save, п122); нет файла/мусор/
        несколько полей в одной строке — полная перезапись
        json.dumps (indent 2)."""
        if not self._reg.retained_path:
            return
        with self._reg.lock:
            self._reg.retained[str(name)] = tools
            try:
                path = Path(self._reg.retained_path)
                data = {}
                raw = None
                if path.is_file():
                    try:
                        raw = path.read_text(encoding='utf-8')
                        parsed = jsonc.loads(raw)
                        if isinstance(parsed, dict):
                            data = parsed
                    except (OSError, ValueError):
                        raw = None    # мусор — начинаем заново
                data[str(name)] = {'tools': tools, 'ts': time.time()}
                new_text = None
                if raw is not None:
                    try:
                        new_text, _added, _removed = jsonc.sync_text(
                            raw, data)
                    except (OSError, ValueError):
                        new_text = None   # правка недоступна — целиком
                if new_text is None:
                    new_text = json.dumps(data, ensure_ascii=False,
                                          indent=2)
                elif new_text == raw:
                    return    # без изменений — файл не трогаем
                tmp = str(path) + '.tmp'
                Path(tmp).write_text(new_text, encoding='utf-8')
                os.replace(tmp, str(path))
            except OSError as e:
                self._log.warning('mcp %s: не удалось сохранить отложенные '
                                  'тулзы: %s', name, e)

    # ---- вызов (для диспетчера) ----------------------------------------------

    def call(self, full_name, arguments, chat_id=None):
        """Вызов тула: аудит старт/готово/ошибка в logs.jsonl (образец
        shell-инструмента); результат — текст для модели (text-блоки;
        не-текст — отметка о неподдержке); isError/потеря связи/
        таймаут — CommandError: харнес превратит в строку для модели,
        цикл хода не падает."""
        entry = self._reg.registry.get(full_name)
        if entry is None:
            raise CommandError(f'неизвестный инструмент: {full_name}')
        server, client, tool_name = entry
        req = arguments if isinstance(arguments, dict) else {}
        # Отложенный тул лежащего сервера: честная ошибка модели
        # («сервер не подключён»), не падение хода (план, фаза 4)
        if client is None or not client.alive:
            self._log.info('harness mcp: ошибка чат=%s сервер=%s тул=%s '
                           'ошибка=сервер не подключён',
                           chat_id, server, tool_name)
            raise CommandError(
                f'mcp {server}/{tool_name}: сервер {server} не '
                'подключён — тул недоступен')
        # Старт — до исполнения: висящий тул иначе невидим в диагностике
        # (образец shell: инцидент 2026-12-18)
        self._log.info('harness mcp: старт чат=%s сервер=%s тул=%s',
                       chat_id, server, tool_name)
        try:
            result = client.call_tool(tool_name, req)
        except McpError as e:
            self._log.info('harness mcp: ошибка чат=%s сервер=%s тул=%s '
                           'ошибка=%s', chat_id, server, tool_name, e)
            raise CommandError(f'mcp {server}/{tool_name}: {e}') from e
        text, nontext = result_text(result)
        if isinstance(result, dict) and result.get('isError'):
            self._log.info('harness mcp: ошибка чат=%s сервер=%s тул=%s '
                           'ошибка=%s', chat_id, server, tool_name,
                           text[:200])
            raise CommandError(f'mcp {server}/{tool_name}: '
                               f'{text or "ошибка тула"}')
        if nontext:
            text = ((text + '\n') if text else '') + \
                '[сервер вернул не-текстовое содержимое — ' \
                'не поддерживается]'
        self._log.info('harness mcp: готово чат=%s сервер=%s тул=%s '
                       'символов=%d', chat_id, server, tool_name,
                       len(text))
        return text or '(пустой результат)'

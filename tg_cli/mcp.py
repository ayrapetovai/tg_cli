# -*- coding: utf-8 -*-
"""MCP-клиент: локальные серверы через stdio (HARNESS.md «MCP: план
поддержки», фаза 2).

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
"""

import json
import os
import queue
import subprocess
import sys
import threading

from . import __version__
from . import harness_tools
from .logging_setup import get_logger

PROTOCOL_VERSION = '2025-03-26'
HANDSHAKE_TIMEOUT = 10.0   # сек: handshake + tools/list (локальный spawn)
STOP_GRACE = 5.0           # сек на terminate перед добиванием дерева


class McpError(Exception):
    """Ошибка MCP: JSON-RPC error от сервера, таймаут или потеря
    соединения."""


class McpClient:
    """Один процесс MCP-сервера: stdio + JSON-RPC. Потокобезопасен:
    вызовы из цикла харнеса и обновление списка по list_changed
    (отдельный поток) могут идти параллельно — у каждого запроса
    своя очередь по id."""

    def __init__(self, name, command, env=None, cwd=None,
                 call_timeout=60.0):
        self.name = str(name)
        self.command = [str(c) for c in command]
        self.env = dict(env or {})
        self.cwd = cwd
        self.call_timeout = float(call_timeout or 0)
        self._proc = None
        self._dead = False
        self._closed = False
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending = {}      # id запроса → Queue для ответа
        self._tools = []        # тулы последнего tools/list

    # ---- жизненный цикл ------------------------------------------------

    def start(self):
        """Spawn процесса + handshake + tools/list. McpError — отказ
        запуска (сервер не стартовал/умер на handshake): процесс
        добит, состояние чистое."""
        with self._lock:
            if self._proc is not None:
                raise McpError(f'mcp {self.name}: уже запущен')
        env = dict(os.environ)
        env.update(self.env)
        kwargs = {}
        if sys.platform != 'win32':
            # группа процессов — killpg при добивании (паттерн shell)
            kwargs['start_new_session'] = True
        try:
            self._proc = subprocess.Popen(
                self.command, cwd=self.cwd, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, **kwargs)
        except OSError as e:
            raise McpError(
                f'mcp {self.name}: не удалось запустить сервер: {e}') from e
        self._dead = False
        self._closed = False
        proc = self._proc
        for target, label in ((self._read_stdout, 'out'),
                              (self._read_stderr, 'err')):
            t = threading.Thread(target=target, args=(proc,),
                                 daemon=True, name=f'mcp-{self.name}-{label}')
            t.start()
        try:
            self._handshake()
            self._list_tools()
        except McpError:
            self.stop()
            raise

    def stop(self):
        """Остановить сервер: EOF на stdin → terminate → добивание
        дерева (паттерн shell). Идемпотентна."""
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        self._proc = None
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
        return (not self._dead and self._proc is not None
                and self._proc.poll() is None)

    @property
    def tools(self):
        """Тулы последнего tools/list (список dict: name/description/
        inputSchema — как отдал сервер)."""
        return list(self._tools)

    # ---- публичный вызов --------------------------------------------------

    def call_tool(self, name, arguments=None):
        """tools/call: потолок — call_timeout (0 — без потолка).
        Результат — dict от сервера (isError/content интерпретирует
        вызывающая сторона — фаза 3); McpError — ошибка соединения/
        таймаут/JSON-RPC error."""
        timeout = self.call_timeout if self.call_timeout > 0 else None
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
        результат — в self._tools."""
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
                tools.extend(t for t in batch if isinstance(t, dict))
            cursor = result.get('nextCursor')
            if not cursor:
                break
        self._tools = tools

    def _refresh_tools(self):
        """tools/list_changed: перезапрос списка (отдельный поток —
        reader не блокируем; параллельно с вызовами безопасно: у
        каждого запроса своя очередь по id)."""
        try:
            self._list_tools()
        except McpError as e:
            get_logger().warning('mcp %s: обновление списка тулов не '
                                 'удалось: %s', self.name, e)

    # ---- транспорт JSON-RPC ------------------------------------------------

    def _send(self, msg):
        """Запись сообщения в stdin процесса (посрочно UTF-8, \\n —
        разграничение). Обрыв — состояние «соединение потеряно»."""
        proc = self._proc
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
            if self._dead:
                raise McpError(f'mcp {self.name}: соединение потеряно')
            self._next_id += 1
            rid = self._next_id
            q = queue.Queue()
            self._pending[rid] = q
        msg = {'jsonrpc': '2.0', 'id': rid, 'method': method}
        if params is not None:
            msg['params'] = params
        try:
            self._send(msg)
        except McpError:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        try:
            resp = q.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(rid, None)
            raise McpError(f'mcp {self.name}: {method} не ответил за '
                           f'{timeout:g} с')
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
                    q = self._pending.pop(rid, None)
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
        if self._closed:
            return
        with self._lock:
            if self._dead:
                return
            self._dead = True
            pendings = list(self._pending.values())
            self._pending.clear()
        for q in pendings:
            q.put(None)
        get_logger().warning('mcp %s: соединение потеряно '
                             '(сервер умер, pid=%s)', self.name,
                             getattr(proc, 'pid', None))

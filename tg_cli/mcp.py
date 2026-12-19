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
calling, реестр для диспетчера, аудит вызова в client.log.
"""

import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading

from . import __version__
from . import harness_tools
from .commands import CommandError
from .logging_setup import get_logger

PROTOCOL_VERSION = '2025-03-26'
HANDSHAKE_TIMEOUT = 10.0   # сек: handshake + tools/list (локальный spawn)
STOP_GRACE = 5.0           # сек на terminate перед добиванием дерева
MCP_TOOL_PREFIX = 'mcp__'  # префикс имён тулов модели: изолирует
                           # MCP-пространство от встроенных тулов и
                           # даёт диспетчеру гейт (план, решение 2)
MCP_NAME_MAX = 64          # потолок длины имени тула модели


class McpError(Exception):
    """Ошибка MCP: JSON-RPC error от сервера, таймаут или потеря
    соединения."""


class McpClient:
    """Один процесс MCP-сервера: stdio + JSON-RPC. Потокобезопасен:
    вызовы из цикла харнеса и обновление списка по list_changed
    (отдельный поток) могут идти параллельно — у каждого запроса
    своя очередь по id."""

    def __init__(self, name, command, env=None, cwd=None,
                 call_timeout=60.0, on_tools_changed=None):
        self.name = str(name)
        self.command = [str(c) for c in command]
        self.env = dict(env or {})
        self.cwd = cwd
        self.call_timeout = float(call_timeout or 0)
        self._on_tools_changed = on_tools_changed
        self._proc = None
        self._dead = False
        self._closed = False
        self._lock = threading.Lock()
        self._tools_lock = threading.Lock()   # сериализация tools/list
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
        результат — в self._tools. Под локом: старт и обновление по
        list_changed могут идти параллельно — без сериализации
        ответы переплутываются и последним записывается устаревший
        список (гонка поймана полным прогоном тестов)."""
        with self._tools_lock:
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
        каждого запроса своя очередь по id). Успех — callback
        (менеджер пересобирает схемы демона; схемы текущего хода не
        меняются — список читается на старте следующего)."""
        try:
            self._list_tools()
        except McpError as e:
            get_logger().warning('mcp %s: обновление списка тулов не '
                                 'удалось: %s', self.name, e)
            return
        if self._on_tools_changed is not None:
            try:
                self._on_tools_changed(self)
            except Exception as e:   # callback — чужой код, не роняем поток
                get_logger().warning('mcp %s: сбой callback обновления '
                                     'схем: %s', self.name, e)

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
        for b in blocks:
            if (isinstance(b, dict) and b.get('type') == 'text'
                    and isinstance(b.get('text'), str)):
                texts.append(b['text'])
            else:
                nontext = True
    else:
        nontext = True
    return '\n'.join(texts), nontext


class McpManager:
    """MCP-серверы харнеса (HARNESS.md «MCP: план поддержки», фаза 3):
    клиенты настроенных серверов, схемы тулов в формате OpenAI
    function calling (inputSchema сервера — уже JSON Schema,
    передаётся как есть), реестр имён для диспетчера.

    Синхронизация схем: демон передаёт свою КОПИЮ списка схем
    (модульный HARNESS_TOOL_SCHEMAS не мутируем — тесты его
    импортируют); менеджер заменяет записи в месте (sink[:] = ...) —
    харнес читает список каждый ход, изменения между ходами видны
    модели. Отказ сервера не останавливает остальные. Фаза 4:
    асинхронный старт с grace, backoff переподключения, отложенные
    тулзы."""

    def __init__(self, servers, call_timeout=60.0, workdir=None,
                 base_schemas=None, sink=None):
        self._servers = {str(k): dict(v or {})
                         for k, v in (servers or {}).items()}
        self._call_timeout = float(call_timeout or 0)
        self._workdir = workdir
        self._base = list(base_schemas or [])   # встроенные схемы (копия)
        self._sink = sink                       # список демона (тот же объект)
        self._clients = {}    # сервер → McpClient (только запущенные)
        self._failed = []     # серверы с отказом запуска (диагностика)
        self._registry = {}   # имя модели → (сервер, клиент, тул-имя)
        self._log = get_logger()

    # ---- жизненный цикл ------------------------------------------------

    def start_all(self):
        """Запустить все настроенные серверы (фаза 3 — синхронно;
        асинхронный старт с grace — фаза 4). disabled — пропуск;
        отказ запуска — предупреждение в лог, остальные стартуют."""
        for name in sorted(self._servers):
            srv = self._servers[name]
            if srv.get('disabled'):
                self._log.info('mcp %s: disabled — не запускаем', name)
                continue
            client = McpClient(name, srv.get('command') or [],
                               env=srv.get('env'),
                               cwd=self._resolve_cwd(srv.get('cwd')),
                               call_timeout=self._call_timeout,
                               on_tools_changed=self._on_tools_changed)
            try:
                client.start()
            except McpError as e:
                self._failed.append(name)
                self._log.warning('mcp %s: запуск не удался: %s',
                                  name, e)
                continue
            self._clients[name] = client
            self._log.info('mcp %s: запущен, тулов=%d', name,
                           len(client.tools))
        self._sync()

    def stop_all(self):
        """Остановить всех MCP-дочек (стоп/рестарт демона — иначе
        сироты; паттерн — как у shell-инструмента)."""
        for client in self._clients.values():
            client.stop()
        self._clients.clear()
        self._failed.clear()
        self._registry.clear()
        self._sync()

    def _on_tools_changed(self, client):
        """Уведомление клиента о tools/list_changed: пересобрать
        схемы в копии демона (текущий ход не трогаем — список
        читается на старте следующего)."""
        self._log.info('mcp %s: список тулов изменился — обновляем схемы',
                       client.name)
        self._sync()

    def _resolve_cwd(self, cwd):
        """cwd сервера (семантика конфига): абсолютный — как есть;
        относительный — от harness.workdir; не задан — None (текущий
        каталог демона)."""
        if not cwd:
            return None
        if os.path.isabs(cwd) or not self._workdir:
            return cwd
        return os.path.join(self._workdir, cwd)

    # ---- схемы и реестр ---------------------------------------------------

    def _build(self):
        """Схемы тулов: inputSchema сервера — как есть; детерминированный
        порядок (серверы отсортированы, тулы — в порядке tools/list);
        коллизия имён (санитизация сливает разных серверов) —
        предупреждение в лог, тул пропускается (первый выиграл)."""
        schemas = []
        registry = {}
        for name in sorted(self._clients):
            client = self._clients[name]
            for tool in client.tools:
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
                registry[full] = (name, client, tname)
        return schemas, registry

    def _sync(self):
        """Пересобрать схемы и заменить записи в копии демона
        (in-place: харнес держит тот же список)."""
        schemas, registry = self._build()
        self._registry = registry
        if self._sink is not None:
            self._sink[:] = self._base + schemas

    @property
    def tool_count(self):
        """Число тулов в реестре (для диагностики/статуса)."""
        return len(self._registry)

    @property
    def failed(self):
        """Серверы с отказом запуска (диагностика; статус — фаза 4)."""
        return list(self._failed)

    def resolve(self, full_name):
        """Диспетчер: имя модели → (сервер, клиент, тул-имя на
        сервере); None — такого тула нет."""
        return self._registry.get(full_name)

    # ---- вызов (для диспетчера) ----------------------------------------------

    def call(self, full_name, arguments, chat_id=None):
        """Вызов тула: аудит старт/готово/ошибка в client.log (образец
        shell-инструмента); результат — текст для модели (text-блоки;
        не-текст — отметка о неподдержке); isError/потеря связи/
        таймаут — CommandError: харнес превратит в строку для модели,
        цикл хода не падает."""
        entry = self._registry.get(full_name)
        if entry is None:
            raise CommandError(f'неизвестный инструмент: {full_name}')
        server, client, tool_name = entry
        req = arguments if isinstance(arguments, dict) else {}
        # Старт — до исполнения: висящий тул иначе невидим в диагностике
        # (образец shell: инцидент 2026-12-18)
        self._log.info('harness mcp: старт чат=%s сервер=%s тул=%s',
                       chat_id, server, tool_name)
        try:
            result = client.call_tool(tool_name, req)
        except McpError as e:
            self._log.info('harness mcp: ошибка чат=%s сервер=%s тул=%s '
                           'ошибка=%s', chat_id, server, tool_name, e)
            raise CommandError(f'mcp {server}/{tool_name}: {e}')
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

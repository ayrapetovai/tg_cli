"""Агент-демон: постоянная сессия в чате + сокет-канал для LLM-клиентов.

Архитектура (решения владельца, 2026-12-17):
  * «agent serve --detach» поднимает detached-демон (чистый Python,
    кроссплатформенно: Windows — DETACHED_PROCESS + новая группа
    процесса, Unix — новая сессия);
  * демон держит цикл опроса Telegram И состояние сессии в памяти:
    inbox, cursor, метка ответа; баны/счётчики хак-попыток,
    незнакомцы и очередь отложенной отправки переживают рестарт —
    демон писатель реестра runtime.db (п108.2, решение владельца
    2026-12-25); inbox/cursor — только память (аудит сообщений —
    chat_history.db);
  * LLM-клиент (agent poll/wait/send/...) — тонкий сокет-клиент:
    TCP 127.0.0.1 (loopback), протокол — JSON-строки (запрос → ответ);
  * адрес и auth: agent_port — в конфиге, agent_auth — в keyring
    (п106); точки встречи (serve.json) нет вообще. Живость — по факту
    подключения: отказ = сессия не запущена, таймаут = демон не
    отвечает. Данные сообщений через файлы не ходят.

Потоки: главный (опрос Telegram + поддержание индикатора + очередь),
accept (приём соединений) и на каждое соединение — обработчик-поток
(wait может блокироваться до таймаута клиента). Всё изменяемое
состояние — под lock (RLock); wait ждёт через Condition.

Модульные части без состояния демона вынесены (п82.1, 2026-12-21):
сокет-транспорт — agentd_proto.py, detached-запуск — agentd_spawn.py,
формат chat_history — agentd_chathistory_fmt.py, конвертация апдейтов —
agentd_updates.py. Разгрузка файла (решение владельца 2026-12-22):
константы и хелперы — agentd_util.py, схемы тулз — agentd_tools.py,
тики/очередь/планировщик — agentd_ticks.py (TicksMixin), маршрутизация
харнеса — agentd_harness.py (HarnessMixin), операции op_* —
agentd_ops.py (OpsMixin); AgentDaemon наследует миксины. Имена
реэкспортированы: agentd.X работает как прежде.
"""

import json
import os
import queue
import sys
import threading
import time
from collections import deque
from pathlib import Path

from . import (chathistory, file_snapshots, harness_tools,
               scheduler as scheduler_mod)
from . import __version__

# Re-export вынесенных модульных частей (п82.1, 2026-12-21; дополнено
# разгрузкой 2026-12-22): имена остаются доступными как agentd.X
# (commands.py, installer.py и тесты обращаются через agentd.*).
from .agentd_chathistory_fmt import CHAT_HISTORY_MEDIA_TYPES
from .agentd_proto import (BIND_RETRY_SEC, BIND_RETRY_STEP,
                           SessionNotRunning, _recv_line, _send_line,
                           client_call, server_socket)
from .agentd_spawn import (DETACH_ENV, RESTART_PORT_WAIT, spawn_detached,
                           wait_port_free)
from .agentd_updates import (REPLY_TEXT_LIMIT, _agent_msg, _answer_cb,
                             _chat_action_log, _reply_fragment,
                             _service_event)
from .agentd_util import (AGENT_BACKOFF_BASE, AGENT_BACKOFF_CAP,
                          AGENT_TYPING_CAP, AGENT_TYPING_REFRESH,
                          ALLOWED_UPDATES, ASK_TIMEOUT_DEFAULT,
                          ASK_TIMEOUT_MAX, BATCH_OPS, CONFIRM_CANCEL_DATA,
                          CONFIRM_OK_DATA, CONFIRM_PREFIX,
                          CONFIRM_PREVIEW_CHARS, CONTACTS_CACHE_TTL,
                          CONTACTS_LIMIT_CAP, FORWARD_MIRROR_SEARCH_LIMIT,
                          FORWARD_MIRROR_WINDOW_SEC, HARNESS_ERROR_TEXT,
                          HARNESS_MERGE_MAX, HARNESS_SEND_RETRIES,
                          HARNESS_SEND_RETRY_DELAY,
                          HARNESS_TYPING_SAFETY_CAP,
                          HARNESS_VISION_MAX_BYTES, MEDIA_INDEX_CAP,
                          RAW_RING, RESTART_DRAIN_TIMEOUT,
                          RESTART_HANDSHAKE_GRACE, RESTART_PORT_MARGIN,
                          RESTART_CONT_ENV, RESTART_CONT_MARK,
                          RESTART_REPORT_ENV, RESTART_WAIT_ENV,
                          SCHED_TASK_MARK,
                          SCHED_TEXT_MARK, SENT_LOG_CAP, SENT_ORIGINS,
                          SENT_TEXT_CAP, USER_LOGIN_RETRY_SEC,
                          USER_UPDATES_DRAIN_SEC, _agent_image_info,
                          _agent_voice_transcript, _bot_cannot,
                          _chat_not_found, _fmt_uptime, _msg_plural,
                          _rank_contacts)
from .agentd_tools import (HARNESS_TOOL_NAMES, HARNESS_TOOL_OP_ALIAS,
                           HARNESS_TOOL_SCHEMAS)

from .api import TelegramError
from .commands import (BOT_ADMIN_CHAT_COMMANDS, BOT_ADMIN_COMMANDS,
                       CommandError, _agent_out)
from .config import harness_config_error, token_error
from .harness import (Harness, LLMClient, SessionStore, TokenBudget,
                      WebSearchBudget)
from .logging_setup import get_logger as _get_log
from .mcp import McpManager
from .user_api import UserApi, UserApiError

# Миксины (разгрузка 2026-12-22): методы AgentDaemon — в них
from .agentd_harness import HarnessMixin
from .agentd_ops import OpsMixin
from .agentd_ticks import TicksMixin

# ---- флаг detached-дочки (кеш и чтение; спавн — agentd_spawn.py) ------

# Кеш флага detached-дочки: consume_detached потребляет его один раз
_detached_cached = None


def consume_detached():
    """Потребить флаг detached-дочки: значение кешируется, переменная
    убирается из environ.

    Уборка обязательна: демон спавнит детей (harness shell-инструменты,
    opencode, MCP), они наследуют всё окружение — если флаг уйдёт им,
    их `agent serve --detach` примет вызывающий процесс за detached-
    дочку и поднимет демона в себе вместо спавна копии (инцидент
    2026-12-21: test_rotation, запущенный из харнеса демона, завис —
    процесс-тест стал демоном и не вернул управление). Тот же класс
    утечки, что RESTART_WAIT_ENV (инцидент 2026-12-18).
    """
    global _detached_cached  # pylint: disable=global-statement (кеш на процесс)
    if _detached_cached is None:
        _detached_cached = os.environ.pop(DETACH_ENV, None) == '1'
    return _detached_cached


def detached():
    """Я ли я detached-дочкой (значение потребляется один раз —
    consume_detached; повторные вызовы читают кеш)."""
    return consume_detached()


# ---- стоп-слово (прерывание хода) ---------------------------------------------

# Имя команды /stop — хранится как имена других команд (константа в
# коде: harness.WIPE_COMMANDS, harness.START_COMMANDS), а не в
# конфиге: параметр agent_interrupt_words удалён (решение владельца
# 2026-12-26, п123). Потребитель — _check_interrupt.
STOP_COMMANDS = frozenset({'/stop'})


# ---- команды демона (квитанции без LLM) -----------------------------------------

# Реестр собственных команд демона (п128, решение владельца
# 2026-12-26): команды-квитанции, НЕ требующие LLM/харнеса —
# обрабатываются самим демоном (_daemon_native_command в
# _process_updates) и работают при ЛЮБОМ состоянии харнеса. До п128
# /status жил в харнес-потоке (agentd_harness._harness_answer) и при
# harness.enabled=false молчал — живой кейс владельца 2026-12-26:
# бот не ответил на /status после свежей установки. Формат:
# команда → {'handler': имя метода демона, 'admin_only': гейт
# админа}. Расширение реестра — одна строка. /stop и /ok//cancel —
# отдельные механизмы (демон-level, п50/п95/п123), в реестр не
# входят; /wipe//start — команды харнеса (нужны сессия/LLM).
DAEMON_COMMANDS = {
    '/status': {'handler': '_daemon_cmd_status', 'admin_only': True},
}


# ---- демон --------------------------------------------------------------------

class AgentDaemon(TicksMixin, HarnessMixin, OpsMixin):
    """Постоянная сессия: опрос Telegram + сокет-сервер + состояние.

    Белый список, админы, промпт-хаки, незнакомцы — та же семантика,
    что у файловой сессии (решения владельца, 2026-12-17). Баны/
    счётчики хак-попыток, незнакомцы и очередь отложенной отправки
    переживают рестарт — реестр runtime.db (п108.2, решение владельца
    2026-12-25); inbox/cursor — только память (аудит — chat_history.db).
    """

    # Реестр рантайм-данных (п108.2, решение владельца 2026-12-25):
    # демон — писатель банов/счётчиков хак-попыток, незнакомцев и
    # очереди отложенной отправки; состояние переживает рестарт.
    # Атрибут класса: у тестовых стабов (AgentDaemon.__new__ без
    # __init__) реестра нет — хелперы _rt_save_* — no-op.
    _rt = None

    def _init_user_login(self):
        """Dual-режим (USER_ASISTANCE.md §9, решение владельца
        2026-12-20): user_login_enabled — демон стартует с постоянным
        user-клиентом (Telethon) в дополнение к боту. Валидация как у
        харнеса: enabled без api_id/api_hash — отказ старта; сессии
        нет/невалидна — деградация (bot-only + маркер статуса), старт
        не отказываем. Подключение — в фоне (run → _user_login_start):
        сеть не блокирует запуск бота. Перенос дословный из
        __init__."""
        self.user_api = None
        # disabled|connecting|connected|awaiting_login|error
        self._user_state = 'disabled'
        self._user_info = None      # {'id', 'first_name', 'username'}
        self._user_me = None        # get_me аккаунта (автор исход. от аккаунта)
        self._user_error = None     # текст последней ошибки (состояние error)
        self._user_drained = 0      # вычерпано user-апдейтов (дренаж, §5.1)
        self._user_thread = None
        if self.cfg.user_login_enabled:
            if not (self.cfg.user_api_id and self.cfg.user_api_hash):
                err = ('user_login_enabled задан, но нет api_id/api_hash: '
                       'сохрани реквизиты — user api <api_id> <api_hash> '
                       '(my.telegram.org)')
                self.log.error('демон: user login — %s', err)
                raise CommandError(f'user login: {err}')
            if getattr(self.ctx, 'demo', False):
                # Демо: офлайн-симуляция — user-клиент не поднимаем
                self.log.info('демон: user login — демо-режим, '
                              'user-клиент не поднимается')
            else:
                self._user_state = 'connecting'

    def _init_harness(self):
        """Конструкция харнеса при enabled: workdir, файл сессий,
        схемы инструментов, LLM-клиенты, Harness, MCP-менеджер,
        потолок websearch. Перенос дословный из __init__."""
        if not self.cfg.harness_enabled:
            return
        # harness.workdir (баг-репорт владельца 2026-12-23): каталога
        # нет — создаём (с родительскими); сбой создания (права,
        # некорректный путь) старт НЕ блокирует — warning в журнал,
        # демон запускается как обычно
        _wd = self.cfg.harness_workdir
        if not os.path.isdir(_wd):
            try:
                Path(_wd).mkdir(parents=True, exist_ok=True)
                self.log.info('демон: harness workdir создан: %s', _wd)
            except (OSError, ValueError) as e:
                self.log.warning('демон: harness workdir не создан'
                                 ' (%s): %s — старт не блокируется',
                                 _wd, e)
        # Файл сессий: harness.session_path из конфига или дефолт
        # рядом с конфигом (относительный путь разрешается от
        # каталога конфига — Config.harness_session_path)
        session_file = (self.cfg.harness_session_path or
                        str(Path(self.cfg.path).parent / 'harness.session'))
        # Схемы инструментов: КОПИЯ модульного списка (MCP-план,
        # фаза 3) — менеджер MCP добавляет свои схемы в копию
        # на месте (sink); модульный HARNESS_TOOL_SCHEMAS не
        # мутируем — тесты его импортируют
        self._tool_schemas = list(HARNESS_TOOL_SCHEMAS)
        # Модель суммаризации (фаза 5): второй клиент тем же
        # endpoint; не задана — None (фолбэк на клиент сессии)
        _summary_client = None
        _cm = self.cfg.harness_compaction_model
        if _cm:
            _summary_client = LLMClient(
                self.cfg.harness_base_url, self.cfg.harness_api_key,
                _cm, temperature=self.cfg.harness_temperature)
        # Клиент сессии: ручка LLMAbort — жёсткое прерывание
        # блокирующего вызова (п50): /stop закрывает сокет;
        # температура (п57) — дефолт 0.5, харнес всегда шлёт
        _llm_client = LLMClient(
            self.cfg.harness_base_url, self.cfg.harness_api_key,
            self.cfg.harness_model,
            temperature=self.cfg.harness_temperature)
        self._harness_abort = _llm_client.abort
        self.harness = Harness(
            _llm_client,
            sessions=SessionStore(
                Path(session_file),
                max_bytes=self.cfg.harness_session_max_mb * 1024 * 1024,
                retention_days=self.cfg.harness_session_retention_days),
            max_iters=self.cfg.harness_max_iters,
            # Уровень усилия размышлений (п111): шлётся только
            # ходами админа (решение владельца 2026-12-24)
            reasoning_effort=self.cfg.harness_reasoning_effort,
            prompts=self.cfg.harness_prompts,
            # Инструкции AGENTS.md (2026-12-21, вариант А по образцу
            # opencode): глобальный файл по умолчанию — AGENTS.md
            # рядом с конфигом (нет файла — молча пропускается)
            agents_md=self.cfg.harness_agents_md,
            agents_md_global=(self.cfg.harness_agents_md_global or
                              str(Path(self.cfg.path).parent
                                  / 'AGENTS.md')),
            agents_md_extra=self.cfg.harness_agents_md_extra,
            workdir=self.cfg.harness_workdir,
            budget=TokenBudget(self.cfg.harness_token_cap_per_day),
            context_tokens_user=self.cfg.harness_context_tokens_user,
            context_tokens_admin=self.cfg.harness_context_tokens_admin,
            compact_keep=self.cfg.harness_compact_keep,
            background=self.cfg.harness_compaction_background,
            compact_buffer=self.cfg.harness_compact_buffer,
            summary_client=_summary_client,
            executor=self._harness_tool,
            tool_schemas=self._tool_schemas,
            # Счётчики токенов выживают рестарт (п92 → реестр:
            # решение владельца 2026-12-25, файл harness.usage.json
            # упразднён): meta harness_usage в runtime.db рядом с
            # конфигом; запись — периодически (_counter_tick) +
            # при выключении демона (shutdown)
            usage_store=self.cfg.runtime,
            # п50: чекпоинт жёсткого прерывания — событие
            # chat-scoped (_check_interrupt ставит только при
            # совпадении чата хода)
            interrupt_check=self._harness_interrupted)
        # MCP (HARNESS.md «MCP: план поддержки», фазы 3-4):
        # настроенные локальные stdio-серверы; старт
        # асинхронный (потоки-супервайзеры; ход ждёт новые
        # серверы grace'ом — wait_grace в _harness_loop); отказ
        # сервера — backoff-повторы, остальные стартуют.
        # Отложенные тулзы: mcp-config.jsonc рядом с конфигом
        # (JSONC; п124 2026-12-26 — переименование из
        # harness.mcp.json, миграция при старте; TTL 30 дней)
        self._mcp = McpManager(
            self.cfg.harness_mcp,
            call_timeout=self.cfg.harness_mcp_call_timeout,
            workdir=self.cfg.harness_workdir,
            base_schemas=self._tool_schemas,
            sink=self._tool_schemas,
            retained_path=(Path(self.cfg.path).parent
                           / 'mcp-config.jsonc'))
        self._mcp.start_all()
        # Дневной потолок websearch (п48): счётчик в памяти,
        # сброс при рестарте — как TokenBudget; инструменты
        # только у админа — по-user счётчик не нужен
        self._web_search_budget = WebSearchBudget(
            self.cfg.harness_websearch_max_per_day)
        self._harness_q = queue.Queue()

    def _init_token_check(self):
        """Отказ старта с понятной причиной: токен не задан (keyring
        пуст) или харнес-конфиг невалиден. Перенос дословный из
        __init__."""
        # Секреты демон только читает (п103 уровень 1, п106): только
        # keyring — Config._secret_get; очистку легаси-полей из
        # конфига делает скрипт migrate_secrets.py в корне
        # репозитория (решение владельца 2026-12-23: на старте демон
        # не мигрирует и конфиг не пишет)
        # Токен не задан (keyring пуст) — отказ старта с понятной
        # причиной (п72 → п106): иначе непонятный 401 от getMe на
        # первом опросе. Демо — офлайн-симуляция, токен не нужен
        if not getattr(self.ctx, 'demo', False):
            t_err = token_error(self.cfg.token)
            if t_err:
                _get_log().error('демон: %s', t_err)
                raise CommandError(t_err)
        # Валидация харнес-конфига (HARNESS.md «Конфиг»): enabled=true
        # без ключа/модели — отказ стартовать: ошибка сразу на старте,
        # а не на первом сообщении. Detached-дочка: причина уходит в
        # logs.jsonl, родитель репортит ненулевой код возврата.
        h_err = harness_config_error(self.cfg.data.get('harness'))
        if h_err:
            _get_log().error('демон: харнес — %s', h_err)
            raise CommandError(f'harness: {h_err}')

    def _init_offset(self, offset):
        """Offset апдейтов: реестр runtime.db или явный аргумент
        (приоритет); флаг первой записи в журнал. Перенос дословный
        из __init__."""
        # Offset апдейтов (п53 ч.2, решение владельца 2026-12-22 →
        # реестр: решение владельца 2026-12-25, файл
        # agentd.offset.json упразднён): meta agentd_offset в
        # runtime.db; восстановление на старте — крэш между
        # получением батча и подтверждением серверу больше не даёт
        # повторной доставки обработанных апдейтов. Битый/
        # отсутствующий снимок — фолбэк 0. Явный offset (аргумент)
        # приоритетнее реестра (тесты)
        self.offset = (self._load_offset() if offset is None
                       else offset)
        # Первая запись за жизнь демона — info-строка в журнал
        # (владелец 2026-12-22): наблюдаемость персиста; последующие
        # записи молчат (каждая пачка — было бы спамом)
        self._offset_logged = False

    def _init_restart(self, restart_report_from, restart_continue_chat):
        """Состояние остановки/перезапуска демона: причина, дренаж,
        замена из spawn_detached, отчёт и ключ продолжения. Перенос
        дословный из __init__."""
        # Причина остановки для журнала (решение владельца
        # 2026-12-25): ставит триггер (команда stop / дренаж
        # перезапуска / Ctrl+C / конец демо); строка «стоп» в
        # журнале — с причиной
        self._stop_reason = ''
        self._restarting = False    # перезапуск запрошен (оп restart)
        self._restart_deadline = None  # момент форс-стопа дренажа (п46:
                                       # подсказка при повторном restart)
        # Замена демона из spawn_detached (п105, решение владельца
        # 2026-12-24): _restart_stop после дренажа проверяет её
        # состояние (handshake) — умерла: перезапуск отменяется,
        # старый демон продолжает работу. None — проверки нет
        # (перезапуск не запрашивался; стабы тестов без poll())
        self._restart_proc = None
        self._restart_handshake_grace = RESTART_HANDSHAKE_GRACE
        # Pid старого демона для отчёта о перезапуске (фича 2026-12-22):
        # ставит дочка перезапуска (флаг RESTART_REPORT_ENV, _agent_serve);
        # None — отчёт не нужен (обычный старт)
        self._restart_report_from = restart_report_from
        # Ключ сессии для продолжения после перезапуска (п104′): ставит
        # дочка перезапуска (флаг RESTART_CONT_ENV, _agent_serve); новый
        # демон на старте инжектит в её очередь «продолжай работу»
        # (_inject_continuation). None — обычный старт/тихий перезапуск
        self._restart_continue_chat = restart_continue_chat
        # Потолок дренажа (п46): конфиг harness.restart_drain_timeout
        # (мусор/отсутствие — дефолт RESTART_DRAIN_TIMEOUT внутри
        # свойства); дочка перезапуска ждёт порт на этот потолок + запас.
        # п50 ч.2 (решение владельца 2026-12-22): при остановке демон
        # берёт БОЛЬШИЙ таймаут — max(конфиг, SHELL_MAX_TIMEOUT): ход
        # с длинной shell/code-командой (до 600 с) доедет, а не будет
        # форс-стоплен посреди команды
        self._drain_timeout = max(
            float(self.cfg.harness_restart_drain_timeout),
            float(harness_tools.SHELL_MAX_TIMEOUT))

    def _init_steering(self):
        """Состояние хода харнеса: занятость воркера, steering-inbox,
        жёсткое прерывание. Перенос дословный из __init__."""
        self._harness_busy = False  # worker отвечает прямо сейчас
        # Steering (HARNESS.md «Steering: сообщения во время хода — в
        # LLM», план 2026-12-20): чей ход активен (воркер внутри
        # _harness_answer) и inbox сообщений, пришедших во время хода
        # — внедряются в текущий ход на границе шага (opencode).
        # Под self.lock: поток опроса пишет, воркер читает
        self._harness_turn_chat = None
        # гейт steering по автору (п101, решение владельца
        # 2026-12-22): в активный ход внедряются сообщения ТОГО ЖЕ
        # автора — чужое сообщение чата уходит в очередь (свой ход)
        self._harness_turn_author = None
        self._harness_steer = {}
        # Жёсткое прерывание хода харнеса (п50, решение владельца
        # 2026-12-21): /stop админа из чата АКТИВНОГО хода — событие
        # chat-scoped (ставит поток опроса в _check_interrupt,
        # чекпоинты харнеса проверяют через _harness_interrupted;
        # сброс — в начале каждого хода _harness_turn). Ручка
        # LLMAbort — разрыв блокирующего вызова модели (транспорт
        # http.client закрывает сокет); ставится при старте харнеса
        self._harness_stop = threading.Event()
        self._harness_abort = None

    def _init_counters(self):
        """Счётчики и буферы в памяти: inbox, Ring, лимиты, баны,
        медиа-индекс. Перенос дословный из __init__."""
        self.inbox = []             # принятые сообщения (list, порядок)
        self.cursor = 0             # позиция прочитанного (двигают poll/
                                    # wait и харнес по завершённым ходам,
                                    # п100 — «прочитано» = обработано)
        self.sent_lines = 0         # метка ответа (send/skip)
        self.inbox_bytes = 0        # приблизительный объём inbox (байты)
        self.received = 0
        self.dropped = 0
        self.harness_dropped = 0  # п52: отброшено переполненной
                                  # очереди харнеса (счётчик — agent
                                  # status; уведомление — в чат)
        self.fails = 0
        self.raw_ring = deque(maxlen=RAW_RING)   # сырые апдейты (tail)
        self.last_error = None
        self.empty = 0              # подряд пустых опросов (демо-останов)
        self.hacks = {}             # author_id → число попыток
        self.banned = set()         # author_id, превысившие порог
        self.spam_windows = {}      # п20: author_id → deque меток (окно 60 с)
        self.spam_drops = {}        # п20: author_id → число отброшенных лимитом
        self.strangers = {}         # author_id → {'name', 'first_seen'}
        self.stranger_ok = set()    # временно разрешённые писать
        self.media_index = {}       # «chat:message_id» → file_id (download)
        self.sent_log = deque(maxlen=SENT_LOG_CAP)  # исходящие (п43)
        self.interrupt = False      # флаг прерывания (стоп-слово админа)
        self.interrupt_info = None  # подробности последнего прерывания

    def _init_persistence(self):
        """Персистентное хранилище: снимки файлов, история чата,
        планировщик — строятся только при harness_enabled. Перенос
        дословный из __init__."""
        # Снимки файловых изменений (п35): хранилище рядом с конфигом;
        # write/edit фиксируют прежнюю версию, snapshots/revert —
        # инструменты модели. Чистка TTL — на старте (снимки на диске
        # переживают рестарт; harness выключен — хранилище не нужно).
        self.snapshots = None
        # История чата (HARNESS.md «Персистентная история чата»,
        # решение владельца 2026-12-19): SQLite-аудит переписки рядом
        # с конфигом (прецедент harness.session); запись — в
        # _process_updates (входящие, независимо от ёмкости inbox) и
        # _log_sent (исходящие, фаза 3: Telegram не отдаёт боту его
        # собственные сообщения); читатель — LLM (инструмент
        # chat_history, фаза 2). None — харнес выключен (гейт
        # harness_enabled: пишем только когда есть читатель)
        self._chathistory = None
        # Планировщик заданий (п29 v1): персистентное хранилище —
        # таблица schedule в реестре runtime.db (п108.2); _schedule_tick
        # в главном цикле отправляет наступившие тексты в чат. Задания
        # создаются CLI (agent schedule); действие «задача для харнеса»
        # — v2 (план HARNESS.md).
        self.scheduler = None
        if self.cfg.harness_enabled:
            self.snapshots = file_snapshots.make_store(self.cfg)
            try:
                self.snapshots.cleanup()
            except Exception as e:      # страховка: чистка не роняет старт
                self.log.warning('снимки: чистка при старте не удалась: %s',
                                 e)
            self.scheduler = scheduler_mod.make_scheduler(self.cfg)
            # Файл истории: chat_history_path из конфига или дефолт
            # рядом с конфигом (относительный путь разрешается от
            # каталога конфига — Config.harness_chat_history_path)
            ch_file = (self.cfg.harness_chat_history_path
                       or str(Path(self.cfg.path).parent
                              / 'chat_history.db'))
            self._chathistory = chathistory.ChatHistoryStore(
                ch_file,
                per_chat_limit=self.cfg.harness_chat_history_limit,
                max_bytes=self.cfg.harness_chat_history_max_mb * 1024
                * 1024)

    def _init_harness_fields(self):
        """Поля харнеса и voice-воркера до конструкции (_init_harness):
        очередь, счётчики, MCP, картинки хода, кэши бота. Перенос
        дословный из __init__."""
        # Харнес (фаза 5): LLM-ассистент внутри демона. Выключен
        # (дефолт) — None: поведение как раньше (inbox + внешний
        # агент). Включён: очередь + worker-поток (обработка
        # последовательная — порядок сообщений чата важен). Сессии
        # персистентны: файл harness.session рядом с конфигом — история
        # переживает рестарт (фазы 14–15, дополнение 4 HARNESS.md).
        self.harness = None
        self._harness_q = None
        # Voice-воркер (п55.4, решение владельца 2026-12-26): очередь +
        # поток (стартует в run()): распознавание голосовых — вне
        # главного цикла опроса; очередь живёт столько же, сколько демон
        self._voice_q = queue.Queue()
        # Счётчики токенов (п92 → реестр: meta harness_usage в
        # runtime.db): момент последнего периодического сохранения
        # (первый тик — через интервал)
        self._last_counter_save = time.time()
        # MCP (HARNESS.md «MCP: план поддержки», фаза 3): менеджер
        # настроенных stdio-серверов; None — харнес выключен или
        # серверов нет
        self._mcp = None
        # Картинки текущего хода (п58.2): [{'name', 'mime', 'data',
        # 'message_id'}] — байты в памяти для save_media; на диск
        # автоматически ничего не пишется (п58.1), запись — только по
        # явному вызову модели. Сброс — в начале каждого хода
        # (_harness_images) и после хода (_harness_answer).
        self._harness_media = []
        # Запись текущего хода (п58.3): для save_media — цель ответа
        # (reply_to): админ присылает картинку в одном сообщении, а
        # «сохрани на диск» отвечает на него отдельным.
        self._harness_msg = None
        # Имена бота для гейта адресации в группах (п68): кешируются
        # при первом групповом сообщении (getMe); None — ещё не
        # получены (сбой — повторная попытка на следующем сообщении)
        self._bot_names_cache = None
        # Ответ getMe для истории исходящих (фаза 3): id + имя
        # автора; None — ещё не получен (сбой — повтор на отправке)
        self._bot_me = None

    def _init_runtime(self):
        """Реестр рантайм-данных (п108.2): восстановление банов/
        счётчиков/очереди из runtime.db. Перенос дословный из
        __init__."""
        # Реестр рантайм-данных (п108.2, решение владельца
        # 2026-12-25): демон — писатель банов/счётчиков хак-попыток,
        # незнакомцев и очереди отложенной отправки; состояние
        # переживает рестарт. Нет cfg.runtime (тестовые стабы) —
        # None: работа как раньше (только память). Ошибки — реестр
        # предупреждает внутри, старт не блокируется.
        try:
            self._rt = getattr(self.cfg, 'runtime', None)
        except Exception as e:
            self.log.warning('демон: реестр недоступен: %s', e)
            self._rt = None
        self._rt_restore()

    def __init__(self, ctx, filt_allow, mode, offset=None,
                 restart_report_from=None, restart_continue_chat=None):
        self.ctx = ctx
        self.cfg = ctx.config
        # Токен и харнес-конфиг: отказ старта с понятной причиной —
        # перенос дословный в _init_token_check
        self._init_token_check()
        # Главный поллинг — всегда Bot API независимо от backend
        # (USER_ASISTANCE.md §9.7, инцидент 2026-12-20: user login
        # переключал backend — демон «поллил» user-события, сообщения
        # боту отсеивались как «своё эхо»). getattr: тестовые
        # SimpleNamespace-фикстуры без bot_api. Строим сразу: ошибка
        # токена — на старте.
        self.api = getattr(ctx, 'bot_api', None) or ctx.api
        self.filt_allow = filt_allow
        self.mode = mode
        # ID владельца (строка или None; п107 — одно значение,
        # п109 — имя owner_id)
        self.owner_id = self.cfg.owner_id
        self.log = _get_log()
        # Offset апдейтов из реестра (или явный аргумент): перенос
        # дословный в _init_offset
        self._init_offset(offset)
        # п73.1 (п135 — dual-режим): отправка с аккаунта без throttle
        # — риск ограничений аккаунта: warning на старте (дефолт с
        # v1.48.113 — 3/10; 0/0 — только явная настройка
        # `user throttle off` или старый конфиг)
        w = self._throttle_warning()
        if w:
            self.log.warning('%s', w)
        # Dual-режим (USER_ASISTANCE.md §9) — состояние и валидация
        # user-клиента: перенос дословный в _init_user_login
        self._init_user_login()
        # Состояние в памяти (под lock)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        # Состояние остановки/перезапуска (причина, дренаж, замена,
        # отчёт, ключ продолжения): перенос дословный в _init_restart
        self._init_restart(restart_report_from, restart_continue_chat)
        # Состояние хода харнеса (steering, жёсткое прерывание):
        # перенос дословный в _init_steering
        self._init_steering()
        # Задача на подтверждение (п95): None | dict — текущая задача
        # ({'kind', 'chat', 'event', 'result'}); ставит воркер
        # (_confirm_request), резолвит поток опроса (_confirm_resolve),
        # снимает жёсткий /stop (_confirm_cancel)
        self._confirm = None
        # Реестр опросных клавиатур (п119, решение владельца
        # 2026-12-25): (chat_id, message_id) сообщений с inline-
        # кнопками от send-тула модели; ответ на опрос (нажатие
        # кнопки или текст-ответ) гасит клавиатуру
        # (_drop_poll_kbd). В памяти (рестарт — клавиатура
        # останется, harmless); потолок — OpsMixin._POLL_KB_CAP
        self._poll_kb = {}
        # Кэш человекочитаемых имён чатов для уведомлений (п95):
        # str(chat_id) → имя | None (отказ тоже кэшируется)
        self._chat_labels = {}
        # п64: окно объединения сообщений (сек; 0 — выключено)
        self._merge_window = float(self.cfg.harness_merge_window)
        # Счётчики и буферы в памяти: перенос дословный в _init_counters
        self._init_counters()
        # Рабочая директория харнеса (п56.2): живёт в LLM-сессии
        # (Session.workdir), меняется инструментом cd (только админ) —
        # сессии изолированы; см. _harness_cwd()/_harness_session().

        self.queue = []             # очередь отложенной отправки
        self.tk = {'last_fire': 0.0, 'since': None}
        self.started = time.time()
        self._server = None
        # Персистентное хранилище (снимки, история чата, планировщик):
        # перенос дословный в _init_persistence
        self._init_persistence()
        # Поля харнеса и voice-воркера до конструкции: перенос
        # дословный в _init_harness_fields
        self._init_harness_fields()
        # Конструкция харнеса при enabled (workdir, сессии, схемы,
        # LLM-клиенты, MCP, потолок websearch): перенос дословный
        # в _init_harness
        self._init_harness()
        # Реестр рантайм-данных: восстановление состояния — перенос
        # дословный в _init_runtime
        self._init_runtime()

    # ---- реестр рантайм-данных (п108.2) ------------------------------------

    def _rt_save_hacks(self):
        """Синхронизировать баны/счётчики хак-попыток в реестр
        (демон — единственный писатель; нет реестра — no-op).
        Вызов — под self.lock (полное состояние таблиц)."""
        rt = getattr(self, '_rt', None)
        if rt is not None:
            rt.sync_hacks(self.hacks, self.banned)

    def _rt_save_strangers(self):
        """Синхронизировать незнакомцев/разрешения в реестр (нет
        реестра — no-op). Вызов — под self.lock."""
        rt = getattr(self, '_rt', None)
        if rt is not None:
            rt.sync_strangers(self.strangers, self.stranger_ok)

    def _rt_save_queue(self):
        """Синхронизировать очередь отложенной отправки в реестр
        (нет реестра — no-op). Вызов — под self.lock."""
        rt = getattr(self, '_rt', None)
        if rt is not None:
            rt.sync_queue(self.queue)

    def _rt_restore(self):
        """Восстановить состояние демона из реестра на старте
        (п108.2): баны/счётчики хак-попыток, незнакомцы, очередь
        отложенной отправки. Пусто — тихо; что-то восстановлено —
        одна info-строка (наблюдаемость, прецедент: первая запись
        offset). Ошибка реестра — warning, старт не блокируется."""
        rt = getattr(self, '_rt', None)
        if rt is None:
            return
        try:
            hacks, banned = rt.load_hacks()
            strangers, allowed = rt.load_strangers()
            queued = rt.load_queue()
        except Exception as e:
            self.log.warning('демон: восстановление из реестра не '
                             'удалось: %s', e)
            return
        with self.lock:
            self.hacks.update(hacks)
            self.banned.update(banned)
            self.strangers.update(strangers)
            self.stranger_ok.update(allowed)
            self.queue.extend(queued)
        if banned or hacks or strangers or queued:
            self.log.info('демон: восстановлено из реестра: баны=%d '
                          '(хаков=%d), незнакомцев=%d (разрешено=%d), '
                          'очередь=%d', len(banned), len(hacks),
                          len(strangers), len(allowed), len(queued))

    def _prime_harness_shell(self):
        """Выбор шелла на старте демона (п114): один раз на процесс —
        Windows: pwsh (PowerShell 7+), если найден; иначе powershell.exe
        5.1 (результат кешируется в harness_tools; недавно установленный
        pwsh подхватывается только после перезапуска демона — решение
        владельца 2026-12-25)."""
        exe = harness_tools.prime_shell()[0]
        self.log.info('harness: шелл выбран: %s', exe)
        return exe

    def _poll_fetch(self):
        """get_updates с терпимостью к таймауту (сеть молчит —
        продолжаем сидеть). Перенос дословный из run. Возврат
        (ups, err)."""
        try:
            return self.api.get_updates(offset=self.offset, timeout=2,
                                        limit=100, socket_timeout=5,
                                        allowed_updates=ALLOWED_UPDATES), None
        except TelegramError as e:
            if getattr(e, 'is_timeout', False):
                return [], None       # сеть молчит — продолжаем сидеть
            return None, e            # сбой API — к обработчику ниже

    def _poll_count_empty(self, new):
        """Счётчик подряд пустых опросов + решение демо-останова —
        перенос дословный из run. Возврат True — демо остановлено
        (break из цикла)."""
        if new:
            self.empty = 0
            return False
        self.empty += 1
        if self.ctx.demo and self.empty >= 2:
            self._stop_reason = 'демо: апдейты закончились'
            return True
        return False

    # ---- жизненный цикл ------------------------------------------------------

    def run(self):
        """Главный цикл: сокет-сервер на порту из конфига (клиенты знают
        адрес из того же конфига — точки встречи нет) + опрос Telegram +
        поддержание индикатора + очередь отложенной отправки.

        Печатает квитанцию (foreground; detached-дочка молчит — её stdout
        это /dev/null, квитанцию печатает родитель), затем крутится до
        остановки (agent stop / Ctrl+C / в демо — апдейты закончились).

        Ожидание освобождения порта дочкой перезапуска — в _agent_serve
        (commands.py) ДО конструирования демона: SessionStore грузит
        историю в __init__, и загрузка должна случиться после полной
        смерти старого демона (фикс фазы 16).
        """
        self._server = server_socket(self.cfg)
        threading.Thread(target=self._accept_loop, daemon=True).start()
        if self.harness is not None:
            threading.Thread(target=self._harness_loop, daemon=True).start()
            self.log.info('harness: включён модель=%s лимит_итераций=%s',
                          self.cfg.harness_model, self.cfg.harness_max_iters)
            self._prime_harness_shell()  # п114: выбор — на старте, один раз
        # Voice-воркер (п55.4, решение владельца 2026-12-26): стартует
        # всегда — хвост (история/inbox) полезен и при выключенном
        # харнесe; распознавание происходит в воркере (главный цикл
        # опроса не блокируется)
        threading.Thread(target=self._voice_transcript_loop,
                         daemon=True).start()
        if self._user_state == 'connecting':
            # Dual-режим (USER_ASISTANCE.md §9): user-клиент в фоне —
            # сеть не блокирует запуск бота
            self._user_thread = threading.Thread(
                target=self._user_login_start, daemon=True)
            self._user_thread.start()
        receipt = {'ok': True, 'serving': True, 'pid': os.getpid(),
                   'mode': self.mode,
                   'detached': detached(), 'port': self.cfg.agent_port}
        if self.filt_allow:
            receipt['allow'] = sorted(self.filt_allow)
        if self.owner_id:
            receipt['owner_id'] = self.owner_id
        _agent_out(receipt)
        sys.stdout.flush()
        self.log.info('демон: старт pid=%s v%s тип=%s mode=%s allow=%s '
                      'owner_id=%s порт=%s', os.getpid(), __version__,
                      'перезапуск (замена)' if self._restart_report_from
                      else 'запуск',
                      self.mode, receipt.get('allow'),
                      self.owner_id, self.cfg.agent_port)
        # Меню команд бота (решение владельца 2026-12-22: ручной
        # setcommands удалён — меню пушится автоматически на каждом
        # старте); в фоне — сеть не блокирует старт (прецедент
        # _report_restart ниже)
        threading.Thread(target=self._push_bot_menu, daemon=True).start()
        if self._restart_report_from:
            # Отчёт о перезапуске (фича 2026-12-22): в фоне — сеть не
            # блокирует старт главного цикла; сбой — warning в лог
            threading.Thread(target=self._report_restart,
                             daemon=True).start()
        # п104′: перезапуск с продолжением — запись «продолжай работу»
        # в очередь харнеса целевого чата (дешёвый put, без сети —
        # сразу; луп харнеса подхватит как автономный ход)
        self._inject_continuation()
        try:
            while not self.stop_event.is_set():
                # Поддержание «печатает…»: окно «взято в работу, но не
                # отвечено» — индикатор тлеет, пока LLM думает (вариант Б)
                self._typing_tick()
                # Отложенная отправка: если пришло время — отправить
                self._queue_tick()
                # Планировщик заданий (п29): наступившие — текст в чат
                self._schedule_tick()
                # Счётчики токенов (п92): периодическое сохранение
                self._counter_tick()
                ups, err = self._poll_fetch()
                if ups is not None:
                    try:
                        new = self._process_updates(ups)
                        self.fails, self.last_error = 0, None
                        if self._poll_count_empty(new):
                            break  # демо: апдейты закончились
                        continue
                    except Exception as e:   # сбой обработки — тоже переживаем
                        err = e
                # сбой (сеть/API/обработка) не роняет сессию: пауза с
                # backoff и повтор; состояние отказа видно в agent status
                self._fail(err)
        except KeyboardInterrupt:
            self._stop_reason = 'Ctrl+C'
        finally:
            self.shutdown()
        _agent_out({'ok': True, 'stopped': True, 'received': self.received,
                    'dropped': self.dropped,
                    'harness_dropped': self.harness_dropped,
                    'strangers': len(self.strangers)})

    def shutdown(self, reason=None):
        """Закрыть сокет демона (файлов сессии больше нет).
        reason — причина для журнала (по умолчанию — поставленная
        триггером: команда stop / дренаж перезапуска / Ctrl+C /
        конец демо; пустая — «причина не указана»)."""
        reason = reason or getattr(self, '_stop_reason', '') \
            or 'причина не указана'
        self.stop_event.set()
        # Счётчики токенов (п92, владелец 2026-12-22): сохранить при
        # выключении (помимо периодического _counter_tick) — иначе
        # расход с последнего сохранения терялся бы
        h = getattr(self, 'harness', None)
        if h is not None:
            h.persist_usage()
        # Offset апдейтов (п53 ч.2): сохранить при выключении (помимо
        # персиста на границе батча в _process_updates) — последний
        # батч гарантированно записан
        self._persist_offset()
        # MCP-дочки (HARNESS.md «MCP: план поддержки», фазы 3-4):
        # останавливаем до выхода — иначе сироты при дренаже/
        # рестарте (паттерн — как у shell-инструмента)
        mcp = getattr(self, '_mcp', None)
        if mcp is not None:
            mcp.stop_all()
        # Dual-режим (USER_ASISTANCE.md §9): закрыть user-клиент — сессия
        # персистится, session-файл освобождён (инвариант одного
        # владельца: CLI user login/logout — при остановленном демоне)
        uapi = getattr(self, 'user_api', None)
        if uapi is not None:
            try:
                uapi.close()
            except Exception:
                pass    # остановка не должна падать
            self.log.info('демон: user-клиент закрыт')
        try:
            if self._server is not None:
                self._server.close()
        except OSError:
            pass
        self.log.info('демон: стоп причина=%s received=%s dropped=%s '
                      'harness_dropped=%s strangers=%s', reason,
                      self.received, self.dropped, self.harness_dropped,
                      len(self.strangers))

    def _throttle_warning(self):
        """п73.1 (п135 — dual-режим): текст предупреждения, если
        отправка с аккаунта возможна, а throttle выключен (0/0):
        user-режим или dual-режим (user-клиент демона) — отправка на
        машинной скорости, риск ограничений аккаунта. Иначе None
        (bot-only или пауза задана). ctx.backend в юнит-тестовых
        фикстурах может отсутствовать — getattr (демон в проде
        строится из Context с backend)."""
        backend = getattr(self.ctx, 'backend', None)
        if backend != 'user' and not self.cfg.user_login_enabled:
            return None
        tmin, tmax = self.cfg.throttle
        if tmin or tmax:
            return None
        mode = ('user-режим включён' if backend == 'user'
                else 'dual-режим включён (user-клиент демона)')
        return (f'{mode}, но анти-flood не задан (0/0) — отправка на '
                'машинной скорости, риск ограничений аккаунта. '
                'Задай паузу: user throttle 3 10')

    # ---- dual-режим: user-клиент (USER_ASISTANCE.md §9) ------------------------

    def _user_flood_notify(self, text):
        """Анти-flood UserApi → logs.jsonl. Секреты сюда не попадают:
        текст про паузы, не про код/пароль логина (они живут только в
        терминале CLI user login — §9.1)."""
        self.log.warning('демон: user анти-flood: %s', text)

    def _user_login_attempt(self):
        """Одна попытка подключения user-клиента; ставит состояние.

        connected — сессия валидна (dual-режим); awaiting_login — сессии
        нет/невалидна (bot-only; логин — CLI user login при остановленном
        демоне, §9.1: клиент закрываем — освобождаем session-файл);
        error — сбой подключения (сеть/Telethon; повтор — _user_login_start).
        """
        api = None
        try:
            api = UserApi(str(Path(self.cfg.path).parent / 'user.session'),
                          self.cfg.user_api_id, self.cfg.user_api_hash,
                          notify=self._user_flood_notify)
            api.throttle_min, api.throttle_max = self.cfg.throttle
            authorized = api.connect()
        except Exception as e:
            if api is not None:
                try:
                    api.close()
                except Exception:
                    pass
            with self.lock:
                msg = f'{type(e).__name__}: {e}'
                if self._user_error != msg:
                    self.log.warning('демон: user-клиент — сбой подключения: '
                                     '%s', msg)
                self._user_state = 'error'
                self._user_error = msg
            return 'error'
        me = api.get_me_quiet() if authorized else None
        with self.lock:
            if authorized:
                self.user_api = api
                self._user_info = ({'id': me['id'],
                                    'first_name': me.get('first_name', ''),
                                    'username': me.get('username', '')}
                                   if me else None)
                self._user_state = 'connected'
                self._user_error = None
                self.log.info('демон: user-клиент подключён (id=%s) — '
                              'dual-режим',
                              (self._user_info or {}).get('id', '?'))
                return 'connected'
            # Сессия пуста/невалидна: закрываем клиент (освобождаем
            # session-файл — инвариант одного владельца, §9.1) и живём
            # bot-only с маркером в статусе
            try:
                api.close()
            except Exception:
                pass
            self._user_state = 'awaiting_login'
            self._user_info = None
            self.log.info('демон: user_login_enabled задан, но сессия '
                          'отсутствует/невалидна — bot-only; логин: '
                          'agent stop → user login <телефон> → agent start')
            return 'awaiting_login'

    def _user_login_start(self):
        """Фоновый поток старта: попытка + повтор при ошибке соединения."""
        while not self.stop_event.is_set():
            state = self._user_login_attempt()
            if state != 'error':
                break
            # Повтор через паузу (только error; awaiting_login — действие
            # владельца: логин через CLI при остановленном демоне)
            self.stop_event.wait(USER_LOGIN_RETRY_SEC)
        with self.lock:
            connected = self._user_state == 'connected'
        if connected:
            threading.Thread(target=self._user_drain_loop,
                             daemon=True).start()

    def _drain_log_actions(self, items):
        """п102 (решение владельца 2026-12-25): служебные события
        (ChatAction — участник пришёл/вышел/исключён, чат создан) →
        журнал, НЕЗАВИСИМО от chat_history: в историю служебные не
        пишем (решение владельца), но журнал пишется и при выключен
        зеркале. Свой аккаунт покинул чат — WARNING (владелец должен
        узнать, почему чат молчит). Перенос дословный из
        _user_drain_once."""
        for u in items:
            if isinstance(u, dict) and u.get('chat_action') is not None:
                with self.lock:
                    uid = (getattr(self, '_user_info', None)
                           or {}).get('id')
                rec = _chat_action_log(u['chat_action'], uid)
                if rec is not None:
                    if rec[0] == 'warning':
                        self.log.warning(rec[1])
                    else:
                        self.log.info(rec[1])

    def _drain_mirror_items(self, items, ch):
        """Зеркало user-чатов в историю (ch) — перенос дословный из
        _user_drain_once. Гейт (_chathistory + mirror-флаг) — у
        вызывающей стороны."""
        for u in items:
            if not isinstance(u, dict):
                continue
            if 'chat_action' in u:
                continue   # п102: служебное — только журнал
            try:
                d = _agent_msg(u, allow_out=True)
            except Exception:
                continue
            if d is None or d.get('ttl'):
                continue
            # исходящее (телефон владельца): отправка самого
            # демона уже записана (_chathistory_record_out) —
            # зеркальная запись того же сообщения была бы
            # дублем; правки пишем всегда (аудит, как у входящих)
            if (d.get('out') and not d.get('edited')
                    and ch.has(d.get('chat_id'),
                               d.get('message_id'))):
                continue
            d['account'] = 'user'
            ch.record(d)

    def _user_drain_once(self):
        """Один виток дренажа очереди user-апдейтов (число вычерпанного).

        User-чаты зеркалятся в историю чата (решение владельца
        2026-12-20, отмена прежнего 5.1 «не зеркалируются»; исходящие
        добавлены 2026-12-22): ВХОДЯЩИЕ — сырой chat_id + маркер
        account:'user' (та же конвенция, что у исходящих через
        аккаунт), чтобы модель видела ответы собеседников в личках
        аккаунта. ИСХОДЯЩИЕ с телефона владельца тоже (решение
        владельца 2026-12-22, живой кейс «3д принтер» 2026-12-22):
        без них пересылка своего сообщения не резолвилась — оригинала
        в зеркале нет, резолв честно отвечал «не определён». Дубль с
        путём отправки исключает проверка has(): отправка демона уже
        записана (_chathistory_record_out); правки пишем всегда
        (аудит правок, как у входящих). Зеркало — в персистентный
        стор (chat_history), НЕ в inbox: контекст личными чатами не
        засоряется, авто-ответов нет. Гейт — _chathistory (история
        включена) и cfg.harness_mirror_user_chats. TTL не персистим
        (условия API 1.4, п73.2); служебные _agent_msg отсеивает.
        Пропущенное за простой догоняет state sync.
        """
        api = self.user_api
        if api is None:
            return 0
        try:
            items = api.drain_queue()
        except Exception:
            return 0
        if not items:
            return 0
        n = len(items)
        # п102: служебные события → журнал (_drain_log_actions,
        # перенос дословный)
        self._drain_log_actions(items)
        ch = getattr(self, '_chathistory', None)
        if (ch is not None
                and getattr(self.cfg, 'harness_mirror_user_chats', True)):
            # зеркало user-чатов в историю (_drain_mirror_items,
            # перенос дословный)
            self._drain_mirror_items(items, ch)
        with self.lock:
            self._user_drained += n
        return n

    def _user_drain_loop(self):
        """Периодический дренаж очереди user-апдейтов (см. _user_drain_once)."""
        while not self.stop_event.is_set():
            if self.stop_event.wait(USER_UPDATES_DRAIN_SEC):
                break
            n = self._user_drain_once()
            if n:
                self.log.debug('демон: user-очередь вычерпана (%s апдейтов, '
                               'дренаж — dual-режим)', n)

    def _fail(self, err):
        """Сбой опроса/обработки: не роняем сессию, backoff и повтор."""
        self.fails += 1
        self.last_error = (f'{type(err).__name__}: {err}' if err
                                    else 'неизвестный сбой')
        self.log.error('демон: сбой #%s: %s', self.fails, self.last_error)
        delay = min(AGENT_BACKOFF_CAP,
                                AGENT_BACKOFF_BASE * 2 ** (self.fails - 1))
        # 429: серверная пауза (п73.3) — не жать; stop_event проверка
        # в цикле ниже сохраняет отзывчивость к остановке
        ra = getattr(err, 'retry_after', None)
        if ra and ra > delay:
            delay = ra
        slept = 0.0
        while slept < delay and not self.stop_event.is_set():
            step = min(0.5, delay - slept)
            time.sleep(step)
            slept += step

    # ---- offset апдейтов: персист (п53 ч.2) ----------------------------------

    def _load_offset(self):
        """Восстановить offset из реестра (п53 ч.2; runtime.db —
        решение владельца 2026-12-25): нет снимка/битый/отрицательный
        — 0 (чистый старт: getUpdates без offset вернёт
        неподтверждённые апдейты сервера)."""
        off = self.cfg.runtime.get_agentd_offset()
        if off > 0:
            self.log.info('демон: offset восстановлен: %d (реестр '
                          'runtime.db)', off)
        return off

    def _persist_offset(self):
        """Записать offset в реестр (п53 ч.2; runtime.db — решение
        владельца 2026-12-25): best-effort — сбой записи не роняет
        конвейер (реестр предупреждает внутри). offset=0 — не пишем
        (пока нечего персистить). Первая запись за жизнь демона —
        info-строка в журнал (владелец 2026-12-22); последующие
        молчат. Вызывается на границе батча (_process_updates) и при
        выключении (shutdown)."""
        # getattr: голые демоны тестов (__new__ без __init__) —
        # паттерн _confirm_cancel
        if not getattr(self, 'offset', 0):
            return
        store = getattr(getattr(self, 'cfg', None), 'runtime', None)
        if store is None:
            return
        store.set_agentd_offset(self.offset)
        # Наблюдаемость (владелец 2026-12-22): первая запись за жизнь
        # демона — info; дальше молчим (каждая пачка — спам). getattr:
        # голые демоны тестов (__new__) — флаг может отсутствовать
        if not getattr(self, '_offset_logged', False):
            self._offset_logged = True
            self.log.info('демон: offset сохранён: %d (реестр '
                          'runtime.db)', self.offset)

    # ---- обработка апдейтов (главный поток) ------------------------------------

    def _log_service_event(self, u):
        """п102 (решение владельца 2026-12-25): служебные события
        жизни чата → журнал (до фильтра _agent_msg: служебные
        сообщения без контента он отсеивает молча). В inbox и
        харнес не кладём, в chat_history не пишем — только
        журнал; поток дальше идёт как прежде (у служебного
        апдейта _agent_msg — None). Перенос дословный из
        _process_updates."""
        svc = _service_event(u)
        if svc is not None:
            if svc[0] == 'warning':
                self.log.warning(svc[1])
            else:
                self.log.info(svc[1])

    def _update_filtered(self, aid_s, d):
        """Пре-фильтры: бан за промпт-хаки, белый список (ТОЛЬКО
        АВТОРЫ), лимит спама (п20). Перенос дословный из
        _process_updates. True — сообщение отброшено (continue в
        цикле вызывающего)."""
        # Бан за промпт-хаки — ДО любых фильтров и обработки:
        # сообщения забаненного автора молча отбрасываются: без
        # записи, без счётчиков, без логирования, без реакции
        # (нажатия его кнопок отвечаем — «крутилку» гасим)
        if aid_s is not None and aid_s in self.banned:
            return True
        # Белый список: filt_allow — ТОЛЬКО АВТОРЫ (решение
        # владельца 2026-12-19: чат-записи двери не открывают,
        # каждый автор добавляется лично; раньше сверяли «чат ИЛИ
        # автор»). Админы и временно разрешённые незнакомцы
        # проходят всегда — поэтому админ не может попасть в
        # список незнакомцев (запись ниже до админов не доходит)
        if self.filt_allow is not None:
            if not ((aid_s is not None and aid_s in self.filt_allow)
                    or (aid_s is not None
                        and aid_s == self.owner_id)
                    or (aid_s is not None
                        and aid_s in self.stranger_ok)):
                # Незнакомец: сообщение не записывается; автор один
                # раз запоминается (id + имя) — без счётчика и фрагментов
                if aid_s is not None:
                    with self.lock:
                        if aid_s not in self.strangers:
                            self.strangers[aid_s] = {
                                'name': d.get('author'),
                                'first_seen': time.time()}
                            self.log.info('незнакомец: author=%s имя=%r',
                                          aid_s, d.get('author'))
                            # Реестр (п108.2): незнакомец
                            # переживает рестарт
                            self._rt_save_strangers()
                return True   # нет в белом списке
        # Лимит спама (п20): не более spam_max_per_min сообщений от
        # одного автора в минуту (окно 60 с); сверх — отбрасываются
        # со счётчиком (spam_drops — видно в agent status). Админам
        # не применяется: сообщения владельца — не спам; незнакомцы
        # уже отфильтрованы выше и лимит не тратят.
        if aid_s is not None and aid_s != self.owner_id:
            if not self._spam_ok(aid_s):
                with self.lock:
                    n = self.spam_drops.get(aid_s, 0) + 1
                    self.spam_drops[aid_s] = n
                    first = n == 1
                if first:
                    self.log.warning(
                        'spam: автор=%s превысил лимит (%s/мин) — '
                        'сообщения отбрасываются (счётчик в статусе)',
                        aid_s, self.cfg.spam_max_per_min)
                return True
        return False

    def _index_media(self, cid_s, d):
        """Индекс медиа для agent download: file_id запоминается для
        сообщения (запись inbox могла уже быть прочитана poll/wait —
        файл по требованию всё равно доступен). Перенос дословный из
        _process_updates."""
        if (d.get('file_id') and cid_s is not None
                and d.get('message_id') is not None):
            with self.lock:
                if len(self.media_index) >= MEDIA_INDEX_CAP:
                    self.media_index.pop(next(iter(self.media_index)))
                self.media_index[
                    f'{cid_s}:{d["message_id"]}'] = d['file_id']

    def _consume_commands(self, cid_s, d):
        """Стоп-слово/подтверждение (п95) + собственные команды
        демона (п128). Перенос дословный из _process_updates.
        Возврат consumed."""
        # Стоп-слово (решение владельца, 2026-12-17): текст сообщения
        # админа начинается со стоп-слова → флаг прерывания + жёсткое
        # прерывание сессии OpenCode (в фоне). Само сообщение
        # записывается в inbox как обычно — флаг доедет квитанцией
        # следующего poll/wait
        consumed = False          # п95: /ok /cancel / кнопка задачи
        if d['admin']:
            self._check_interrupt(d)
            consumed = self._confirm_resolve(d)
        elif d.get('chat_type') == 'private':
            # /stop пользователя (решение владельца 2026-12-22):
            # в личном чате стоп-слово работает у любого — только
            # жёсткое прерывание, chat-scoped (рвёт ход СВОЕГО
            # чата); soft-флаг (квитанция poll/wait) — только
            # админ. В группах — только админ (как раньше)
            self._check_interrupt(d, soft=False)
        if not consumed:
            # п128: собственные команды демона (реестр
            # DAEMON_COMMANDS) — квитанции без LLM: потребляются
            # ДО inbox/харнеса, работают при ЛЮБОМ состоянии
            # харнеса (аудит — chat_history пишется ниже)
            consumed = self._daemon_native_command(cid_s, d)
        return consumed

    def _poll_kbd_drop(self, d, consumed):
        """п119: опрос отвечен — гасим клавиатуру (best-effort,
        до записи в inbox: ответ дальше обрабатывается как
        обычно — отдельным ходом). Триггеры: нажатие кнопки
        (callback) и ЛЮБОЕ сообщение в чате с открытым
        опросом (кроме слэш-команд; решение владельца
        2026-12-25, вариант 1: любое сообщение — либо ответ
        на опрос, либо запрос о завершении — кнопки в любом
        случае не нужны; опрос — короткая сессия
        «вопрос→ответ», голые ответы без цитаты — норма).
        Перенос дословный из _process_updates."""
        if not consumed:
            if d.get('type') == 'callback':
                self._drop_poll_kbd(d.get('chat_id'),
                                    d.get('message_id'))
            elif not str(d.get('text') or '').startswith('/'):
                self._drop_poll_chat_kbd(d.get('chat_id'))

    def _record_inbox(self, d, line_b, room):
        """Запись в inbox под жёстким потолком (перепроверка под
        lock). Перенос дословный из _process_updates."""
        if room:
            with self.lock:
                if not self._room(line_b):
                    self.dropped += 1
                else:
                    self.inbox.append(d)
                    self.inbox_bytes += line_b
                    self.received += 1
                    self.cond.notify_all()
        else:
            with self.lock:
                self.dropped += 1

    def _harness_offer(self, cid_s, d):
        """Харнес получает сообщение независимо от ёмкости inbox:
        inbox — аудит, харнес — ответ. Выключен — harness None,
        поведение демона как раньше. Перенос дословный из
        _process_updates."""
        if self.harness is None:
            return
        if self._group_addressed(d):
            self._harness_enqueue(cid_s, d)
        else:
            # п68: групповое сообщение не адресовано боту — ход
            # не запускается (запись inbox остаётся — аудит)
            self.log.info('harness: чат=%s сообщение=%s не '
                          'адресовано боту — пропуск',
                          cid_s, d.get('message_id'))

    def _process_updates(self, ups):
        """Апдейты → inbox (белый список, баны, незнакомцы, маркер admin).

        Возвращает число обработанных апдейтов.
        """
        new = 0
        for u in ups:
            self.offset = u.get('update_id', self.offset or 0) + 1
            new += 1
            with self.lock:
                self.raw_ring.append(u)   # сырой апдейт — в кольцо (tail)
            # п102: служебные события жизни чата → журнал
            # (_log_service_event, перенос дословный)
            self._log_service_event(u)
            if u.get('callback_query'):
                # нажатие кнопки отвечаем всегда (даже если чат
                # отфильтрован сессией) — иначе «крутилка» вечная
                _answer_cb(self.api, u['callback_query'])
            d = _agent_msg(u)
            if d is None:
                continue   # не сообщение или своё эхо
            cid_s = (str(d['chat_id'])
                     if d.get('chat_id') is not None else None)
            aid_s = (str(d['author_id'])
                     if d.get('author_id') is not None else None)
            # Пре-фильтры: бан за промпт-хаки, белый список (ТОЛЬКО
            # АВТОРЫ), лимит спама — _update_filtered (перенос
            # дословный); True — сообщение отброшено
            if self._update_filtered(aid_s, d):
                continue
            # Индекс медиа для agent download — _index_media
            # (перенос дословный)
            self._index_media(cid_s, d)
            # Жёсткий потолок inbox (count + МБ): достигли — не
            # записываем в inbox (старые сохраняются); счётчик — в
            # agent status (dropped). Проверка ДО транскрипции: если
            # история чата выключена, отброшенное голосовое не тратит
            # скачивание/распознавание (итоговая — под lock при
            # записи). История чата пишется НЕЗАВИСИМО от ёмкости
            # inbox (постоянный аудит; HARNESS.md «Персистентная
            # история чата») — при выключенной истории поведение как
            # раньше
            line_b = len(json.dumps(d, ensure_ascii=False).encode('utf-8')) + 1
            room = self._room(line_b)
            if not room and self._chathistory is None:
                with self.lock:
                    self.dropped += 1
                continue
            # Администраторы: машинно-проверяемый маркер автора —
            # author_id приходит из Telegram (в тексте подделать нельзя);
            # LLM исполняет команды только по admin:true
            d['admin'] = aid_s is not None and aid_s == self.owner_id
            # Источник пересылки (запрос владельца 2026-12-22): Bot
            # API для user-пересылок чат/номер оригинала не отдаёт —
            # демон добирает их из user-сессии (MTProto видит полный
            # заголовок): forward_chat/forward_mid — чтобы операции
            # (react и пр.) шли на оригинал, а не на копию в чате.
            # Не удалось — честная пометка forward_source (модель не
            # спутает копию с оригиналом)
            if d.get('forwarded') and 'forward_mid' not in d:
                self._resolve_forward_source(d)
            # Стоп-слово/подтверждение (п95) + собственные команды
            # демона (п128) — _consume_commands (перенос дословный)
            consumed = self._consume_commands(cid_s, d)
            # п119: опрос отвечен — гасим клавиатуру (_poll_kbd_drop,
            # перенос дословный)
            self._poll_kbd_drop(d, consumed)
            if d.get('media') == 'voice':
                # п55.4 (решение владельца 2026-12-26): распознавание —
                # в voice-воркере, НЕ в главном цикле: скачивание +
                # whisper (секунды, на длинном голосовом — десятки) не
                # блокируют опрос/тики/планировщик. Весь хвост
                # (история → inbox → очередь харнеса) — за воркером:
                # FIFO сохраняет порядок голосовых. consumed для
                # голосового всегда False (нет текста/кнопок —
                # _check_interrupt/_confirm_resolve — no-op)
                self._voice_q.put((cid_s, d, line_b, room))
                continue
            # История чата (HARNESS.md «Персистентная история чата»,
            # решение владельца 2026-12-19): постоянный аудит всех
            # сообщений, прошедших фильтры (белый список, баны), —
            # переживает рестарт демона и /wipe; пишется независимо
            # от ёмкости inbox. Ошибка записи — warning внутри
            # хранилища: конвейер жив. Гейт — harness_enabled (стор
            # создаётся только при включённом харнесу; читатель — LLM).
            # Исключение (п73.2, условия Telegram API 1.4): ttl-
            # сообщения не персистим — локальная копия не должна
            # переживать удаление на сервере (в памяти/ходе видны)
            if self._chathistory is not None and not d.get('ttl'):
                self._chathistory.record(d)
            if consumed:
                # п95: команда поглощена механизмом подтверждения —
                # в inbox не кладём и ход не запускаем (в истории
                # чата запись осталась — аудит)
                continue
            # Запись в inbox под жёстким потолком — _record_inbox
            # (перенос дословный)
            self._record_inbox(d, line_b, room)
            # Харнес получает сообщение независимо от ёмкости inbox —
            # _harness_offer (перенос дословный)
            self._harness_offer(cid_s, d)
        if new > 0:
            # п53 ч.2: граница батча — offset консистентен (весь батч
            # обработан), сохраняем: крэш между батчами не оставит
            # обработанные апдейты неподтверждёнными (повторная
            # доставка на старте закрыта)
            self._persist_offset()
        return new

    def _voice_apply_result(self, d):
        """Применение результата распознавания к записи + причина
        квитанции п129 (любая ошибка или тишина вместо речи).
        Перенос дословный из _voice_transcript_loop. Возврат
        receipt (None — тихо)."""
        res = _agent_voice_transcript(self.ctx, d)
        receipt = None            # п129: причина квитанции (None — тихо)
        if res:
            if res.get('text'):
                d['transcript'] = res['text']
            if res.get('error'):
                d['transcript_error'] = res['error']
                receipt = res['error']         # п129: любая ошибка
            elif not res.get('text'):
                receipt = 'речь не услышана'   # п129: тишина вместо речи
        return receipt

    def _voice_harness_offer(self, cid_s, d):
        """Хвост голосового → очередь харнеса (ход стартует
        независимо от ёмкости inbox; п68: групповое не адресовано
        боту — хода нет). Перенос дословный из
        _voice_transcript_loop."""
        if self.harness is None:
            return
        if self._group_addressed(d):
            self._harness_enqueue(cid_s, d)
        else:
            self.log.info('harness: чат=%s голосовое сообщение=%s '
                          'не адресовано боту — пропуск',
                          cid_s, d.get('message_id'))

    def _voice_receipt(self, cid_s, d, receipt):
        """п129: квитанция демона — исход виден отправителю
        всегда (групповой чат не адресован боту — тишина,
        как без хода харнеса). Перенос дословный из
        _voice_transcript_loop."""
        if receipt is None or not self._group_addressed(d):
            return
        mid = d.get('message_id')
        head = (f'🎤 Голосовое сообщение #{mid} не распознано'
                if mid is not None
                else '🎤 Голосовое сообщение не распознано')
        self.log.info('voice: чат=%s сообщение=%s — %s — '
                      'квитанция отправителю',
                      cid_s, mid, receipt)
        self._send_answer(cid_s, f'{head}: {receipt}')

    def _voice_drain_lost(self):
        """Демон остановлен: остаток очереди не теряем молча —
        каждая запись помечается в журнале (политика как у
        переполнения inbox). Перенос дословный из
        _voice_transcript_loop."""
        lost = 0
        while True:
            try:
                cid_s, d, _line_b, _room = self._voice_q.get_nowait()
            except queue.Empty:
                break
            lost += 1
            self.log.warning('voice: распознавание пропущено — демон '
                             'остановлен чат=%s сообщение=%s',
                             cid_s, d.get('message_id'))
        if lost:
            self.log.warning('voice: потеряно записей: %s — демон '
                             'остановлен', lost)

    def _voice_transcript_loop(self):
        """Voice-воркер (п55.4, решение владельца 2026-12-26):
        распознавание голосового + хвост записи (история → inbox →
        очередь харнеса).

        Один воркер = FIFO: два голосовых подряд распознаются и
        ставятся в очередь в порядке arrival (поток на сообщение
        порядок сломал бы). Главный цикл опроса распознаванием не
        блокируется. Демон остановлен: остаток очереди не теряется
        молча — каждая запись помечается в журнале (политика как у
        переполнения inbox); распознаваемое в этот момент —
        дорабатывает хвост.

        п129 (решение владельца 2026-12-26): нераспознанное
        голосовое — квитанция демона в чат (любая ошибка
        распознавания или тишина вместо речи): отправитель всегда
        знает исход; без LLM, при ЛЮБОМ состоянии харнеса
        (прецедент п128). Доставка — после хвоста (аудит не ждёт
        сети), в потоке воркера (принцип п55.4), штатной
        _send_answer (ретраи + очередь отложенной); групповой чат —
        гейт адресации; дедупликации нет — по одной на сообщение."""
        while not self.stop_event.is_set():
            try:
                item = self._voice_q.get(timeout=0.5)
            except queue.Empty:
                continue
            cid_s, d, line_b, room = item
            receipt = self._voice_apply_result(d)
            # Хвост — как хвост главного цикла для обычных сообщений:
            # история (постоянный аудит, независимо от ёмкости inbox;
            # ttl не персистим, п73.2), inbox (ёмкость перепроверяется
            # под lock — гонка harmless: запись отбрасывается со
            # счётчиком), очередь харнеса (ход стартует независимо от
            # ёмкости inbox; п68: групповое не адресовано боту — хода
            # нет) — перенос дословный в хелперы
            if self._chathistory is not None and not d.get('ttl'):
                self._chathistory.record(d)
            self._record_inbox(d, line_b, room)
            self._voice_harness_offer(cid_s, d)
            # п129: квитанция демона — исход виден отправителю всегда
            self._voice_receipt(cid_s, d, receipt)
        # Демон остановлен: остаток очереди не теряем молча
        self._voice_drain_lost()

    def _resolve_forward_source(self, d):
        """Источник пересылки (запрос владельца 2026-12-22; фикс
        v1.48.180 — живой кейс: Bot API нумерует сообщения личного
        чата иначе, чем user-сессия, и поиск по id в личке всегда
        пуст).

        Личный чат — локальное зеркало, ноль API: оригинал ищется в
        chat_history по тексту и дате (_resolve_forward_private_
        mirror); заголовок user-сессии для user-пересылок чат/номер
        оригинала не несёт (только автор — схема MessageFwdHeader).

        Группы/каналы — user-сессия (Bot API id == MTProto peer id):
        messageFwdHeader (user_api.resolve_forward; каналы Bot API
        часто отдаёт сразу — forward_origin type=channel, их _agent_msg
        берёт без резолва).

        Итог — в полях записи: forward_chat/forward_mid при успехе;
        forward_source='не определён' при неудаче — честная пометка
        для модели, чтобы она не приняла копию за оригинал.
        Вызывается из _process_updates (главный поток опроса)."""
        if d.get('chat_type') == 'private':
            self._resolve_forward_private_mirror(d)
            return
        api = self.user_api
        if api is None:
            d['forward_source'] = 'не определён'
            return
        chat_id = d.get('chat_id')
        try:
            res = api.resolve_forward(chat_id, d.get('message_id'))
        except Exception as e:
            self.log.warning('пересылка: резолв источника не удался '
                             'чат=%s сообщение=%s: %s',
                             d.get('chat_id'), d.get('message_id'), e)
            res = None
        if res is None:
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: источник не определён чат=%s '
                          'сообщение=%s (запрос не выполнен)',
                          d.get('chat_id'), d.get('message_id'))
            return
        # структура заголовка — в лог (пересылки редки; диагностика
        # маппинга источников — фикс извлечения 2026-12-22)
        self.log.info('пересылка: заголовок чат=%s сообщение=%s: %s',
                      d.get('chat_id'), d.get('message_id'),
                      res.get('detail'))
        if res.get('chat_id') is not None \
                and res.get('message_id') is not None:
            d['forward_chat'] = res['chat_id']
            d['forward_mid'] = res['message_id']
            self.log.info('пересылка: источник определён чат=%s '
                          'сообщение=%s — оригинал чат=%s сообщение=%s',
                          d.get('chat_id'), d.get('message_id'),
                          res['chat_id'], res['message_id'])
        else:
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: источник не определён чат=%s '
                          'сообщение=%s', d.get('chat_id'),
                          d.get('message_id'))

    def _resolve_forward_private_mirror(self, d):
        """Оригинал пересылки личного чата — через локальное зеркало
        (ноль API; фикс v1.48.180, решение владельца 2026-12-22).

        Bot API нумерует сообщения личного чата иначе, чем user-сессия
        (живой кейс 2026-12-22: 4 пары одних сообщений #1783 ↔ #183974,
        #1788 ↔ #184011) — поиск в user-сессии по id Bot API всегда
        пуст. Оригинал — в зеркале (chat_history): в записи есть
        forward_date — дата оригинала (проверено на живых тестах:
        Δt=0 сек). Поиск: точное совпадение текста + дата в ±окне сек +
        исключить чат, где пересылка + account='user' (MTProto id —
        реакция идёт через user-сессию) + не удалённое. Медиа без
        текста — совпадение по типу медиа. Строгая уникальность:
        ровно одно совпадение — иначе честная «не определён» (демон не
        угадывает). Успех: forward_chat/forward_mid; автор — из записи
        зеркала (автор ОРИГИНАЛА; Bot API forward_author при hidden_user
        недостоверен — показывал имя переславшего), перезаписывает его."""
        store = getattr(self, '_chathistory', None)
        fdate = d.get('forward_date')
        text = d.get('text')
        media = d.get('media')
        if store is None or fdate is None or (not text and not media):
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: зеркало — поиск не выполнен '
                          'чат=%s сообщение=%s (нет зеркала/даты/'
                          'контента)', d.get('chat_id'),
                          d.get('message_id'))
            return
        try:
            rows = store.search(
                query=text or None,
                since=int(fdate) - FORWARD_MIRROR_WINDOW_SEC,
                until=int(fdate) + FORWARD_MIRROR_WINDOW_SEC,
                limit=FORWARD_MIRROR_SEARCH_LIMIT)
        except Exception as e:
            self.log.warning('пересылка: зеркало — поиск не удался '
                             'чат=%s сообщение=%s: %s',
                             d.get('chat_id'), d.get('message_id'), e)
            rows = None
        cands = []
        for row in rows or ():
            try:
                _date, cid, mid, author, deleted_at, rec_json, _id = row
            except Exception:
                continue
            if deleted_at is not None:
                continue          # удалённое — реакция не поставить
            if str(cid) == str(d.get('chat_id')):
                continue          # чат, где пересылка — не оригинал
            try:
                rec = json.loads(rec_json) if rec_json else {}
            except Exception:
                continue
            if rec.get('account') != 'user':
                continue          # вид бота — id MTProto в зеркале юзера
            if text:
                if rec.get('text') != text:
                    continue
            elif rec.get('media') != media:
                continue
            cands.append((cid, mid, author))
        if len(cands) != 1:
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: зеркало — оригинал не найден '
                          'чат=%s сообщение=%s (совпадений=%d)',
                          d.get('chat_id'), d.get('message_id'),
                          len(cands))
            return
        cid, mid, author = cands[0]
        d['forward_chat'] = str(cid)
        d['forward_mid'] = int(mid)
        d['forward_author'] = author or None
        self.log.info('пересылка: зеркало — оригинал найден чат=%s '
                      'сообщение=%s автор=%s', cid, mid, author)

    def _room(self, line_b):
        """Есть ли место в inbox для нового сообщения (жёсткий потолок).

        Count-лимит (inbox_max_messages) — по НЕПРОЧИТАННЫМ; МБ-лимит
        (inbox_max_mb) — по приблизительному объёму. ≤0 — лимит выключен.
        Вызывать под lock (или без — проверочный вызов до транскрипции).
        """
        cnt_lim = self.cfg.inbox_max_messages
        mb_lim = self.cfg.inbox_max_mb
        if not (cnt_lim or mb_lim):
            return True
        if cnt_lim:
            unread = max(0, len(self.inbox)
                         - min(self.cursor, len(self.inbox)))
            if unread >= cnt_lim:
                return False
        if mb_lim and self.inbox_bytes + line_b > mb_lim * 1024 * 1024:
            return False
        return True

    def _spam_ok(self, author):
        """п20: проверка частоты сообщений одного автора (окно 60 с).

        True — сообщение разрешено (метка времени записана); False —
        лимит превышен (отбрасывается вызывающим; метка НЕ записывается,
        окно остаётся полным, пока старые метки не выпадут).
        spam_max_per_min — None — лимит выключен (всегда True).
        """
        limit = self.cfg.spam_max_per_min
        if not limit:
            return True
        now = time.time()
        with self.lock:
            win = self.spam_windows.get(author)
            if win is None:
                win = self.spam_windows[author] = deque()
            while win and now - win[0] >= 60.0:
                win.popleft()
            if len(win) >= limit:
                return False
            win.append(now)
            return True

    # ---- прерывание размышления агента ----------------------------------------

    def _check_interrupt(self, d, soft=True):
        """Стоп-слово: флаг прерывания (решение владельца,
        2026-12-17) + жёсткое прерывание хода харнеса (п50, решение
        владельца 2026-12-21).

        Триггер: текст сообщения (новое или правка) начинается со
        стоп-слова (STOP_COMMANDS — имя команды хранится в коде, как
        у других; параметр конфига удалён решением владельца
        2026-12-26). Регистр не важен, пробелы отбрасываются.
        Сообщение записывается в
        inbox как обычно; флаг доезжает до агента квитанцией
        следующего poll/wait (поле interrupt) и там потребляется.
        Жёсткое прерывание (п50) — только если стоп-слово прилетело
        из чата АКТИВНОГО хода харнеса (решение владельца:
        прерывание не должно трогать чужой ход): событие
        _harness_stop (чекпоинты цикла), разрыв блокирующего вызова
        модели (LLMAbort) и убийство дерева shell/python-процесса
        (kill_live_procs). История хода откачивается к mark, в чат
        уйдёт квитанция «⏹ Ход прерван…». Фича жёсткого прерывания
        сессии opencode удалена (решение владельца, 2026-12-21:
        больше не нужна).

        soft — soft-флаг (поле interrupt квитанции poll/wait):
        только админ (решение владельца 2026-12-22: /stop
        пользователя в личном чате — жёсткое прерывание без
        soft-флага; чужой стоп не должен дёргать квитанцию
        CLI-агента)."""
        text = (d.get('text') or '').strip().lower()
        if not text:
            return
        hit = next((w for w in STOP_COMMANDS if text.startswith(w)), None)
        if hit is None:
            return
        info = {'word': hit, 'at': time.time(),
                'chat_id': d.get('chat_id'),
                'message_id': d.get('message_id')}
        with self.lock:
            if soft:
                self.interrupt = True
                self.interrupt_info = info
                self.cond.notify_all()
            # п50: жёсткое прерывание — чат /stop == чат активного
            # хода? (_harness_turn_chat ставит воркер в начале хода;
            # идентификаторы — строки)
            cid_i = (str(info['chat_id'])
                     if info['chat_id'] is not None else None)
            hard = (self.harness is not None and cid_i is not None
                    and self._harness_turn_chat == cid_i)
        if hard:
            self._harness_stop.set()
            abort = self._harness_abort
            if abort is not None:
                abort.fire()    # разрыв блокирующего вызова модели
            n_kill = harness_tools.kill_live_procs()   # shell/code-дерево
            # п95: жёсткий /stop снимает и задачу на подтверждение —
            # воркер висит на Event.wait, чекпоинты ему не светят
            self._confirm_cancel(hit)
            self.log.info('interrupt: жёсткое прерывание хода чат=%s '
                          'shell-процессов убито=%s', cid_i, n_kill)
        self.log.info('interrupt: слово=%r author_id=%s message_id=%s',
                      hit, d.get('author_id'), d.get('message_id'))

    def _harness_interrupted(self):
        """Чекпоинт-колбэк харнеса (п50): активный ход прерван —
        /stop админа из чата хода. True — прервать. Событие
        chat-scoped: ставится только при совпадении чата (см.
        _check_interrupt), сбрасывается в начале хода (_harness_turn).
        """
        return self._harness_stop.is_set()

    # ---- задачи на подтверждение (п95) ---------------------------------------

    def _confirm_chat(self):
        """Чат подтверждения: личка владельца (в личке chat_id
        == id пользователя; решение владельца 2026-12-22: конфиг-ключа
        нет — выводим по owner_id). None — владелец не задан
        (фича невыполнима: подтверждение пропускается с warning)."""
        return self.owner_id

    def _chat_label(self, chat):
        """Человекочитаемое имя чата для уведомления (п95, решение
        владельца 2026-12-22: сырой id ничего не говорит): getChat —
        группа/канал: title, личка: first_name; @username — по
        наличию («Принц (@elqelinho)»). Кэш: имена стабильны, getChat
        не долбить на каждый send; кэшируется и отказ. Сбой (сеть,
        нет доступа, бот не знает чат) — None: вызов покажет сырой
        id (best effort — уведомление не роняем)."""
        key = str(chat)
        cache = getattr(self, '_chat_labels', None)
        if cache is None:
            cache = self._chat_labels = {}
        if key in cache:
            return cache[key]
        label = None
        try:
            data = self.api.get_chat(key) or {}
            name = data.get('title') or data.get('first_name')
            if name:
                label = str(name)
                uname = data.get('username')
                if uname:
                    label += f' (@{uname})'
        except Exception:
            pass    # best effort: имя декоративно, id достаточно
        cache[key] = label
        return label


    def _confirm_exempt(self, chat):
        """Освобождение: целевой чат — личка владельца (группы не
        освобождаются: ID групп отрицательные, с ID владельца не
        совпадут)."""
        return str(chat) == self.owner_id

    def _confirm_request(self, kind, chat, preview, section='Текст'):
        """Задача на подтверждение: уведомление в чат подтверждения
        (кнопки ✅ Ок / ❌ Отмена — решение владельца 2026-12-22;
        section — заголовок блока содержимого: Текст/Медиа/
        Пересылка/Копия; None — без заголовка, превью идёт сразу
        после «В чат:» — правка владельца 2026-12-22 для schedule)
        + ожидание до потолка (harness.confirm_timeout;
        0 — вечно). Вызывается из worker-потока (ход харнеса) —
        блокирует вызов инструмента; резолвит поток опроса
        (_confirm_resolve), жёсткий /stop — _confirm_cancel.
        Возврат: 'ok' | 'cancel' | 'timeout'; 'ok' также при
        отсутствии owner_id (фича пропущена с warning)."""
        confirm_chat = self._confirm_chat()
        if confirm_chat is None:
            self.log.warning('confirm: owner_id не задан — '
                             'подтверждение пропущено (kind=%s)', kind)
            return 'ok'
        timeout = float(self.cfg.harness_confirm_timeout)
        self.log.info('confirm: задача kind=%s чат=%s превью=%d симв.',
                      kind, chat, len(preview))
        ev = threading.Event()
        task = {'kind': kind, 'chat': str(chat), 'event': ev,
                'result': None, 'msg_chat': str(confirm_chat),
                'msg_id': None}
        with self.lock:
            self._confirm = task
        body = (preview if len(preview) <= CONFIRM_PREVIEW_CHARS
                else preview[:CONFIRM_PREVIEW_CHARS] + '…')
        # Имя чата — человекочитаемое (решение владельца 2026-12-22:
        # сырой id ничего не говорит о пункте назначения); сбой
        # getChat — сырой id. Строки-подсказки /ok /cancel в
        # уведомлении нет (решение владельца 2026-12-22: шум —
        # кнопки самодостаточны; команды /ok /cancel работают)
        chat_label = self._chat_label(chat) or str(chat)
        if section:
            note = (f'⏳ Задача на подтверждение: {kind}\n'
                    f'В чат: {chat_label}\n'
                    f'{section}:\n{body}')
        else:
            # без заголовка блока (правка владельца 2026-12-22:
            # schedule — первое «Задание:» убрано, превью со своей
            # структурой идёт сразу после «В чат:»)
            note = (f'⏳ Задача на подтверждение: {kind}\n'
                    f'В чат: {chat_label}\n'
                    f'{body}')
        try:
            # reply_markup — JSON-строка (транспорт call — urlencode,
            # dict ушёл бы repr'ом; стиль commands.py --kb)
            sent = self.api.send_message(
                confirm_chat, note,
                reply_markup=json.dumps(
                    {'inline_keyboard': [[
                        {'text': '✅ Ок',
                         'callback_data': CONFIRM_OK_DATA},
                        {'text': '❌ Отмена',
                         'callback_data': CONFIRM_CANCEL_DATA},
                    ]]}, ensure_ascii=False))
            with self.lock:
                if self._confirm is task:
                    task['msg_id'] = (sent or {}).get('message_id')
        except TelegramError as e:
            with self.lock:
                if self._confirm is task:
                    self._confirm = None
            raise CommandError(f'не удалось уведомить владельца: {e}') from e
        if timeout > 0:
            timed_out = not ev.wait(timeout)
        else:
            ev.wait()
            timed_out = False
        with self.lock:
            result = task['result']
            if result is None:
                result = 'timeout' if timed_out else 'cancel'
                task['result'] = result
            if self._confirm is task:
                self._confirm = None
        if result == 'timeout':
            # кнопки гасятся и по таймауту (запрос владельца
            # 2026-12-22): задача протухла, жать уже нечего
            self._drop_confirm_kbd(task['msg_chat'], task['msg_id'])
        self.log.info('confirm: задача kind=%s чат=%s исход=%s',
                      kind, chat, result)
        return result

    def _confirm_resolve(self, d):
        """Резолв задачи на подтверждение (поток опроса; вызывается
        для сообщений админа). True — сообщение/нажатие поглощено
        механизмом (в inbox не кладётся и ход не запускает).
        Источники: текст /ok /cancel (точное совпадение после
        strip/lower) или кнопка (callback data confirm:ok /
        confirm:cancel). Просроченное нажатие (задачи нет) —
        поглощается молча (шум в inbox не нужен); чужие кнопки и
        /ok /cancel без задачи — как прежде (обычная обработка).
        После резолва кнопкой или текстом кнопки сообщения
        подтверждения гасятся (запрос владельца 2026-12-22: после
        нажатия обе исчезают); просроченное нажатие — гасит по
        id из самого колбэка."""
        data = str(d.get('data') or '')
        if data:
            if not data.startswith(CONFIRM_PREFIX):
                return False            # чужая кнопка — как прежде
            with self.lock:
                task = self._confirm
                if task is None:
                    drop = (d.get('chat_id'), d.get('message_id'))
                else:
                    task['result'] = ('ok' if data == CONFIRM_OK_DATA
                                      else 'cancel')
                    task['event'].set()
                    drop = (task.get('msg_chat'), task.get('msg_id'))
            self._drop_confirm_kbd(*drop)
            return True
        text = (d.get('text') or '').strip().lower()
        if text not in ('/ok', '/cancel'):
            return False
        with self.lock:
            task = self._confirm
            if task is None:
                return False            # задачи нет — обычный текст
            task['result'] = 'ok' if text == '/ok' else 'cancel'
            task['event'].set()
            drop = (task.get('msg_chat'), task.get('msg_id'))
        self._drop_confirm_kbd(*drop)
        return True

    def _daemon_native_command(self, cid, d):
        """Диспетчер собственных команд демона (реестр
        DAEMON_COMMANDS, п128): команды-квитанции без LLM — работают
        при ЛЮБОМ состоянии харнеса (до п128 /status жил в
        харнес-потоке и при enabled=false молчал).

        Строгое совпадение текста после strip (как у команд харнеса:
        «/status плиз» — обычный текст; метку «[сообщение #N]» демон
        во вход не приклеивает — она живёт в харнес-вводе). Только
        обычные сообщения: нажатие кнопки — не команда (у callback
        text — текст ИСХОДНОГО сообщения, agentd_updates._agent_callback);
        реакция текста не несёт. Гейт admin — по реестру: не-админу
        команда — обычный текст (как раньше). Групповой чат — гейт
        адресации как у харнеса (_group_addressed): не адресовано
        боту — пропуск (прежняя семантика).

        Обработчик и доставка — в потоке: проба модели (до
        STATUS_MODEL_PROBE_SEC) и доставка с ретраями не должны
        блокировать опрос (принцип п55.4 — голосовые). Возвращает
        consumed: True — команда поглощена (в inbox не кладётся,
        харнес не получает; аудит — chat_history в _process_updates)."""
        if d.get('type'):
            return False            # нажатие/реакция — не команда
        text = str(d.get('text') or '').strip()
        if not text.startswith('/'):
            return False
        entry = DAEMON_COMMANDS.get(text)
        if entry is None:
            return False
        if entry.get('admin_only') and not d.get('admin'):
            return False            # не-админу — обычный текст
        if not self._group_addressed(d):
            return False            # группа не адресована боту — как раньше
        handler = getattr(self, entry['handler'], None)
        if handler is None:
            self.log.error('п128: обработчик команды %s не найден: %s',
                           text, entry['handler'])
            return False
        self.log.info('п128: команда %s чат=%s — обработка демоном',
                      text, cid)

        def _run():
            try:
                answer = handler(cid, d)
            except Exception as e:
                self.log.error('п128: команда %s чат=%s сбой: %s',
                               text, cid, e)
                return
            if answer:
                self._send_answer(cid, answer)

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _daemon_cmd_status(self, cid, d):
        """п128: /status — сводка демона + проба модели (при
        включённом харнесе; при выключенном — «Харнес: выключен»,
        без пробы). Раньше — ветка харнес-хода (п91); теперь
        демон-level. Роль сессии командой больше не ставится: её
        ставят обычные ходы (решение владельца 2026-12-26 — полный
        перенос на демон-level)."""
        return self._status_summary(cid, d.get('author_id'))

    def _drop_confirm_kbd(self, chat_id, message_id):
        """Снять кнопки подтверждения (запрос владельца
        2026-12-22): пустая inline-клавиатура — обе кнопки
        исчезают, текст сообщения остаётся. Best-effort: сбой не
        фатален (задача уже решена/протухла), отметка в лог."""
        if chat_id is None or message_id is None:
            return
        try:
            self.api.edit_message_reply_markup(chat_id, message_id)
        except TelegramError as e:
            self.log.info('confirm: кнопки не сняты чат=%s msg=%s: %s',
                          chat_id, message_id, e)

    def _drop_poll_kbd(self, chat_id, mid):
        """п119 (решение владельца 2026-12-25): опрос отвечен —
        клавиатура сообщения гаснет: пустая inline-клавиатура
        (кнопки исчезают, текст остаётся; прецедент
        _drop_confirm_kbd; «вернуть обычную» Bot API не умеет —
        editMessageReplyMarkup правит только inline). Триггеры:
        нажатие кнопки (callback) и обычный текст-ответ на опрос
        (фикс владельца 2026-12-25: при текстовом ответе кнопки
        оставались). Реестр — только опросы модели (send с
        buttons); чужие кнопки (CLI --buttons) не трогаем.
        Best-effort: сбой — отметка в лог, ответ обрабатывается
        как обычно."""
        if chat_id is None or mid is None:
            return
        key = (str(chat_id), mid)
        with self.lock:
            if key not in self._poll_kb:
                return
            self._poll_kb.pop(key, None)
        try:
            self.api.edit_message_reply_markup(chat_id, mid)
        except TelegramError as e:
            self.log.info('опрос: кнопки не погашены чат=%s msg=%s: %s',
                          chat_id, mid, e)

    def _drop_poll_chat_kbd(self, chat_id):
        """Вариант 1 (решение владельца 2026-12-25): гасим
        клавиатуры ВСЕХ открытых опросов чата — любое сообщение в
        чате (кроме слэш-команд) означает, что ход пошёл дальше:
        опрос отвечен или завершён, кнопки больше не нужны (опрос —
        короткая сессия «вопрос→ответ»; ответ может быть голым
        текстом без цитаты — реестр reply_to не смотрит).
        Best-effort: сбой — отметка в лог, сообщение обрабатывается
        как обычно."""
        if chat_id is None:
            return
        prefix = str(chat_id)
        with self.lock:
            keys = [k for k in self._poll_kb if k[0] == prefix]
            mids = [k[1] for k in keys]
            for k in keys:
                self._poll_kb.pop(k, None)
        for mid in mids:
            try:
                self.api.edit_message_reply_markup(chat_id, mid)
            except TelegramError as e:
                self.log.info('опрос: кнопки не погашены чат=%s msg=%s: %s',
                              chat_id, mid, e)

    def _confirm_cancel(self, word):
        """Снять задачу на подтверждение (жёсткий /stop, п95):
        воркер висит на Event.wait — чекпоинты харнеса ему не
        светят, событие ставится напрямую."""
        with self.lock:
            # getattr: голые демоны тестов (__new__ без __init__) —
            # паттерн shutdown() (_mcp); у реального демона атрибут
            # всегда есть (__init__)
            task = getattr(self, '_confirm', None)
            if task is None:
                return
            task['result'] = 'cancel'
            task['event'].set()
        self.log.info('confirm: задача снята жёстким /stop (%s)', word)

    def _mark_sent(self):
        """Метка ответа: всё до текущей строки inbox «отвечено» —
        поддержание индикатора гаснет."""
        with self.lock:
            self.sent_lines = len(self.inbox)

    def _log_sent(self, chat, msg, text, origin, reply_to=None,
                  media=None, account=None):
        """Журнал исходящих (п43): запись при каждой УСПЕШНОЙ
        отправке; deque — старые записи вытесняются. origin — путь
        отправки (SENT_ORIGINS): по нему видно, КАК ушло сообщение.
        Текст усечён SENT_TEXT_CAP с пометкой многоточия (как у
        REPLY_TEXT_LIMIT — видно, что хвост обрезан).

        reply_to — номер цитируемого сообщения (отправка с ответ-
        цитатой); уходит в запись истории (решение владельца
        2026-12-20: исходящая запись обязана содержать цитату —
        иначе модель не видит своих ответов цитатой). RAM-кольцо
        (журнал отправлений) не меняется.

        media — тип медиа исходящей записи (send_media: photo/
        document/voice/sticker; решение владельца 2026-12-20 —
        структурный поиск по медиа, раньше был только caption/
        маркер '[фото]' в тексте). RAM-кольцо не меняется.

        account — кто отправил ('bot'|'user', авто-маршрутизация
        §5.2 rev): метка в RAM-журнале (sent) и в записи истории;
        автором записи истории для 'user' становится владелец
        аккаунта (не бот) — честное авторство в поиске.

        Дополнительно — персистентная история чата (фаза 3, решение
        владельца 2026-12-19): исходящие НЕ приходят в getUpdates
        (Telegram не отдаёт боту его собственные сообщения), поэтому
        без этой записи история была бы только входящей. Пиется
        ПОЛНЫЙ текст (кап усечения — только RAM-кольцо и выдача
        поиска); ошибки record() гасит внутри — конвейер жив."""
        full = str(text or '')
        text = full
        if len(text) > SENT_TEXT_CAP:
            text = text[:SENT_TEXT_CAP] + '…'
        rec = {'chat_id': chat,
               'message_id': (msg or {}).get('message_id'),
               'date': (msg or {}).get('date') or int(time.time()),
               'text': text,
               'origin': origin}
        if account:
            rec['account'] = account
        with self.lock:
            self.sent_log.append(rec)
        # getattr: голые демоны тестов (__new__ без __init__) —
        # паттерн shutdown() (_mcp); у реального демона атрибут
        # всегда есть (__init__)
        if getattr(self, '_chathistory', None) is not None:
            self._chathistory_record_out(chat, msg, full, origin,
                                         reply_to, media,
                                         account=account)

    def _chathistory_record_out(self, chat, msg, text, origin,
                                reply_to=None, media=None, account=None):
        """Исходящее сообщение → история чата (фаза 3). Запись —
        форма входящей (record() не меняется): автор — бот, маркер
        out: true, origin — путь отправки. Правка (origin='edit') —
        с меткой edited, как входящие правки (_agent_msg).
        reply_to — номер цитируемого сообщения (отправка с ответ-
        цитатой, решение владельца 2026-12-20): в записи поле
        reply_to; без цитаты поля нет (не None — как у входящих,
        где reply_to есть только при ответе).
        media — тип медиа (send_media, решение владельца
        2026-12-20 — структурный поиск по медиа в истории): поле
        есть только у отправки медиа; без него поля нет.
        account — кто отправил (§5.2 rev): 'user' — автором записи
        становится владелец аккаунта (id/имя из get_me, кешируется;
        сбой — автор бота), плюс поле account в записи; 'bot'/None —
        автор — бот, поля account нет.
        ID — строки (согласованность с входящими: _id_str и
        convention «ID — строки» 2026-12-19): chat от вызывающего
        может прийти числом, bot_id — число из getMe.
        Гейт (_chathistory is not None) — на вызывающем."""
        msg = msg if isinstance(msg, dict) else {}
        try:
            date = float(msg.get('date') or 0)
        except (TypeError, ValueError):
            date = 0.0
        if date <= 0:
            date = time.time()
        author_id = author = None
        if account == 'user':
            author_id, author = self._user_identity()
        if author_id is None and author is None:
            author_id, author = self._bot_identity()
        d = {'chat_id': str(chat) if chat is not None else None,
             'message_id': msg.get('message_id'),
             'author_id': str(author_id) if author_id is not None else None,
             'author': author,
             'date': date,
             'text': text,
             'out': True,
             'origin': origin}
        if account == 'user':
            d['account'] = 'user'
        if origin == 'edit':
            d['edited'] = True
        if reply_to is not None:
            d['reply_to'] = reply_to
        if media:
            d['media'] = media
        self._chathistory.record(d)

    def _user_identity(self):
        """Id + отображаемое имя владельца аккаунта (автор исходящих
        ОТ АККАУНТА в истории чата, §5.2 rev): get_me при первом
        вызове, результат кешируется (self._user_me). None при
        недоступном клиенте или сбое — запись истории без автора
        аккаунта (конвейер жив), повторная попытка на следующем
        вызове (как у _bot_identity)."""
        me = getattr(self, '_user_me', None)
        if not me:
            uapi = self._route_user_api()
            if uapi is None:
                return None, None
            try:
                me = uapi.get_me_quiet() or {}
            except Exception:
                return None, None
            if not me:
                return None, None
            self._user_me = me
        name = (str(me.get('first_name') or '').strip()
                or str(me.get('username') or '').strip())
        return me.get('id'), (name or None)

    # ---- сокет: accept и обработчик соединения ---------------------------------

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                conn, _addr = self._server.accept()
            except OSError:
                break   # сокет закрыт — демон останавливается
            threading.Thread(target=self._handle_conn, args=(conn,),
                             daemon=True).start()

    def _handle_conn(self, conn):
        """Одно соединение: запрос → операция → ответ (один JSON-строкой)."""
        try:
            conn.settimeout(30)
            req = _recv_line(conn)
        except (OSError, ValueError, CommandError):
            conn.close()
            return
        try:
            if not isinstance(req, dict) or req.get('auth') != self.cfg.agent_auth:
                resp = {'ok': False, 'error': 'неверный auth-токен'}
            else:
                op = str(req.get('op') or '')
                fn = (getattr(self, 'op_' + op, None)
                      if op and all(c.isalnum() or c == '_' for c in op)
                      else None)
                if fn is None:
                    resp = {'ok': False, 'error': f'неизвестная операция: {op}'}
                else:
                    resp = dict(fn(req))
                    resp.setdefault('ok', True)
        except CommandError as e:
            resp = {'ok': False, 'error': str(e)}
        except TelegramError as e:
            resp = {'ok': False, 'error': str(e)}
        except Exception as e:   # сбой одного запроса не роняет демон
            resp = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
        try:
            _send_line(conn, resp)
        except OSError:
            pass
        finally:
            conn.close()

    def op_stop(self, req):
        self._stop_reason = 'команда stop'
        self.stop_event.set()
        return {'stopping': True, 'pid': os.getpid()}

    def op_restart(self, req):
        """Перезапуск без гонки (фаза 16).

        Прямой «stop + serve» гонится: agent stop асинхронна (старый
        демон живёт ~2 с), serve сразу после получает «сессия уже
        работает» — и замена не поднимается. Здесь: квитанция уходит
        сразу, спавним detached-дочку с флагом ожидания (она ждёт
        освобождения порта и поднимает serve), этот демон
        останавливается после дренажа очереди харнеса — модель успевает
        доехать ответом-подтверждением в чат.

        п104′ (решение владельца 2026-12-25): аргумент continue (bool) —
        перезапуск с продолжением: ключ целевой сессии едет в ENV
        (RESTART_CONT_ENV), новый демон на старте инжектит в её очередь
        «Демон перезапущен (pid X → Y), продолжай работу» — модель
        просыпается и продолжает. Цель: сессия хода, откуда вызвали
        рестарт (в группе — «chat:author»); без контекста хода (сокет/
        CLI) — личка владельца (рестарт — дело админа). п141 (решение
        владельца 2026-12-27): continue — ОБЯЗАТЕЛЬНЫЙ аргумент (схема
        тула + отказ оп без него): глитч 2026-12-27 — restart вызвали
        с {} и план продолжения потерялся молча; дефолт не менялся —
        тихий перезапуск только явным false (отчёт о замене как
        раньше).
        """
        # Оп получает весь запрос (сокет: params + op/auth; харнес:
        # аргументы инструмента) — «нет аргументов» = всё кроме
        # op/auth/continue (п104′)
        extra = sorted(k for k in (req or {})
                       if k not in ('op', 'auth', 'continue'))
        if extra:
            raise CommandError('у restart есть только аргумент continue '
                               '— обязательный (см. help agent)')
        # п141 (решение владельца 2026-12-27): continue — ОБЯЗАТЕЛЬНЫЙ
        # аргумент (схема тула + эта проверка): модель обязана передать
        # его явно; тихий перезапуск — только явный false
        if 'continue' not in (req or {}):
            raise CommandError(
                'restart: аргумент continue обязателен — true, если '
                'планируешь делать что-то сразу после перезапуска '
                '(новый демон разбудит этот чат записью «продолжай '
                'работу»), false — тихий перезапуск')
        cont = req['continue']
        if not isinstance(cont, bool):
            raise CommandError('restart: continue — логический аргумент '
                               '(true/false)')
        # п104′: цель продолжения — сессия вызывающего хода (в группе —
        # «chat:author»); без контекста хода — личка владельца. None
        # (владелец не задан) — рестарт без инжекта (warning в логе)
        cont_chat = None
        if cont:
            cont_chat = (getattr(self, '_harness_session_key', None)
                         or getattr(self, '_harness_chat', None)
                         or self._confirm_chat())
            cont_chat = str(cont_chat) if cont_chat is not None else None
            if cont_chat is None:
                self.log.warning('п104′: continue запрошен, но цель не '
                                 'определена (нет контекста хода и '
                                 'owner_id) — перезапуск тихий')
        with self.lock:
            if self._restarting:
                # п46: информативный отказ — что держит дренаж и сколько
                # осталось до форс-стопа (сухое «уже выполняется»
                # модель принимала за вечное зависание)
                raise CommandError(self._restart_busy_hint())
            self._restarting = True
            self._restart_deadline = time.time() + self._drain_timeout
        try:
            # п46: значение флага — секунды ожидания порта для дочки
            # (дренаж + запас): дочка не сдаётся раньше, чем старый
            # демон гарантированно мёртв (координация потолков).
            # RESTART_REPORT_ENV: pid старого демона для отчёта замены
            # (фича 2026-12-22: отчёт на ЛЮБОЙ перезапуск — вызов
            # инструмента и CLI agent restart сходятся здесь)
            env = {RESTART_WAIT_ENV:
                   str(self._drain_timeout + RESTART_PORT_MARGIN),
                   RESTART_REPORT_ENV: str(os.getpid())}
            if cont_chat:
                # п104′: цель продолжения — новый демон инжектит
                # «продолжай работу» в её очередь на старте
                env[RESTART_CONT_ENV] = cont_chat
            proc = spawn_detached([], self.ctx, extra_env=env)
        except OSError as e:
            with self.lock:
                self._restarting = False
            raise CommandError(
                f'не удалось запустить замену демона: {e}') from e
        # п105: замена сохраняется для handshake перед стопом
        # (_restart_stop): умерла — старый демон продолжает работу
        self._restart_proc = proc
        self.log.info('демон: перезапуск запрошен pid=%s — замена pid=%s '
                      'ждёт порт; стоп после дренажа харнеса%s',
                      os.getpid(), proc.pid,
                      f'; продолжение → сессия {cont_chat}' if cont_chat
                      else '')
        threading.Thread(target=self._restart_stop, daemon=True).start()
        return {'restarting': True, 'pid': os.getpid(),
                'child_pid': proc.pid, 'port': self.cfg.agent_port,
                'drain_sec': self._drain_timeout,
                'continuation': cont_chat}

    def _inject_continuation(self):
        """п104′ (решение владельца 2026-12-25): перезапуск с
        продолжением — новый демон на старте кладёт в очередь харнеса
        запись «Демон перезапущен (pid X → Y), продолжай работу»
        (прецедент задания-задачи _schedule_task: прямой put,
        admin=True — автономный ход с инструментами).

        Значение флага (RESTART_CONT_ENV) — ключ сессии вызывающего
        хода: личный чат — «chat», групповой — «chat:author» (п101).
        Очередь харнеса ключуется chat_id, а сессионный ключ ход
        собирает из chat_type+author_id (_harness_turn) — разбираем:
        составной ключ → group-запись с автором (ход пойдёт в админ-
        сессию группы), одиночный — личка. Вызывается из run();
        без флага — no-op. Харнес выключен — warning, перезапуск
        тихий (запись некуда положить)."""
        chat = self._restart_continue_chat
        if not chat:
            return    # обычный старт/тихий перезапуск — продолжения нет
        if self.harness is None or self._harness_q is None:
            self.log.warning('п104′: флаг продолжения есть, но харнес '
                             'выключен — запись потеряна (чат=%s)', chat)
            return
        chat = str(chat)
        if ':' in chat:
            cid, aid = chat.rsplit(':', 1)
            chat_type = 'group'
        else:
            cid, aid = chat, chat
            chat_type = None
        old = self._restart_report_from or '?'
        text = (RESTART_CONT_MARK
                + f'Демон перезапущен (pid {old} → {os.getpid()}), '
                  'продолжай работу.')
        d = {'text': text,
             'admin': True,
             'author_id': aid,          # псевдо-автор (прецедент п54)
             'message_id': None,
             'date': time.time()}
        if chat_type:
            d['chat_type'] = chat_type  # групповой ключ → сессия хода
        self._harness_q.put((cid, d))
        self.log.info('п104′: продолжение инжектнуто — очередь харнеса '
                      'чат=%s', chat)

    def _report_restart(self):
        """Отчёт о перезапуске демона в чат бота (фича, решение
        владельца 2026-12-22: демон перезапущен — замена подаёт отчёт;
        охват — ЛЮБОЙ перезапуск: вызов инструмента restart и CLI
        agent restart сходятся в op_restart, который ставит флаг
        RESTART_REPORT_ENV). Канал — _confirm_chat() (личка
        владельца, тот же канал, что у задач на подтверждение).
        Вызывается из run() в фоне. Сбой отправки — warning в лог
        (отчёт декоративен, демон от него не падает)."""
        if not self._restart_report_from:
            return    # обычный старт — отчёт не нужен
        chat = self._confirm_chat()
        if chat is None:
            self.log.warning('отчёт о перезапуске: owner_id не задан '
                             '— отчёт пропущен')
            return
        note = (f'🔄 Демон перезапущен: pid {self._restart_report_from}'
                f' → pid {os.getpid()}, версия v{__version__}')
        try:
            self.api.send_message(chat, note)
            self.log.info('отчёт о перезапуске: отправлен в чат %s', chat)
        except Exception as e:
            self.log.warning('отчёт о перезапуске: сбой отправки: %s', e)

    def _push_bot_menu(self):
        """Пуш меню команд бота на старте (решение владельца
        2026-12-22: ручной setcommands удалён — меню пушится само).
        Двухуровневая схема (уточнение владельца 2026-12-22,
        v1.48.193 — утреннее решение v1.48.188 убирало /status у
        ВСЕХ, а нужно было только у обычных пользователей):
        базовое меню (stop/wipe) — все личные чаты
        (scope=all_private_chats — в группах не светим); личный чат
        владельца (BotCommandScopeChat — приоритет выше
        all_private_chats) — базовое + /status. /start в меню не
        светится ни у кого (решение владельца 2026-12-22, п99;
        команда работает — harness.START_COMMANDS). Описания
        по-русски.
        Best-effort: сбой каждого вызова — warning в лог, демон жив
        (меню не критично для конвейера), базовый пуш не блокирует
        админские. Идемпотентно — перезапуск перезатирает меню тем
        же списком. Вызывается из run() в фоне (прецедент
        _report_restart)."""
        try:
            self.api.set_my_commands([dict(c) for c in BOT_ADMIN_COMMANDS],
                                     scope='all_private_chats',
                                     language_code='ru')
            base_names = ', '.join('/' + c['command']
                                   for c in BOT_ADMIN_COMMANDS)
            self.log.info('демон: меню бота запушено: %s (личные чаты)',
                          base_names)
        except Exception as e:
            self.log.warning('демон: меню бота не запушено: %s', e)
        # Меню личного чата владельца: базовое + /status.
        # Bot API ждёт chat_id Integer — ID владельца в конфиге
        # строка; сбой конвертации/вызова — warning.
        aid = self.owner_id
        if aid:
            try:
                self.api.set_my_commands(
                    [dict(c) for c in BOT_ADMIN_CHAT_COMMANDS],
                    scope={'type': 'chat', 'chat_id': int(aid)},
                    language_code='ru')
                admin_names = ', '.join('/' + c['command']
                                        for c in BOT_ADMIN_CHAT_COMMANDS)
                self.log.info('демон: меню владельца запушено (чат %s): %s',
                              aid, admin_names)
            except Exception as e:
                self.log.warning('демон: меню владельца не запушено '
                                 '(чат %s): %s', aid, e)

    def _restart_busy_hint(self):
        """Подсказка при повторном restart (п46): что держит дренаж
        (занятый ход / размер очереди) и сколько до форс-стопа.
        Вызывается под lock не обязана — состояния берёт под lock."""
        with self.lock:
            busy = self._harness_busy
            pending = (self._harness_q.qsize()
                       if self._harness_q is not None else 0)
            deadline = self._restart_deadline
        hold = []
        if busy:
            hold.append('занят ход харнеса')
        if pending:
            hold.append(f'очередь: {pending}')
        left = (deadline - time.time()) if deadline else 0.0
        if left > 0:
            return ('перезапуск уже выполняется: демон дренирует харнес'
                    + (f' ({", ".join(hold)})' if hold else '')
                    + f' — форс-стоп через ~{left:.0f} с')
        return ('перезапуск уже выполняется: потолок дренажа превышен — '
                'демон завершается (форс-стоп)')

    def _restart_stop(self):
        """Стоп после дренажа: пока worker отвечает или очередь не пуста
        — ждём (ответ-подтверждение должен доехать в чат); потолок
        self._drain_timeout (п46: конфиг harness.restart_drain_timeout;
        п50 ч.2: эффективный потолок = max(конфиг, SHELL_MAX_TIMEOUT) —
        «при остановке демон выбирает больший таймаут», решение
        владельца 2026-12-22) — потом форс-стоп (демон не висит вечно).
        """
        deadline = time.time() + self._drain_timeout
        while time.time() < deadline:
            with self.lock:
                busy = self._harness_busy
                pending = (self._harness_q.qsize()
                           if self._harness_q is not None else 0)
            if not busy and not pending:
                break
            time.sleep(0.2)
        else:
            self.log.warning('демон: перезапуск — харнес не опустел за '
                             '%g с — форс-стоп', self._drain_timeout)
        # Handshake перед стопом (п105, решение владельца
        # 2026-12-24): если замена уже умерла — перезапуск
        # отменяется, старый демон продолжает работу (иначе
        # система оставалась без демона: авто-перезапуск при
        # падении удалён — решение владельца 2026-12-22). Окно
        # grace: замена могла ещё стартовать (валидация/импорты)
        # — смерть в окне есть вердикт; жива после grace — ждёт
        # порт (без нас не продолжит), стоп как раньше. Стаб без
        # poll() (старые тесты) — проверки нет. Остаточный риск:
        # смерть замены в окне между проверкой и освобождением
        # порта — приемлемо (задокументировано в п105).
        proc = self._restart_proc
        poll = getattr(proc, 'poll', None) if proc is not None else None
        if callable(poll):
            deadline = time.time() + self._restart_handshake_grace
            while True:
                rc = poll()
                if rc is not None:
                    with self.lock:
                        self._restarting = False
                        self._restart_deadline = None
                        self._restart_proc = None
                    self.log.warning(
                        'демон: замена не поднялась (код возврата %s) — '
                        'перезапуск отменён: старый демон продолжает '
                        'работу', rc)
                    self._notify_restart_aborted(rc)
                    return
                if time.time() >= deadline:
                    break
                time.sleep(0.2)
        self._stop_reason = 'перезапуск: дренаж завершён'
        self.stop_event.set()

    def _notify_restart_aborted(self, rc):
        """Уведомление об отмене перезапуска (п105): замена демона не
        поднялась — старый демон продолжает работу. Канал —
        _confirm_chat() (личка первого админа, тот же канал, что у
        отчёта п96). Сбой отправки — warning в лог (демон от него не
        падает: отмена уже свершилась)."""
        chat = self._confirm_chat()
        if chat is None:
            self.log.warning('перезапуск отменён: админы не настроены — '
                             'уведомление пропущено')
            return
        note = (f'⚠️ Перезапуск не удался: демон-замена не поднялся '
                f'(код возврата {rc}) — старый демон '
                f'(pid {os.getpid()}) продолжает работу; '
                f'подробности — logs.jsonl')
        try:
            self.api.send_message(chat, note)
            self.log.info('перезапуск отменён: уведомление отправлено '
                          'в чат %s', chat)
        except Exception as e:
            self.log.warning('перезапуск отменён: сбой отправки: %s', e)

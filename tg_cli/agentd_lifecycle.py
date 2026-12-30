"""Жизненный цикл демона: инициализация, run/shutdown/poll, пересылка/
комнаты/spam и тики индикатора/очереди/планировщика/счётчика (тики
слиты сюда — п152 батч 3, вариант B решения владельца 2026-12-27;
миксин AgentDaemon). Методы используют состояние демона через self."""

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
from .agentd_interaction import SentExtra
from .agentd_tools import HARNESS_TOOL_SCHEMAS
from .agentd_util import (AGENT_TYPING_CAP, AGENT_TYPING_REFRESH,
                          ALLOWED_UPDATES, FORWARD_MIRROR_SEARCH_LIMIT,
                          FORWARD_MIRROR_WINDOW_SEC, RAW_RING,
                          RESTART_HANDSHAKE_GRACE, SCHED_TASK_MARK,
                          SCHED_TEXT_MARK, SENT_LOG_CAP, _chat_not_found,
                          _mirror_cands, _sched_late_note)
from .api import TelegramError
from .commands import CommandError, _agent_out
from .config import harness_config_error, token_error
from .harness import (ClientOpts, CtxOpts, Harness, InstrOpts, LLMClient,
                      RunOpts, SessionStore, TokenBudget, WebSearchBudget)
from .logging_setup import get_logger as _get_log
from .mcp import McpManager, McpManagerOpts


class LifecycleMixin:
    """Миксин AgentDaemon: методы работают с состоянием демона через self."""

    def _init_user_login(self):
        """Dual-режим (USER_ASISTANCE.md §9, решение владельца
        2026-12-20): user_login_enabled — демон стартует с постоянным
        user-клиентом (Telethon) в дополнение к боту. Валидация как у
        харнеса: enabled без api_id/api_hash — отказ старта; сессии
        нет/невалидна — деградация (bot-only + маркер статуса), старт
        не отказываем. Подключение — в фоне (run → _user_login_start):
        сеть не блокирует запуск бота. Перенос дословный из
        __init__."""
        self._user.user_api = None
        # disabled|connecting|connected|awaiting_login|error
        self._user._user_state = 'disabled'
        self._user._user_info = None      # {'id', 'first_name', 'username'}
        self._user._user_me = None        # get_me аккаунта (автор исход. от аккаунта)
        self._user._user_error = None     # текст последней ошибки (состояние error)
        self._user._user_drained = 0      # вычерпано user-апдейтов (дренаж, §5.1)
        self._user._user_thread = None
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
                self._user._user_state = 'connecting'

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
        self._core._tool_schemas = list(HARNESS_TOOL_SCHEMAS)
        # Модель суммаризации (фаза 5): второй клиент тем же
        # endpoint; не задана — None (фолбэк на клиент сессии)
        _summary_client = None
        _cm = self.cfg.harness_compaction_model
        if _cm:
            _summary_client = LLMClient(
                self.cfg.harness_base_url, self.cfg.harness_api_key,
                _cm, opts=ClientOpts(temperature=self.cfg.harness_temperature))
        # Клиент сессии: ручка LLMAbort — жёсткое прерывание
        # блокирующего вызова (п50): /stop закрывает сокет;
        # температура (п57) — дефолт 0.5, харнес всегда шлёт
        _llm_client = LLMClient(
            self.cfg.harness_base_url, self.cfg.harness_api_key,
            self.cfg.harness_model,
            opts=ClientOpts(temperature=self.cfg.harness_temperature))
        self._turn._harness_abort = _llm_client.abort
        self._core.harness = Harness(
            _llm_client,
            sessions=SessionStore(
                Path(session_file),
                max_bytes=self.cfg.harness_session_max_mb * 1024 * 1024,
                retention_days=self.cfg.harness_session_retention_days),
            # Холдеры параметров (п155 R0917): ход (генерация +
            # тулзы), бюджет/компактификация, инструкции
            run=RunOpts(
                max_iters=self.cfg.harness_max_iters,
                # Уровень усилия размышлений (п111): шлётся только
                # ходами админа (решение владельца 2026-12-24)
                reasoning_effort=self.cfg.harness_reasoning_effort,
                prompts=self.cfg.harness_prompts,
                executor=self._harness_tool,
                tool_schemas=self._core._tool_schemas,
                # п50: чекпоинт жёсткого прерывания — событие
                # chat-scoped (_check_interrupt ставит только при
                # совпадении чата хода)
                interrupt_check=self._harness_interrupted,
                summary_client=_summary_client),
            ctx=CtxOpts(
                budget=TokenBudget(self.cfg.harness_token_cap_per_day),
                context_tokens_user=self.cfg.harness_context_tokens_user,
                context_tokens_admin=self.cfg.harness_context_tokens_admin,
                compact_keep=self.cfg.harness_compact_keep,
                background=self.cfg.harness_compaction_background,
                compact_buffer=self.cfg.harness_compact_buffer,
                # Счётчики токенов выживают рестарт (п92 → реестр:
                # решение владельца 2026-12-25, файл harness.usage.json
                # упразднён): meta harness_usage в runtime.db рядом с
                # конфигом; запись — периодически (_counter_tick) +
                # при выключении демона (shutdown)
                usage_store=self.cfg.runtime),
            instr=InstrOpts(
                # Инструкции AGENTS.md (2026-12-21, вариант А по образцу
                # opencode): глобальный файл по умолчанию — AGENTS.md
                # рядом с конфигом (нет файла — молча пропускается)
                agents_md=self.cfg.harness_agents_md,
                agents_md_global=(self.cfg.harness_agents_md_global or
                                  str(Path(self.cfg.path).parent
                                      / 'AGENTS.md')),
                agents_md_extra=self.cfg.harness_agents_md_extra,
                workdir=self.cfg.harness_workdir))
        # MCP (HARNESS.md «MCP: план поддержки», фазы 3-4):
        # настроенные локальные stdio-серверы; старт
        # асинхронный (потоки-супервайзеры; ход ждёт новые
        # серверы grace'ом — wait_grace в _harness_loop); отказ
        # сервера — backoff-повторы, остальные стартуют.
        # Отложенные тулзы: mcp-config.jsonc рядом с конфигом
        # (JSONC; п124 2026-12-26 — переименование из
        # harness.mcp.json, миграция при старте; TTL 30 дней)
        self._core._mcp = McpManager(
            self.cfg.harness_mcp,
            opts=McpManagerOpts(
                call_timeout=self.cfg.harness_mcp_call_timeout,
                workdir=self.cfg.harness_workdir,
                base_schemas=self._core._tool_schemas,
                sink=self._core._tool_schemas,
                retained_path=(Path(self.cfg.path).parent
                               / 'mcp-config.jsonc')))
        self._core._mcp.start_all()
        # Дневной потолок websearch (п48): счётчик в памяти,
        # сброс при рестарте — как TokenBudget; инструменты
        # только у админа — по-user счётчик не нужен
        self._core._web_search_budget = WebSearchBudget(
            self.cfg.harness_websearch_max_per_day)
        self._turn._harness_q = queue.Queue()

    def _init_token_check(self):
        """Отказ старта с понятной причиной: токен не задан (keyring
        пуст) или харнес-конфиг невалиден. Перенос дословный из
        __init__."""
        # Секреты демон только читает (п103 уровень 1, п106): только
        # keyring — Config._secret_get; легаси-поля старых конфигов
        # игнорируются (решение владельца 2026-12-23: на старте демон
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
        self._counters.offset = (self._load_offset() if offset is None
                       else offset)
        # Первая запись за жизнь демона — info-строка в журнал
        # (владелец 2026-12-22): наблюдаемость персиста; последующие
        # записи молчат (каждая пачка — было бы спамом)
        self._counters._offset_logged = False

    def _init_restart(self, restart_report_from, restart_continue_chat):
        """Состояние остановки/перезапуска демона: причина, дренаж,
        замена из spawn_detached, отчёт и ключ продолжения. Перенос
        дословный из __init__."""
        # Причина остановки для журнала (решение владельца
        # 2026-12-25): ставит триггер (команда stop / дренаж
        # перезапуска / Ctrl+C / конец демо); строка «стоп» в
        # журнале — с причиной
        self._restart._stop_reason = ''
        self._restart._restarting = False    # перезапуск запрошен (оп restart)
        self._restart._restart_deadline = None  # момент форс-стопа дренажа (п46:
                                       # подсказка при повторном restart)
        # Замена демона из spawn_detached (п105, решение владельца
        # 2026-12-24): _restart_stop после дренажа проверяет её
        # состояние (handshake) — умерла: перезапуск отменяется,
        # старый демон продолжает работу. None — проверки нет
        # (перезапуск не запрашивался; стабы тестов без poll())
        self._restart._restart_proc = None
        self._restart._restart_handshake_grace = RESTART_HANDSHAKE_GRACE
        # Pid старого демона для отчёта о перезапуске (фича 2026-12-22):
        # ставит дочка перезапуска (флаг RESTART_REPORT_ENV, _agent_serve);
        # None — отчёт не нужен (обычный старт)
        self._restart._restart_report_from = restart_report_from
        # Ключ сессии для продолжения после перезапуска (п104′): ставит
        # дочка перезапуска (флаг RESTART_CONT_ENV, _agent_serve); новый
        # демон на старте инжектит в её очередь «продолжай работу»
        # (_inject_continuation). None — обычный старт/тихий перезапуск
        self._restart._restart_continue_chat = restart_continue_chat
        # Потолок дренажа (п46): конфиг harness.restart_drain_timeout
        # (мусор/отсутствие — дефолт RESTART_DRAIN_TIMEOUT внутри
        # свойства); дочка перезапуска ждёт порт на этот потолок + запас.
        # п50 ч.2 (решение владельца 2026-12-22): при остановке демон
        # берёт БОЛЬШИЙ таймаут — max(конфиг, SHELL_MAX_TIMEOUT): ход
        # с длинной shell/code-командой (до 600 с) доедет, а не будет
        # форс-стоплен посреди команды
        self._run._drain_timeout = max(
            float(self.cfg.harness_restart_drain_timeout),
            float(harness_tools.SHELL_MAX_TIMEOUT))

    def _init_steering(self):
        """Состояние хода харнеса: занятость воркера, steering-inbox,
        жёсткое прерывание. Перенос дословный из __init__."""
        self._turn._harness_busy = False  # worker отвечает прямо сейчас
        # Steering (HARNESS.md «Steering: сообщения во время хода — в
        # LLM», план 2026-12-20): чей ход активен (воркер внутри
        # _harness_answer) и inbox сообщений, пришедших во время хода
        # — внедряются в текущий ход на границе шага (opencode).
        # Под self.lock: поток опроса пишет, воркер читает
        self._turn._harness_turn_chat = None
        # гейт steering по автору (п101, решение владельца
        # 2026-12-22): в активный ход внедряются сообщения ТОГО ЖЕ
        # автора — чужое сообщение чата уходит в очередь (свой ход)
        self._turn._harness_turn_author = None
        self._turn._harness_steer = {}
        # Жёсткое прерывание хода харнеса (п50, решение владельца
        # 2026-12-21): /stop админа из чата АКТИВНОГО хода — событие
        # chat-scoped (ставит поток опроса в _check_interrupt,
        # чекпоинты харнеса проверяют через _harness_interrupted;
        # сброс — в начале каждого хода _harness_turn). Ручка
        # LLMAbort — разрыв блокирующего вызова модели (транспорт
        # http.client закрывает сокет); ставится при старте харнеса
        self._turn._harness_stop = threading.Event()
        self._turn._harness_abort = None

    def _init_counters(self):
        """Счётчики и буферы в памяти: inbox, Ring, лимиты, баны,
        медиа-индекс. Перенос дословный из __init__."""
        self._inbox.inbox = []             # принятые сообщения (list, порядок)
        self._inbox.cursor = 0             # позиция прочитанного (двигают poll/
                                    # wait и харнес по завершённым ходам,
                                    # п100 — «прочитано» = обработано)
        self._inbox.sent_lines = 0         # метка ответа (send/skip)
        self._inbox.inbox_bytes = 0        # приблизительный объём inbox (байты)
        self._inbox.received = 0
        self._inbox.dropped = 0
        self._inbox.harness_dropped = 0  # п52: отброшено переполненной
                                  # очереди харнеса (счётчик — agent
                                  # status; уведомление — в чат)
        self._counters.fails = 0
        self._counters.raw_ring = deque(maxlen=RAW_RING)   # сырые апдейты (tail)
        self._counters.last_error = None
        self._counters.empty = 0              # подряд пустых опросов (демо-останов)
        self._guards.hacks = {}             # author_id → число попыток
        self._guards.banned = set()         # author_id, превысившие порог
        self._guards.spam_windows = {}      # п20: author_id → deque меток (окно 60 с)
        self._guards.spam_drops = {}        # п20: author_id → число отброшенных лимитом
        self._guards.strangers = {}         # author_id → {'name', 'first_seen'}
        self._guards.stranger_ok = set()    # временно разрешённые писать
        self._counters.media_index = {}       # «chat:message_id» → file_id (download)
        self._store.sent_log = deque(maxlen=SENT_LOG_CAP)  # исходящие (п43)
        self._ui.interrupt = False      # флаг прерывания (стоп-слово админа)
        self._ui.interrupt_info = None  # подробности последнего прерывания

    def _init_persistence(self):
        """Персистентное хранилище: снимки файлов, история чата,
        планировщик — строятся только при harness_enabled. Перенос
        дословный из __init__."""
        # Снимки файловых изменений (п35): хранилище рядом с конфигом;
        # write/edit фиксируют прежнюю версию, snapshots/revert —
        # инструменты модели. Чистка TTL — на старте (снимки на диске
        # переживают рестарт; harness выключен — хранилище не нужно).
        self._store.snapshots = None
        # История чата (HARNESS.md «Персистентная история чата»,
        # решение владельца 2026-12-19): SQLite-аудит переписки рядом
        # с конфигом (прецедент harness.session); запись — в
        # _process_updates (входящие, независимо от ёмкости inbox) и
        # _log_sent (исходящие, фаза 3: Telegram не отдаёт боту его
        # собственные сообщения); читатель — LLM (инструмент
        # chat_history, фаза 2). None — харнес выключен (гейт
        # harness_enabled: пишем только когда есть читатель)
        self._store._chathistory = None
        # Планировщик заданий (п29 v1): персистентное хранилище —
        # таблица schedule в реестре runtime.db (п108.2); _schedule_tick
        # в главном цикле отправляет наступившие тексты в чат. Задания
        # создаются CLI (agent schedule); действие «задача для харнеса»
        # — v2 (план HARNESS.md).
        self._store.scheduler = None
        if self.cfg.harness_enabled:
            self._store.snapshots = file_snapshots.make_store(self.cfg)
            try:
                self._store.snapshots.cleanup()
            except Exception as e:      # страховка: чистка не роняет старт
                self.log.warning('снимки: чистка при старте не удалась: %s',
                                 e)
            self._store.scheduler = scheduler_mod.make_scheduler(self.cfg)
            # Файл истории: chat_history_path из конфига или дефолт
            # рядом с конфигом (относительный путь разрешается от
            # каталога конфига — Config.harness_chat_history_path)
            ch_file = (self.cfg.harness_chat_history_path
                       or str(Path(self.cfg.path).parent
                              / 'chat_history.db'))
            self._store._chathistory = chathistory.ChatHistoryStore(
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
        self._core.harness = None
        self._turn._harness_q = None
        # Voice-воркер (п55.4, решение владельца 2026-12-26): очередь +
        # поток (стартует в run()): распознавание голосовых — вне
        # главного цикла опроса; очередь живёт столько же, сколько демон
        self._core._voice_q = queue.Queue()
        # Счётчики токенов (п92 → реестр: meta harness_usage в
        # runtime.db): момент последнего периодического сохранения
        # (первый тик — через интервал)
        self._store._last_counter_save = time.time()
        # MCP (HARNESS.md «MCP: план поддержки», фаза 3): менеджер
        # настроенных stdio-серверов; None — харнес выключен или
        # серверов нет
        self._core._mcp = None
        # Картинки текущего хода (п58.2/п168): [{'name', 'mime', 'data',
        # 'message_id'}] — байты в памяти для тула download (быстрый
        # путь: картинка уже скачана для vision); на диск автоматически
        # ничего не пишется (п58.1), запись — только по явному вызову
        # модели. Сброс — в начале каждого хода (_harness_images) и
        # после хода (_harness_answer).
        self._turn_ctx._harness_media = []
        # Запись текущего хода (п58.3/п168): для download — цель ответа
        # (reply_to): админ присылает файл в одном сообщении, а
        # «сохрани на диск» отвечает на него отдельным.
        self._turn_ctx._harness_msg = None
        # Имена бота для гейта адресации в группах (п68): кешируются
        # при первом групповом сообщении (getMe); None — ещё не
        # получены (сбой — повторная попытка на следующем сообщении)
        self._core._bot_names_cache = None
        # Ответ getMe для истории исходящих (фаза 3): id + имя
        # автора; None — ещё не получен (сбой — повтор на отправке)
        self._core._bot_me = None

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

    def _poll_fetch(self):
        """get_updates с терпимостью к таймауту (сеть молчит —
        продолжаем сидеть). Перенос дословный из run. Возврат
        (ups, err)."""
        try:
            return self.api.get_updates(offset=self._counters.offset, timeout=2,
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
            self._counters.empty = 0
            return False
        self._counters.empty += 1
        if self.ctx.demo and self._counters.empty >= 2:
            self._restart._stop_reason = 'демо: апдейты закончились'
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
        # п152 (батч 3, паттерн п55.1): ленивое чтение фасада —
        # тесты патчат agentd.server_socket; detached — в
        # agentd.py (тесты патчат agentd._detached_cached).
        from . import agentd
        detached = agentd.detached
        server_socket = agentd.server_socket
        self._run._server = server_socket(self.cfg)
        threading.Thread(target=self._accept_loop, daemon=True).start()
        if self._core.harness is not None:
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
        if self._user._user_state == 'connecting':
            # Dual-режим (USER_ASISTANCE.md §9): user-клиент в фоне —
            # сеть не блокирует запуск бота
            self._user._user_thread = threading.Thread(
                target=self._user_login_start, daemon=True)
            self._user._user_thread.start()
        receipt = {'ok': True, 'serving': True, 'pid': os.getpid(),
                   'mode': self._run.mode,
                   'detached': detached(), 'port': self.cfg.agent_port}
        if self._run.filt_allow:
            receipt['allow'] = sorted(self._run.filt_allow)
        if self._run.owner_id:
            receipt['owner_id'] = self._run.owner_id
        _agent_out(receipt)
        sys.stdout.flush()
        self.log.info('демон: старт pid=%s v%s тип=%s mode=%s allow=%s '
                      'owner_id=%s порт=%s', os.getpid(), __version__,
                      'перезапуск (замена)' if self._restart._restart_report_from
                      else 'запуск',
                      self._run.mode, receipt.get('allow'),
                      self._run.owner_id, self.cfg.agent_port)
        # Меню команд бота (решение владельца 2026-12-22: ручной
        # setcommands удалён — меню пушится автоматически на каждом
        # старте); в фоне — сеть не блокирует старт (прецедент
        # _report_restart ниже)
        threading.Thread(target=self._push_bot_menu, daemon=True).start()
        if self._restart._restart_report_from:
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
                        self._counters.fails, self._counters.last_error = 0, None
                        if self._poll_count_empty(new):
                            break  # демо: апдейты закончились
                        continue
                    except Exception as e:   # сбой обработки — тоже переживаем
                        err = e
                # сбой (сеть/API/обработка) не роняет сессию: пауза с
                # backoff и повтор; состояние отказа видно в agent status
                self._fail(err)
        except KeyboardInterrupt:
            self._restart._stop_reason = 'Ctrl+C'
        finally:
            self.shutdown()
        _agent_out({'ok': True, 'stopped': True, 'received': self._inbox.received,
                    'dropped': self._inbox.dropped,
                    'harness_dropped': self._inbox.harness_dropped,
                    'strangers': len(self._guards.strangers)})

    def shutdown(self, reason=None):
        """Закрыть сокет демона (файлов сессии больше нет).
        reason — причина для журнала (по умолчанию — поставленная
        триггером: команда stop / дренаж перезапуска / Ctrl+C /
        конец демо; пустая — «причина не указана»)."""
        reason = reason or getattr(self._restart, '_stop_reason', '') \
            or 'причина не указана'
        self.stop_event.set()
        # Счётчики токенов (п92, владелец 2026-12-22): сохранить при
        # выключении (помимо периодического _counter_tick) — иначе
        # расход с последнего сохранения терялся бы
        h = getattr(self._core, 'harness', None)
        if h is not None:
            h.persist_usage()
        # Offset апдейтов (п53 ч.2): сохранить при выключении (помимо
        # персиста на границе батча в _process_updates) — последний
        # батч гарантированно записан
        self._persist_offset()
        # MCP-дочки (HARNESS.md «MCP: план поддержки», фазы 3-4):
        # останавливаем до выхода — иначе сироты при дренаже/
        # рестарте (паттерн — как у shell-инструмента)
        mcp = getattr(self._core, '_mcp', None)
        if mcp is not None:
            mcp.stop_all()
        # Dual-режим (USER_ASISTANCE.md §9): закрыть user-клиент — сессия
        # персистится, session-файл освобождён (инвариант одного
        # владельца: CLI user login/logout — при остановленном демоне)
        uapi = getattr(self._user, 'user_api', None)
        if uapi is not None:
            # п186: финальный дренаж ПЕРЕД close — события, пришедшие
            # после последнего тика дренажа (USER_UPDATES_DRAIN_SEC),
            # лежат в очереди; close выбрасывает её вместе с клиентом,
            # а Telethon не передоставит (pts сессии уже сдвинут —
            # апдейт был получен). Живой кейс 2026-12-30: сообщение
            # 188506 (Принц Кель, чат 716828753) потеряно в окне
            # перезапуска. Best-effort: сбой дренажа остановку не роняет.
            try:
                n = self._user_drain_once()
                if n:
                    self.log.info('демон: финальный дренаж user-очереди: '
                                  '%s апдейтов (остановка)', n)
            except Exception:
                pass    # остановка не должна падать
            try:
                uapi.close()
            except Exception:
                pass    # остановка не должна падать
            self.log.info('демон: user-клиент закрыт')
        try:
            if self._run._server is not None:
                self._run._server.close()
        except OSError:
            pass
        self.log.info('демон: стоп причина=%s received=%s dropped=%s '
                      'harness_dropped=%s strangers=%s', reason,
                      self._inbox.received, self._inbox.dropped, self._inbox.harness_dropped,
                      len(self._guards.strangers))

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
        api = self._user.user_api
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
        store = getattr(self._store, '_chathistory', None)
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
                chathistory.SearchFilter(
                    query=text or None,
                    since=int(fdate) - FORWARD_MIRROR_WINDOW_SEC,
                    until=int(fdate) + FORWARD_MIRROR_WINDOW_SEC),
                limit=FORWARD_MIRROR_SEARCH_LIMIT)
        except Exception as e:
            self.log.warning('пересылка: зеркало — поиск не удался '
                             'чат=%s сообщение=%s: %s',
                             d.get('chat_id'), d.get('message_id'), e)
            rows = None
        cands = _mirror_cands(rows, text, media, d.get('chat_id'))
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
            unread = max(0, len(self._inbox.inbox)
                         - min(self._inbox.cursor, len(self._inbox.inbox)))
            if unread >= cnt_lim:
                return False
        if mb_lim and self._inbox.inbox_bytes + line_b > mb_lim * 1024 * 1024:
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
            win = self._guards.spam_windows.get(author)
            if win is None:
                win = self._guards.spam_windows[author] = deque()
            while win and now - win[0] >= 60.0:
                win.popleft()
            if len(win) >= limit:
                return False
            win.append(now)
            return True

    # ---- поддержание индикатора и очередь отложенной отправки ------------------

    def _typing_raise(self, msgs):
        """Best-effort «печатает…» для чатов из сообщений (poll/wait --typing).

        Индикатор поднимается только по явному флагу вызывающей стороны:
        сообщение принято в работу. Ошибка sendChatAction не фатальна —
        счётчик поднятого попадает в квитанцию (typing).
        """
        raised = 0
        for cid in dict.fromkeys(m.get('chat_id') for m in msgs
                                 if m.get('chat_id') is not None):
            try:
                self.api.send_chat_action(cid)
                raised += 1
            except TelegramError:
                pass
        return raised

    def _typing_tick(self):
        """Поддержание «печатает…» (вызывается каждый виток).

        Пока окно «взято в работу, но ещё не отвечено» активно (cursor
        прошёл сообщения после метки ответа) — продлевает индикатор раз
        в AGENT_TYPING_REFRESH секунд; потолок AGENT_TYPING_CAP страхует
        от вечного тления, если ответа не будет. Состояние времени — в tk.
        В харнес-режиме ветка cursor выключена (п100): «печатает…»
        держит _harness_typing всё время хода, а курсор здесь двигает
        харнес по завершённых ходах — ветка дала бы фантомное
        «печатает…» после доставки ответа.
        """
        with self.lock:
            # getattr: голые демоны тестов (__new__ без __init__) —
            # атрибут harness есть только у реального демона
            active = (getattr(self._core, 'harness', None) is None
                      and len(self._inbox.inbox) > self._inbox.sent_lines
                      and self._inbox.cursor > self._inbox.sent_lines)
            chats = []
            if active:
                for m in self._inbox.inbox[self._inbox.sent_lines:]:
                    cid = m.get('chat_id')
                    if cid is not None and cid not in chats:
                        chats.append(cid)
        now = time.time()
        if not active:
            self._ui.tk['since'] = None
            return
        if self._ui.tk['since'] is None:
            self._ui.tk['since'] = now
        if now - self._ui.tk['since'] >= AGENT_TYPING_CAP:
            return
        if now - self._ui.tk['last_fire'] < AGENT_TYPING_REFRESH:
            return
        self._ui.tk['last_fire'] = now
        for cid in chats:
            try:
                self.api.send_chat_action(cid)
            except TelegramError:
                pass

    def _queue_tick(self):
        """Очередь отложенной отправки: отправить наступившее (виток).

        Ошибка отправки — tries+=1 и повтор через минуту; после трёх
        попыток запись получает поле error и больше не пробуется (видно
        в agent status). Отправленные записи уходят из очереди.
        Состояние очереди переживает рестарт — реестр runtime.db
        (п108.2): синхронизация после тика с изменениями."""
        now = time.time()
        with self.lock:
            todo = [r for r in self._run.queue
                    if not r.get('error') and r.get('send_at', 0) <= now]
        done = set()
        changed = False
        for rec in todo:
            if 'chat' not in rec or 'text' not in rec:
                rec['error'] = 'запись очереди повреждена'
                done.add(id(rec))
                continue
            try:
                # п172: «Избранное» (chat_id 0) — Bot API не
                # адресует; доставка только от аккаунта владельца
                if self._saved_messages(rec['chat']):
                    uapi = self._route_user_api()
                    if uapi is None:
                        raise TelegramError(
                            '«Избранное» (chat_id 0): доставка только '
                            'от аккаунта владельца; user-клиент не '
                            'подключён')
                    msg = uapi.send_message(rec['chat'], rec['text'],
                                            **rec.get('kwargs', {}))
                else:
                    msg = self.api.send_message(rec['chat'], rec['text'],
                                                **rec.get('kwargs', {}))
                done.add(id(rec))
                self._log_sent(rec['chat'], msg, rec['text'], 'queue',
                               SentExtra(reply_to=(rec.get('kwargs')
                                                   or {}).get('reply_to')))
            except TelegramError as e:
                if _chat_not_found(e) and not rec.get('gone'):
                    # п102 (решение владельца 2026-12-25): отдельная
                    # пометка (чат, вероятно, удалён или бот исключён);
                    # один раз на запись — флаг в памяти (схема
                    # реестра фиксирована, лишние поля не едут)
                    rec['gone'] = True
                    self.log.warning('очередь: чат=%s — chat not found: '
                                     'чат, вероятно, удалён или бот '
                                     'исключён', rec['chat'])
                rec['tries'] = rec.get('tries', 0) + 1
                changed = True
                if rec['tries'] >= 3:
                    rec['error'] = f'не отправлено за {rec["tries"]} попыток'
                else:
                    rec['send_at'] = now + 60
        if done or changed:
            with self.lock:
                if done:
                    self._run.queue = [r for r in self._run.queue
                                  if id(r) not in done]
                self._rt_save_queue()

    def _schedule_tick(self):
        """Планировщик заданий (п29 v1 + п54 v2): наступившие →
        действие по типу задания.

        type='text' (напоминание, v1) — текст в чат с пометкой
        SCHED_TEXT_MARK («[по расписанию]»): админ и модель (через
        контекст ответа) видят, что сообщение инициировано
        планировщиком. type='task' (задача для харнеса, v2) —
        _schedule_task: событие «[scheduled] Задача: …» в очередь
        харнеса чата (автономный ход, HARNESS.md «Версия 2»).

        Статус задания меняется при тике (до отправки — иначе при
        сбое сети интервал зациклится на каждом витке); результат
        доставки — confirm_delivered: ok — разовое уходит в fired
        (TTL-чистка в планировщике), сбой — задание остаётся активным
        (разовое повторится на следующем тике; интервал — when уже
        сдвинут, повтор через интервал, не шквал)."""
        if self._store.scheduler is None:
            return
        try:
            fired = self._store.scheduler.tick()
        except Exception as e:
            self.log.error('планировщик: сбой тика: %s', e)
            return
        for rec in fired:
            try:
                if rec.get('type') == 'task':
                    self._schedule_task(rec)
                    continue
                marked = SCHED_TEXT_MARK + rec['text'] + _sched_late_note(rec)
                kwargs, need_md = self._md_kwargs({})
                # п172: «Избранное» (chat_id 0) — Bot API не
                # адресует; доставка только от аккаунта владельца
                # (сбой — задание останется активным, повтор на
                # следующем тике, как при любом сбое доставки)
                if self._saved_messages(rec['chat']):
                    uapi = self._route_user_api()
                    if uapi is None:
                        raise CommandError(
                            '«Избранное» (chat_id 0): доставка только '
                            'от аккаунта владельца; user-клиент не '
                            'подключён')
                    msg = uapi.send_message(
                        rec['chat'], self._md_text(marked, need_md),
                        **kwargs)
                else:
                    msg = self.api.send_message(
                        rec['chat'], self._md_text(marked, need_md),
                        **kwargs)
                self._store.scheduler.confirm_delivered(rec['id'], True)
                self._log_sent(rec['chat'], msg, marked, 'schedule')
                self.log.info('планировщик: сработало задание %s '
                              'chat=%s', rec['id'], rec['chat'])
            except Exception as e:   # сеть/формат — задание не роняет
                # виток; confirm(False) вернёт разовое в активные
                self.log.error('планировщик: не отправлено задание %s: %s',
                               rec['id'], e)
                if _chat_not_found(e):
                    # п102 (решение владельца 2026-12-25): отдельная
                    # пометка (чат, вероятно, удалён или бот исключён)
                    self.log.warning('планировщик: чат=%s — chat not '
                                     'found: чат, вероятно, удалён или '
                                     'бот исключён', rec['chat'])
                try:
                    self._store.scheduler.confirm_delivered(rec['id'], False)
                except Exception:
                    pass

    def _counter_tick(self):
        """Периодическое сохранение счётчиков токенов (п92, владелец
        2026-12-22): каждые harness.counter_update_interval минут
        (дефолт 30; 0 — выключено). Помимо shutdown: жёсткое
        убийство демона теряет расход с последнего сохранения —
        решение владельца принято осознанно."""
        h = getattr(self._core, 'harness', None)
        if h is None or h._usage.usage_store is None:
            return
        interval = self.cfg.harness_counter_update_interval * 60
        if interval <= 0:
            return
        now = time.time()
        if now - self._store._last_counter_save < interval:
            return
        self._store._last_counter_save = now
        h.persist_usage()

    def _schedule_task(self, rec):
        """Задание-задача (п54 v2): событие → очередь харнеса чата.

        Put ПРЯМОЙ в очередь (мимо _harness_enqueue): занятый ход чата
        не прерывается и не драйвится steering'ом — событие ждёт
        конца текущего хода и становится следующим автономным ходом
        (решение владельца 2026-12-21, п54 п.5; в отличие от
        steering, в активный ход событие не внедряется). Ход
        админский (admin=True): задачу создал админ (CLI/инструмент),
        исполнять её надо инструментами.

        Фолбэк (решение владельца 2026-12-21, п54 п.d): харнес
        выключен — текст в чат как напоминание + warning. При
        текущей конструкции ветка недостижима (планировщик
        создаётся только при harness_enabled — __init__) — страховка
        на случай расхождения гейтов."""
        text = SCHED_TASK_MARK + rec['text'] + _sched_late_note(rec)
        if self._core.harness is None:
            self.log.warning('планировщик: харнес выключен — задание-'
                             'задача %s уходит в чат как текст '
                             '(фолбэк)', rec['id'])
            kwargs, need_md = self._md_kwargs({})
            msg = self.api.send_message(
                rec['chat'], self._md_text(text, need_md), **kwargs)
            self._store.scheduler.confirm_delivered(rec['id'], True)
            self._log_sent(rec['chat'], msg, text, 'schedule')
            return
        self._turn._harness_q.put((str(rec['chat']), {
            'text': text,
            'admin': True,
            'author_id': str(rec['chat']),   # ID — строки (2026-12-19)
            'message_id': None,
            'date': time.time()}))
        self._store.scheduler.confirm_delivered(rec['id'], True)
        self.log.info('планировщик: задание-задача %s → очередь харнеса '
                      'чат=%s', rec['id'], rec['chat'])

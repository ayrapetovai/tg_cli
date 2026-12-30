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
agentd_updates.py. Разгрузка файла (п152 батч 3 — 2026-12-27; ранее —
решение владельца 2026-12-22): константы и хелперы — agentd_util.py,
схемы тулз — agentd_tools.py, маршрутизация харнеса — agentd_harness.py
(HarnessMixin), ход харнеса — agentd_harness_turn.py (HarnessTurnMixin),
тул download — agentd_download.py (DownloadMixin, п168),
операции op_* — agentd_ops.py (OpsMixin), жизненный цикл и тики —
agentd_lifecycle.py (LifecycleMixin; тики слиты — вариант B п152),
взаимодействие — agentd_interaction.py (InteractionMixin); AgentDaemon
наследует миксины. Имена реэкспортированы: agentd.X работает как прежде.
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
                          ALLOWED_UPDATES, ANSWER_CHUNK_PAUSE,
                          ASK_TIMEOUT_DEFAULT,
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
                          _chat_not_found, _fmt_uptime,
                          _harness_offer_common, _msg_plural,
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
from .user_api import SAVED_MESSAGES_CHAT_ID, UserApi, UserApiError

# Миксины (разгрузка 2026-12-22; п152 батч 3 — 2026-12-27): методы
# AgentDaemon — в них; тики слиты в lifecycle (вариант B владельца
# 2026-12-27). STOP_COMMANDS/DAEMON_COMMANDS определены в
# agentd_interaction — реэкспорт сохранён (тесты читают/мутируют agentd.X).
from .agentd_download import DownloadMixin
from .agentd_harness import HarnessMixin
from .agentd_harness_turn import HarnessTurnMixin
from .agentd_interaction import (DAEMON_COMMANDS, STOP_COMMANDS,
                                 InteractionMixin)
from .agentd_lifecycle import LifecycleMixin
from .agentd_ops import OpsMixin
# Холдеры состояния демона (п154 R0902): _init_state создаёт 12
# холдеров; классы — для аннотаций полей демона (E1101); реэкспорт —
# agentd._init_state для стабов тестов.
from .agentd_state import (_Core, _Counters, _Guards, _Inbox, _Restart,
                            _Run, _Store, _Turn, _TurnCtx, _Ui, _User,
                            _UserEvents, _init_state)

# __all__ — список ре-экспорта (фасад): эти имена
# импортируются потребителями из данного модуля (тесты читают/мутируют agentd.X);
# внутри модуля не используются — unused-import закрыт
# списком (best practice ре-экспорта).
# Собственное API модуля в список не входит.
__all__ = [
     'AGENT_TYPING_CAP', 'AGENT_TYPING_REFRESH', 'ALLOWED_UPDATES', 'ANSWER_CHUNK_PAUSE',
     'ASK_TIMEOUT_DEFAULT', 'ASK_TIMEOUT_MAX',
     'BATCH_OPS', 'BIND_RETRY_SEC', 'BIND_RETRY_STEP', 'BOT_ADMIN_CHAT_COMMANDS', 'BOT_ADMIN_COMMANDS',
     'CHAT_HISTORY_MEDIA_TYPES', 'CONFIRM_CANCEL_DATA', 'CONFIRM_OK_DATA', 'CONFIRM_PREFIX',
     'CONFIRM_PREVIEW_CHARS', 'CONTACTS_CACHE_TTL', 'CONTACTS_LIMIT_CAP', 'DAEMON_COMMANDS',
     'FORWARD_MIRROR_SEARCH_LIMIT', 'FORWARD_MIRROR_WINDOW_SEC', 'HARNESS_ERROR_TEXT', 'HARNESS_MERGE_MAX',
     'HARNESS_SEND_RETRIES', 'HARNESS_SEND_RETRY_DELAY', 'HARNESS_TOOL_NAMES', 'HARNESS_TOOL_OP_ALIAS',
     'HARNESS_TOOL_SCHEMAS', 'HARNESS_TYPING_SAFETY_CAP', 'HARNESS_VISION_MAX_BYTES', 'Harness', 'LLMClient',
     'McpManager', 'RAW_RING', 'REPLY_TEXT_LIMIT', 'RESTART_CONT_ENV', 'RESTART_CONT_MARK',
     'RESTART_DRAIN_TIMEOUT', 'RESTART_HANDSHAKE_GRACE', 'RESTART_PORT_MARGIN', 'RESTART_PORT_WAIT',
     'RESTART_REPORT_ENV', 'RESTART_WAIT_ENV', 'SCHED_TASK_MARK', 'SCHED_TEXT_MARK', 'SENT_LOG_CAP',
     'SENT_ORIGINS', 'SENT_TEXT_CAP', 'STOP_COMMANDS', 'SessionNotRunning', 'SessionStore', 'TokenBudget',
     'UserApiError', 'WebSearchBudget', '_agent_image_info', '_agent_out', '_agent_voice_transcript',
     '_bot_cannot', '_chat_not_found', '_fmt_uptime', '_msg_plural', '_rank_contacts', '_reply_fragment',
     'chathistory', 'client_call', 'deque', 'file_snapshots', 'harness_config_error', 'queue',
     'scheduler_mod', 'server_socket', 'spawn_detached', 'sys', 'token_error', 'wait_port_free',
]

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


class StartOpts:
    """Опции старта демона (п155 R0917): offset — явный offset
    апдейтов (приоритетнее реестра runtime.db), restart_report_from —
    pid старого демона для отчёта о перезапуске (п104),
    restart_continue_chat — ключ сессии продолжения (п73.1/п104′).
    Группировка хвостовых аргументов AgentDaemon.__init__ (6→4)."""

    def __init__(self, offset=None, restart_report_from=None,
                 restart_continue_chat=None):
        self.offset = offset
        self.restart_report_from = restart_report_from
        self.restart_continue_chat = restart_continue_chat


# ---- демон --------------------------------------------------------------------

class AgentDaemon(LifecycleMixin, InteractionMixin, HarnessMixin, HarnessTurnMixin, OpsMixin, DownloadMixin):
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

    # Холдеры состояния демона (п154 R0902): создаются модульной
    # функцией _init_state (agentd_state) — присваивания вне тела
    # класса R0902 не считают; голые аннотации дают pylint тип поля
    # (E1101) и в бюджет атрибутов не входят (проверено эмпирически).
    _run: _Run
    _user: _User
    _user_events: _UserEvents
    _inbox: _Inbox
    _counters: _Counters
    _guards: _Guards
    _restart: _Restart
    _turn: _Turn
    _turn_ctx: _TurnCtx
    _core: _Core
    _store: _Store
    _ui: _Ui

    def __init__(self, ctx, filt_allow, mode, start=None):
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
        # Холдеры состояния демона (п154 R0902): создаются до первой
        # записи в поля холдеров (filt_allow/mode/owner_id ниже).
        _init_state(self)
        self._run.filt_allow = filt_allow
        self._run.mode = mode
        # ID владельца (строка или None; п107 — одно значение,
        # п109 — имя owner_id)
        self._run.owner_id = self.cfg.owner_id
        self.log = _get_log()
        # Опции старта (п155 R0917): offset/перезапуск — в StartOpts
        st = start or StartOpts()
        # Offset апдейтов из реестра (или явный аргумент): перенос
        # дословный в _init_offset
        self._init_offset(st.offset)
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
        self._init_restart(st.restart_report_from,
                           st.restart_continue_chat)
        # Состояние хода харнеса (steering, жёсткое прерывание):
        # перенос дословный в _init_steering
        self._init_steering()
        # Задача на подтверждение (п95): None | dict — текущая задача
        # ({'kind', 'chat', 'event', 'result'}); ставит воркер
        # (_confirm_request), резолвит поток опроса (_confirm_resolve),
        # снимает жёсткий /stop (_confirm_cancel)
        self._ui._confirm = None
        # Реестр опросных клавиатур (п119, решение владельца
        # 2026-12-25): (chat_id, message_id) сообщений с inline-
        # кнопками от send-тула модели; ответ на опрос (нажатие
        # кнопки или текст-ответ) гасит клавиатуру
        # (_drop_poll_kbd). В памяти (рестарт — клавиатура
        # останется, harmless); потолок — OpsMixin._POLL_KB_CAP
        self._ui._poll_kb = {}
        # Кэш человекочитаемых имён чатов для уведомлений (п95):
        # str(chat_id) → имя | None (отказ тоже кэшируется)
        self._ui._chat_labels = {}
        # п64: окно объединения сообщений (сек; 0 — выключено)
        self._ui._merge_window = float(self.cfg.harness_merge_window)
        # Счётчики и буферы в памяти: перенос дословный в _init_counters
        self._init_counters()
        # Рабочая директория харнеса (п56.2): живёт в LLM-сессии
        # (Session.workdir), меняется инструментом cd (только админ) —
        # сессии изолированы; см. _harness_cwd()/_harness_session().

        self._run.queue = []             # очередь отложенной отправки
        self._ui.tk = {'last_fire': 0.0, 'since': None}
        self._run.started = time.time()
        self._run._server = None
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
            rt.sync_hacks(self._guards.hacks, self._guards.banned)

    def _rt_save_strangers(self):
        """Синхронизировать незнакомцев/разрешения в реестр (нет
        реестра — no-op). Вызов — под self.lock."""
        rt = getattr(self, '_rt', None)
        if rt is not None:
            rt.sync_strangers(self._guards.strangers, self._guards.stranger_ok)

    def _rt_save_queue(self):
        """Синхронизировать очередь отложенной отправки в реестр
        (нет реестра — no-op). Вызов — под self.lock."""
        rt = getattr(self, '_rt', None)
        if rt is not None:
            rt.sync_queue(self._run.queue)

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
            self._guards.hacks.update(hacks)
            self._guards.banned.update(banned)
            self._guards.strangers.update(strangers)
            self._guards.stranger_ok.update(allowed)
            self._run.queue.extend(queued)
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
            # п185.2: хук кольца user-событий — поток REPL (оп
            # user_events, long-pull); ставим до connect (хендлеры
            # событий вешаются в connect)
            api.events_tap = self._user_event_tap
            authorized = api.connect()
        except Exception as e:
            if api is not None:
                try:
                    api.close()
                except Exception:
                    pass
            with self.lock:
                msg = f'{type(e).__name__}: {e}'
                if self._user._user_error != msg:
                    self.log.warning('демон: user-клиент — сбой подключения: '
                                     '%s', msg)
                self._user._user_state = 'error'
                self._user._user_error = msg
            return 'error'
        me = api.get_me_quiet() if authorized else None
        with self.lock:
            if authorized:
                self._user.user_api = api
                self._user._user_info = ({'id': me['id'],
                                    'first_name': me.get('first_name', ''),
                                    'username': me.get('username', '')}
                                   if me else None)
                self._user._user_state = 'connected'
                self._user._user_error = None
                self.log.info('демон: user-клиент подключён (id=%s) — '
                              'dual-режим',
                              (self._user._user_info or {}).get('id', '?'))
                return 'connected'
            # Сессия пуста/невалидна: закрываем клиент (освобождаем
            # session-файл — инвариант одного владельца, §9.1) и живём
            # bot-only с маркером в статусе
            try:
                api.close()
            except Exception:
                pass
            self._user._user_state = 'awaiting_login'
            self._user._user_info = None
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
            connected = self._user._user_state == 'connected'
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
                    uid = (getattr(self._user, '_user_info', None)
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
        with self.lock:
            uid = (getattr(self._user, '_user_info', None)
                   or {}).get('id')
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
            # п171: self-peer (id чата == id владельца) — «Избранное»
            # (Saved Messages): под синтетическим SAVED_MESSAGES_CHAT_ID,
            # чтобы зеркало не сливалось с личным чатом бота с
            # владельцем (тот же числовой id). До подстановки —
            # дедуп-проверка ниже должна видеть тот же ключ, что и
            # запись, поэтому замена до has().
            if (uid is not None
                    and str(d.get('chat_id')) == str(uid)):
                d['chat_id'] = str(SAVED_MESSAGES_CHAT_ID)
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

    def _drain_deletions(self, items, ch):
        """п174 (решение владельца 2026-12-30): события удаления из
        аккаунт-клиента (Telethon MessageDeleted → 'message_deleted'
        в очереди) → метка deleted_at в записях истории (mark_deleted
        — запись ФИЗИЧЕСКИ не удаляется). Источник — только аккаунт:
        Bot API событий об удалениях чужих сообщений не даёт
        (сверено с чейнджлогом). chat_id события — peer в контуре
        аккаунта; self-peer (id == id аккаунта) разворачивается в
        SAVED_MESSAGES_CHAT_ID ('0') — та же подстановка, что у
        зеркала (_drain_mirror_items, п171). Метка по
        (chat_id, message_id): в группах id общие для контуров —
        помечаются и зеркальные, и бот-записи; в личке с ботом
        только зеркальная (id-пространства различаются — бот-запись
        того же сообщения не сматчится, ограничение принято).
        Возврат: число помеченных записей."""
        with self.lock:
            uid = (getattr(self._user, '_user_info', None)
                   or {}).get('id')
        total = 0
        for u in items:
            if not isinstance(u, dict):
                continue
            ev = u.get('message_deleted')
            if not isinstance(ev, dict):
                continue
            cid = ev.get('chat_id')
            mids = ev.get('message_ids') or []
            if cid is None or not mids:
                continue
            cid = (str(SAVED_MESSAGES_CHAT_ID)
                   if uid is not None and str(cid) == str(uid)
                   else str(cid))
            n = sum(ch.mark_deleted(cid, mid) for mid in mids)
            if n:
                self.log.info('удаление: история — помечено записей: '
                              '%s (чат=%s)', n, cid)
            total += n
        return total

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
        api = self._user.user_api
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
        ch = getattr(self._store, '_chathistory', None)
        if ch is not None:
            # п174: события удаления → метка в истории
            # (_drain_deletions) — независимо от флага зеркала: в
            # группах id общие для контуров, метка ложится и на
            # бот-записи
            self._drain_deletions(items, ch)
            if getattr(self.cfg, 'harness_mirror_user_chats', True):
                # зеркало user-чатов в историю (_drain_mirror_items,
                # перенос дословный)
                self._drain_mirror_items(items, ch)
        with self.lock:
            self._user._user_drained += n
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
        self._counters.fails += 1
        self._counters.last_error = (f'{type(err).__name__}: {err}' if err
                                    else 'неизвестный сбой')
        self.log.error('демон: сбой #%s: %s', self._counters.fails, self._counters.last_error)
        delay = min(AGENT_BACKOFF_CAP,
                                AGENT_BACKOFF_BASE * 2 ** (self._counters.fails - 1))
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
        if not getattr(self._counters, 'offset', 0):
            return
        store = getattr(getattr(self, 'cfg', None), 'runtime', None)
        if store is None:
            return
        store.set_agentd_offset(self._counters.offset)
        # Наблюдаемость (владелец 2026-12-22): первая запись за жизнь
        # демона — info; дальше молчим (каждая пачка — спам). getattr:
        # голые демоны тестов (__new__) — флаг может отсутствовать
        if not getattr(self._counters, '_offset_logged', False):
            self._counters._offset_logged = True
            self.log.info('демон: offset сохранён: %d (реестр '
                          'runtime.db)', self._counters.offset)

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
        if aid_s is not None and aid_s in self._guards.banned:
            return True
        # Белый список: filt_allow — ТОЛЬКО АВТОРЫ (решение
        # владельца 2026-12-19: чат-записи двери не открывают,
        # каждый автор добавляется лично; раньше сверяли «чат ИЛИ
        # автор»). Админы и временно разрешённые незнакомцы
        # проходят всегда — поэтому админ не может попасть в
        # список незнакомцев (запись ниже до админов не доходит)
        if self._run.filt_allow is not None:
            if not ((aid_s is not None and aid_s in self._run.filt_allow)
                    or (aid_s is not None
                        and aid_s == self._run.owner_id)
                    or (aid_s is not None
                        and aid_s in self._guards.stranger_ok)):
                # Незнакомец: сообщение не записывается; автор один
                # раз запоминается (id + имя) — без счётчика и фрагментов
                if aid_s is not None:
                    with self.lock:
                        if aid_s not in self._guards.strangers:
                            self._guards.strangers[aid_s] = {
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
        if aid_s is not None and aid_s != self._run.owner_id:
            if not self._spam_ok(aid_s):
                with self.lock:
                    n = self._guards.spam_drops.get(aid_s, 0) + 1
                    self._guards.spam_drops[aid_s] = n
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
                if len(self._counters.media_index) >= MEDIA_INDEX_CAP:
                    self._counters.media_index.pop(next(iter(self._counters.media_index)))
                self._counters.media_index[
                    f'{cid_s}:{d["message_id"]}'] = d['file_id']

    def _consume_commands(self, cid_s, d):
        """Стоп-слово/подтверждение (п95) + собственные команды
        демона (п128). Перенос дословный из _process_updates.
        Возврат: (consumed, stop_hit) — consumed: команда п95/п128
        поглощена; stop_hit: стоп-слово сообщения (п157 — сообщение
        со стоп-словом НЕ заводит ход харнеса; None — заводит как
        обычно)."""
        # Стоп-слово (решение владельца, 2026-12-17): текст сообщения
        # админа начинается со стоп-слова → флаг прерывания + жёсткое
        # прерывание сессии OpenCode (в фоне). Само сообщение
        # записывается в inbox как обычно — флаг доедет квитанцией
        # следующего poll/wait
        consumed = False          # п95: /ok /cancel / кнопка задачи
        stop_hit = None           # п157: стоп-слово — ход не заводится
        if d['admin']:
            stop_hit = self._check_interrupt(d)
            consumed = self._confirm_resolve(d)
        elif d.get('chat_type') == 'private':
            # /stop пользователя (решение владельца 2026-12-22):
            # в личном чате стоп-слово работает у любого — только
            # жёсткое прерывание, chat-scoped (рвёт ход СВОЕГО
            # чата); soft-флаг (квитанция poll/wait) — только
            # админ. В группах — только админ (как раньше)
            stop_hit = self._check_interrupt(d, soft=False)
        if not consumed:
            # п128: собственные команды демона (реестр
            # DAEMON_COMMANDS) — квитанции без LLM: потребляются
            # ДО inbox/харнеса, работают при ЛЮБОМ состоянии
            # харнеса (аудит — chat_history пишется ниже)
            consumed = self._daemon_native_command(cid_s, d)
        return consumed, stop_hit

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
                    self._inbox.dropped += 1
                else:
                    self._inbox.inbox.append(d)
                    self._inbox.inbox_bytes += line_b
                    self._inbox.received += 1
                    self.cond.notify_all()
        else:
            with self.lock:
                self._inbox.dropped += 1

    def _harness_offer(self, cid_s, d):
        """Харнес получает сообщение независимо от ёмкости inbox:
        inbox — аудит, харнес — ответ. Выключен — harness None,
        поведение демона как раньше. Перенос дословный из
        _process_updates."""
        # п152 (батч 3, дедуп R0801 — решение владельца 2026-12-27,
        # прецедент батча 2): общий guard — agentd_util
        _harness_offer_common(self, cid_s, d, '')

    def _process_updates(self, ups):
        """Апдейты → inbox (белый список, баны, незнакомцы, маркер admin).

        Возвращает число обработанных апдейтов.
        """
        new = 0
        chats_sync = []   # п184: (chat_id, title) — батч в реестр
        for u in ups:
            self._counters.offset = u.get('update_id', self._counters.offset or 0) + 1
            new += 1
            with self.lock:
                self._counters.raw_ring.append(u)   # сырой апдейт — в кольцо (tail)
                # п185.5: long-pull op bot_events — разбудить ждущих
                # REPL (общий буфер self.cond = Condition(self.lock):
                # notify под тем же RLock — append сериализован с
                # чтением ожиданием; латентность миллисекунды)
                self.cond.notify_all()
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
            # п184: демон-писатель реестра чатов — собираем чат
            # апдейта (зеркало REPL _remember_chats: до фильтров —
            # все чаты апдейтов); запись батчем ПОСЛЕ цикла (SQLite
            # не замедляет окно кольцо→inbox); chat_id None —
            # пропускает хелпер
            chats_sync.append((d.get('chat_id'), d.get('chat')))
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
            if not room and self._store._chathistory is None:
                with self.lock:
                    self._inbox.dropped += 1
                continue
            # Администраторы: машинно-проверяемый маркер автора —
            # author_id приходит из Telegram (в тексте подделать нельзя);
            # LLM исполняет команды только по admin:true
            d['admin'] = aid_s is not None and aid_s == self._run.owner_id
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
            consumed, stop_hit = self._consume_commands(cid_s, d)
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
                self._core._voice_q.put((cid_s, d, line_b, room))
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
            if self._store._chathistory is not None and not d.get('ttl'):
                self._store._chathistory.record(d)
            if consumed:
                # п95: команда поглощена механизмом подтверждения —
                # в inbox не кладём и ход не запускаем (в истории
                # чата запись осталась — аудит)
                continue
            # Запись в inbox под жёстким потолком — _record_inbox
            # (перенос дословный)
            self._record_inbox(d, line_b, room)
            # Харнес получает сообщение независимо от ёмкости inbox —
            # _harness_offer (перенос дословный). Исключение п157
            # (решение владельца 2026-12-27): сообщение со стоп-
            # словом хода НЕ заводит — запись inbox остаётся
            # (аудит), модель не вызывается: /stop = тишина +
            # квитанция «⏹ Ход прерван…» прерванного хода
            if stop_hit is None:
                self._harness_offer(cid_s, d)
        if new > 0:
            # п53 ч.2: граница батча — offset консистентен (весь батч
            # обработан), сохраняем: крэш между батчами не оставит
            # обработанные апдейты неподтверждёнными (повторная
            # доставка на старте закрыта)
            self._persist_offset()
        # п184: чаты батча — в реестр (общая с REPL таблица:
        # chats/Tab/резолв); после записей inbox — окно гонки цикла
        # не расширяем; best effort внутри хелпера
        for _cid, _title in chats_sync:
            self._chats_registry_remember(_cid, _title)
        return new

    def _user_identity(self):
        """Id + отображаемое имя владельца аккаунта (автор исходящих
        ОТ АККАУНТА в истории чата, §5.2 rev): get_me при первом
        вызове, результат кешируется (self._user._user_me). None при
        недоступном клиенте или сбое — запись истории без автора
        аккаунта (конвейер жив), повторная попытка на следующем
        вызове (как у _bot_identity)."""
        me = getattr(self._user, '_user_me', None)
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
            self._user._user_me = me
        name = (str(me.get('first_name') or '').strip()
                or str(me.get('username') or '').strip())
        return me.get('id'), (name or None)

    # ---- сокет: accept и обработчик соединения ---------------------------------

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                conn, _addr = self._run._server.accept()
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
        """op_stop: остановка демона по команде (stop_reason + graceful)."""
        self._restart._stop_reason = 'команда stop'
        self.stop_event.set()
        return {'stopping': True, 'pid': os.getpid()}

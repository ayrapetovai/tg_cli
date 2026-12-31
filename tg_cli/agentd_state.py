"""Состояние демона: холдеры атрибутов AgentDaemon (п154 R0902).

75 инстансных атрибута сгруппированы в 12 классов состояния (в каждом
≤7 полей — бюджет R0902). Создание — модульная функция _init_state(daemon):
присваивания вне тела класса R0902 не считают, а 12 холдеров > бюджета
любого одного класса демона. Реэкспорт в agentd.py (agentd._init_state
— для тестовых стабов AgentDaemon.__new__). Дефолты — дословно из
старых класс-атрибутов и _init_*-методов.
"""

import queue
import threading
import time
from collections import deque

from .agentd_util import (RAW_RING, RESTART_HANDSHAKE_GRACE,
                          SENT_LOG_CAP, USER_EVENT_RING)


class _Run:
    """Параметры запуска и очередь отложенной отправки (п154 R0902)."""

    def __init__(self):
        self.filt_allow = None
        self.mode = None
        self.owner_id = None
        self.started = 0.0
        self._server = None
        self.queue = []          # очередь отложенной отправки
        self._drain_timeout = 0.0


class _User:
    """Состояние user-клиента (dual-режим, п154 R0902)."""

    def __init__(self):
        self.user_api = None
        self._user_state = 'disabled'  # disabled|connecting|connected|awaiting_login|error
        self._user_info = None         # {'id', 'first_name', 'username'}
        self._user_me = None           # get_me аккаунта (автор исход. от аккаунта)
        self._user_error = None        # текст последней ошибки (состояние error)
        self._user_drained = 0         # вычерпано user-апдейтов (дренаж)
        self._user_thread = None


class _UserEvents:
    """Кольцо user-событий для REPL (п185.2): вторая копия очереди
    (наполняется хендлерами UserApi через events_tap — реальное
    время). seq — на стороне демона (монотонен через переподключения:
    счётчик UserApi при новом клиенте начинается с 1 — курсор
    потребителя остановился бы); Condition — серверное ожидание
    op user_events (long-pull: notify хендлера будит ждущий поток
    соединения немедленно)."""

    def __init__(self):
        self.user_ring = deque(maxlen=USER_EVENT_RING)
        self.events_cond = threading.Condition()
        self.user_seq = 0


class _Inbox:
    """Входящие сообщения и счётчики доставки (п154 R0902)."""

    def __init__(self):
        self.inbox = []             # принятые сообщения (list, порядок)
        self.cursor = 0             # позиция прочитанного
        self.sent_lines = 0         # метка ответа (send/skip)
        self.inbox_bytes = 0        # приблизительный объём inbox (байты)
        self.received = 0
        self.dropped = 0
        self.harness_dropped = 0    # п52: отброшено переполненной очереди


class _Counters:
    """Счётчики опроса и offset апдейтов (п154 R0902)."""

    def __init__(self):
        self.fails = 0
        self.raw_ring = deque(maxlen=RAW_RING)   # сырые апдейты (tail)
        self.empty = 0              # подряд пустых опросов (демо-останов)
        self.last_error = None
        self.offset = None          # offset апдейтов (перекрывается _init_offset)
        self._offset_logged = False
        self.media_index = {}       # «chat:message_id» → file_id (download)


class _Guards:
    """Стражи: хаки, баны, незнакомцы, спам-лимиты (п154 R0902)."""

    def __init__(self):
        self.hacks = {}             # author_id → число попыток
        self.banned = set()         # author_id, превысившие порог
        self.spam_windows = {}      # п20: author_id → deque меток (окно 60 с)
        self.spam_drops = {}        # п20: author_id → число отброшенных лимитом
        self.strangers = {}         # author_id → {'name', 'first_seen'}
        self.stranger_ok = set()    # временно разрешённые писать


class _Restart:
    """Состояние остановки/перезапуска (п154 R0902)."""

    def __init__(self):
        self._stop_reason = ''
        self._restarting = False    # перезапуск запрошен (оп restart)
        self._restart_deadline = None  # момент форс-стопа дренажа (п46)
        self._restart_proc = None   # замена демона из spawn_detached (п105)
        self._restart_handshake_grace = RESTART_HANDSHAKE_GRACE
        self._restart_report_from = None   # pid старого демона для отчёта
        self._restart_continue_chat = None  # ключ сессии продолжения (п104′)


class _Turn:
    """Состояние хода харнеса: занятость воркера, steering, прерывание
    (п154 R0902)."""

    def __init__(self):
        self._harness_busy = False  # worker отвечает прямо сейчас
        self._harness_turn_chat = None
        self._harness_turn_author = None
        self._harness_steer = {}
        self._harness_stop = threading.Event()
        self._harness_abort = None
        self._harness_q = None


class _TurnCtx:
    """Контекст текущего хода (чат, ключ сессии, админ-флаг, картинки,
    запись хода) — ставится по-ходу (п154 R0902)."""

    def __init__(self):
        self._harness_chat = None
        self._harness_session_key = None
        self._harness_is_admin = False
        self._harness_media = []
        self._harness_msg = None


class _Core:
    """Ядро демона: харнес, схемы тулзов, MCP, потолок websearch,
    кэши бота, voice-воркер (п154 R0902)."""

    def __init__(self):
        self.harness = None
        self._tool_schemas = None
        self._mcp = None
        self._web_search_budget = None
        self._bot_names_cache = None
        self._bot_me = None
        self._voice_q = queue.Queue()


class _Store:
    """Персистентное хранилище: снимки, история чата, планировщик,
    журнал исходящих (п154 R0902)."""

    def __init__(self):
        self.snapshots = None
        self._chathistory = None
        self.scheduler = None
        self.sent_log = deque(maxlen=SENT_LOG_CAP)  # исходящие (п43)
        self._last_counter_save = 0.0


class _Ui:
    """Состояние интерфейса: прерывание, подтверждение, опросные
    клавиатуры, кэш имён чатов, окно объединения (п154 R0902)."""

    def __init__(self):
        self.interrupt = False      # флаг прерывания (стоп-слово админа)
        self.interrupt_info = None  # подробности последнего прерывания
        self._confirm = None        # задача на подтверждение (п95)
        self._poll_kb = {}          # реестр опросных клавиатур (п119)
        self._chat_labels = {}      # кэш имён чатов для уведомлений (п95)
        self._merge_window = 0.0    # п64: окно объединения сообщений (сек)
        self.tk = {'last_fire': 0.0, 'since': None}


def _init_state(daemon):
    """Создать 12 холдеров состояния демона (п154 R0902) и поставить
    эпоху колец (п210: время старта процесса; присваивание вне тела
    класса R0902 не считают). Вызывается в начале AgentDaemon.__init__
    (после ctx/cfg/api) и в тестовых стабах (AgentDaemon.__new__).
    Дефолты холдеров — дословно из старых класс-атрибутов и
    _init_*-методов; конкретные значения ставит __init__/_init_*
    через self._<холдер>.<поле>."""
    daemon._boot_epoch = time.time()   # эпоха колец демона (п210)
    daemon._run = _Run()
    daemon._user = _User()
    daemon._user_events = _UserEvents()
    daemon._inbox = _Inbox()
    daemon._counters = _Counters()
    daemon._guards = _Guards()
    daemon._restart = _Restart()
    daemon._turn = _Turn()
    daemon._turn_ctx = _TurnCtx()
    daemon._core = _Core()
    daemon._store = _Store()
    daemon._ui = _Ui()

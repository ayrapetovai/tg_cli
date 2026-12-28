"""Холдеры харнеса: состояние (п154 R0902) и параметры (п155 R0917).

Состояние: 22 из 23 инстансных атрибутов Harness сгруппированы в 5
классов состояния (в каждом ≤7 полей — бюджет R0902); сессии
(sessions) — самый часто адресуемый атрибут (история тестов) —
остаётся прямым. Итого прямых атрибутов Harness — 6 (5 холдеров +
sessions), в бюджете. Конверсии типов (bool/int/list, дефолты _) —
дословно из старого Harness.__init__. Холдеры создаются в
Harness.__init__.

Параметры (п155 R0917): хвосты сигнатур Harness сгруппированы в
объекты — конструктор: RunOpts (генерация + тулзы), CtxOpts (бюджет
+ компактификация), InstrOpts (инструкции); client/sessions —
прямые параметры __init__ (самые частые). Методы: handle —
HandleOpts/HandleHooks, _loop — LoopOpts, maybe_compact —
CompactOpts. Холдеры >5 полей — dataclass (генерируемый __init__
не считается R0913/R0917 — прецедент PollConfig/PollExtra, батч 3).
"""

import threading
from dataclasses import dataclass

from .harness_logic import SpeedStats


class _HarnessLLM:
    """LLM-клиенты и параметры генерации (п154 R0902)."""

    def __init__(self, client, summary_client, reasoning_effort,
                 max_iters, prompts):
        self.client = client                # LLMClient или FakeLLM (тесты)
        self.summary_client = summary_client  # клиент суммаризации (фаза 5)
        self.reasoning_effort = reasoning_effort  # п111/п112: усилие
        self.max_iters = max_iters          # максимум раундов тулзов
        self.prompts = prompts              # override системных промптов


class _HarnessTools:
    """Исполнитель тулзов, схемы и чекпоинт прерывания (п154 R0902)."""

    def __init__(self, executor, tool_schemas, interrupt_check):
        self.executor = executor            # fn(name, arguments) -> результат
        self.tool_schemas = tool_schemas or []   # схемы инструментов (фаза 8)
        self.interrupt_check = interrupt_check   # жёсткое прерывание (п50)


class _HarnessCompaction:
    """Окна контекста и компактификация (п154 R0902). _bg — held-
    саммари (ОЗУ; рестарт — теряется, фаза 4)."""

    def __init__(self, context_tokens_user, context_tokens_admin,
                 compact_keep, compact_buffer, background):
        self.context_tokens_user = int(context_tokens_user)
        self.context_tokens_admin = int(context_tokens_admin)
        self.compact_keep = compact_keep       # хвост после компактификации
        self.compact_buffer = compact_buffer   # буфер: «20%» или токены
        self.background = bool(background)     # фоновая компактификация
        self._bg = {}                          # held-саммари по chat_key


class _HarnessUsage:
    """Учёт токенов: дневной потолок, служебный расход, реестр,
    окно скоростей вызовов (п161) (п154 R0902)."""

    def __init__(self, budget, usage_store):
        self.budget = budget              # TokenBudget или None (без потолка)
        self.usage_store = usage_store    # реестр счётчиков (п92) или None
        self.service_usage = {'prompt_tokens': 0, 'completion_tokens': 0,
                              'total_tokens': 0, 'cached_tokens': 0}
        self._usage_lock = threading.Lock()   # лок служебного учёта
        self.speed = SpeedStats()         # окно скоростей (п161)


class _HarnessInstructions:
    """Инструкции AGENTS.md и рабочая директория (п154 R0902)."""

    def __init__(self, agents_md, agents_md_global, agents_md_extra,
                 workdir):
        self.agents_md = bool(agents_md)
        self.agents_md_global = agents_md_global
        self.agents_md_extra = list(agents_md_extra or [])
        self.workdir = workdir


# ---- холдеры параметров Harness (п155 R0917) --------------------------------


@dataclass
class RunOpts:
    """Параметры хода харнеса: LLM-генерация + исполнение тулзов
    (п155 R0917): summary_client — клиент суммаризации (фаза 5;
    None — клиент сессии), reasoning_effort — усилие размышлений
    (п111/п112; шлётся только ходами админа), max_iters — максимум
    раундов тулзов, prompts — override системных промптов,
    executor — исполнитель тулзов fn(name, arguments), tool_schemas
    — схемы инструментов (фаза 8), interrupt_check — чекпоинт
    жёсткого прерывания (п50; None — выключено). Зеркало состояний
    _HarnessLLM (минус client — прямой параметр) + _HarnessTools."""

    summary_client: object = None
    reasoning_effort: object = None
    max_iters: int = 25
    prompts: object = None
    executor: object = None
    tool_schemas: object = None
    interrupt_check: object = None


@dataclass
class CtxOpts:
    """Бюджет токенов и компактификация контекста (п155 R0917):
    budget — дневной потолок (TokenBudget или None), usage_store —
    реестр счётчиков (п92; None — чистая память), context_tokens_
    user/admin — окна контекста по ролям хода (п98), compact_keep —
    хвост после компактификации, compact_buffer — буфер («20%» или
    токены), background — фоновая компактификация (фаза 4;
    held-саммари по chat_key, ОЗУ). Зеркало состояний
    _HarnessCompaction + _HarnessUsage."""

    budget: object = None
    usage_store: object = None
    context_tokens_user: int = 16000
    context_tokens_admin: int = 32000
    compact_keep: int = 8000
    compact_buffer: object = None
    background: bool = True


class InstrOpts:
    """Инструкции AGENTS.md и рабочая директория (п155 R0917):
    agents_md — включена инъекция (2026-12-21, вариант А по образцу
    opencode), agents_md_global — путь глобального файла (по
    умолчанию — AGENTS.md рядом с конфигом), agents_md_extra —
    дополнительные пути, workdir — рабочая директория (приоритет —
    Session.workdir, инструмент cd). Зеркало состояния
    _HarnessInstructions."""

    def __init__(self, agents_md=True, agents_md_global=None,
                 agents_md_extra=None, workdir=None):
        self.agents_md = agents_md
        self.agents_md_global = agents_md_global
        self.agents_md_extra = agents_md_extra
        self.workdir = workdir


class HandleOpts:
    """Контекст сообщения и сессии для handle (п155 R0917):
    is_admin — ход админа (тулзы, AGENTS.md, контекст чата,
    усилие размышлений), author_id — ключ дневного счётчика
    токенов (None — chat_id), images — картинки сообщения (п58;
    список {'name', 'mime', 'url'}), chat_title — заголовок чата
    хода (п68), session_key — ключ сессии для групп (п101;
    None — ключ chat_id)."""

    def __init__(self, is_admin=False, author_id=None, images=None,
                 chat_title=None, session_key=None):
        self.is_admin = is_admin
        self.author_id = author_id
        self.images = images
        self.chat_title = chat_title
        self.session_key = session_key


class HandleHooks:
    """Колбэки демона для handle (п155 R0917): steer_drain/
    steer_restore — steering (сообщения во время хода — в LLM;
    при откате — возврат в inbox демона), on_activity — callback
    живой сводки хода (п118.1, verbose)."""

    def __init__(self, steer_drain=None, steer_restore=None,
                 on_activity=None):
        self.steer_drain = steer_drain
        self.steer_restore = steer_restore
        self.on_activity = on_activity


@dataclass
class LoopOpts:
    """Хвост _loop (п155 R0917): img_msg — пользовательское
    сообщение с картинками (None — без картинок), images —
    картинки хода (п58/п62), chat_key — ключ сессии для
    held-саммари (фаза 4), steer_drain — дренаж steering,
    effort — усилие размышлений (п111), on_activity — живая
    сводка (п118.1). п156 R0914: tools — схемы тулзов
    (параметр итераций; вынесен из сигнатуры _loop; sys_text
    остался аргументом — R0902: полей ≤7)."""

    img_msg: object = None
    images: object = None
    chat_key: object = None
    steer_drain: object = None
    effort: object = None
    on_activity: object = None
    tools: object = None


class CompactOpts:
    """Хвост maybe_compact (п155 R0917): tools — схемы
    инструментов (входят в оценку запроса), force — обязательная
    обработка (восстановление после переполнения), chat_key —
    ключ сессии для held-саммари (фаза 4), images/tool_imgs —
    картинки хода (п58/п62; оценка запроса ЦЕЛИКОМ их учитывает)."""

    def __init__(self, tools=None, force=False, chat_key=None,
                 images=None, tool_imgs=None):
        self.tools = tools
        self.force = force
        self.chat_key = chat_key
        self.images = images
        self.tool_imgs = tool_imgs

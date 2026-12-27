"""Состояние харнеса: холдеры атрибутов Harness (п154 R0902).

22 из 23 инстансных атрибутов Harness сгруппированы в 5 классов
состояния (в каждом ≤7 полей — бюджет R0902); сессии (sessions) —
самый часто адресуемый атрибут (история тестов) — остаётся прямым.
Итого прямых атрибутов Harness — 6 (5 холдеров + sessions), в бюджете.
Конверсии типов (bool/int/list, дефолты _) — дословно из старого
Harness.__init__. Холдеры создаются в Harness.__init__ (сигнатура
конструктора не меняется — вызовы Harness(...) снаружи не затронуты).
"""

import threading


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
    """Учёт токенов: дневной потолок, служебный расход, реестр
    (п154 R0902)."""

    def __init__(self, budget, usage_store):
        self.budget = budget              # TokenBudget или None (без потолка)
        self.usage_store = usage_store    # реестр счётчиков (п92) или None
        self.service_usage = {'prompt_tokens': 0, 'completion_tokens': 0,
                              'total_tokens': 0, 'cached_tokens': 0}
        self._usage_lock = threading.Lock()   # лок служебного учёта


class _HarnessInstructions:
    """Инструкции AGENTS.md и рабочая директория (п154 R0902)."""

    def __init__(self, agents_md, agents_md_global, agents_md_extra,
                 workdir):
        self.agents_md = bool(agents_md)
        self.agents_md_global = agents_md_global
        self.agents_md_extra = list(agents_md_extra or [])
        self.workdir = workdir

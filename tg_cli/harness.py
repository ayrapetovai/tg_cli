# -*- coding: utf-8 -*-
"""Харнес: LLM-ассистент внутри демона (HARNESS.md).

Фаза 2 — клиент OpenAI-совместимого API (chat.completions). Чистая
стандартная библиотека (http.client + json — зависимостей нет;
с 2026-12-21, п50 — http.client вместо urllib: соединение держится
до блокирующего чтения, жёсткое прерывание рвёт сокет). Клиент за
интерфейсом: один метод complete(messages, tools) и нормализованный
ответ; в тестах транспорт подменяется сценарным, клиент — FakeLLM.
Ошибки и таймауты — LLMError: цикл честно передаёт их в чат, демон
не падает; п53 ч.1 — транзиентный сбой (429/5xx/сеть/таймаут)
повторяется с backoff до трёх попыток.

С 2026-12-25 (п82.2) клиент с транспортом — в модуле harness_llm.py
(дословный перенос; имена реэкспортированы из harness).

Фаза 3 — системные промпты (дефолты в коде: админ и пользователь)
и сборка контекста (системный промпт + история сессии).

Фазы 4–7 — сессии и ядро цикла, дневной токен-потолок,
компактификация контекста (чекпоинт по образцу opencode).

Фаза 14 — персистентность сессий (дополнение 4 HARNESS.md):
история хранится в SQLite (~/.tg_cli/harness.session) и переживает
рестарт демона; TTL по давности и потолок размера файла с чисткой
старых сессий + VACUUM; ошибки персистентности — warning в журнал,
сессия живёт в ОЗУ.

С 2026-12-25 (п82.2) Session/SessionStore — в модуле harness_session.py
(дословный перенос; имена реэкспортированы из harness).

п50 — жёсткое прерывание хода (стоп-слово владельца /stop): чекпоинты
цикла (граница итерации, перед каждым тулом), LLMAbort — жёсткий
разрыв блокирующего вызова модели (shutdown сокета), честная квитанция
с откатом истории хода.
"""

# Реэкспорт перенесённых модулей (п82.2, 2026-12-25): клиент LLM —
# harness_llm.py, сессии — harness_session.py (дословный перенос).
# Имена остаются импортируемыми из harness как прежде; мишени патчей
# констант ретраев и _retry_after_seconds — в harness_llm (код читает
# свои глобалы; прецедент п82.1/82.5).
from .harness_llm import (ClientOpts, DEFAULT_TIMEOUT, INTERRUPT_TEXT,
                          LLMAbort, LLMClient, LLMError, RETRY_AFTER_MAX,
                          RETRY_ATTEMPTS, RETRY_DELAYS, TurnInterrupted,
                          _cached_tokens, _http_error_text, _http_transport,
                          _interrupt_where, _retry_after_seconds, _usage_int,
                          interrupt_text)
from .harness_session import (_CLEANUP_INTERVAL, _CLEANUP_OVERHEAD,
                              _CLEANUP_ROW_OVERHEAD, _HISTORY_ROLES, Session,
                              SessionStore)
from .logging_setup import get_logger

# Промпты, логика цикла и ядро (Harness) разделены на подмодули
# (п152, C0302 — размер модуля): harness_prompts.py (константы
# промптов), harness_logic.py (сборка запроса, AGENTS.md, потолки,
# компактификация), harness_core.py (класс Harness). Здесь —
# ре-экспорт: пути импорта потребителей (agentd.py,
# agentd_harness.py, тесты) не меняются.
from .harness_core import Harness
from .harness_state import (CompactOpts, CtxOpts, HandleHooks, HandleOpts,
                            InstrOpts, LoopOpts, RunOpts)
from .harness_logic import (AGENTS_MD_MAX_BYTES, AGENTS_MD_NAME,
                            BG_JOIN_TIMEOUT, BUDGET_TEXT, CHECKPOINT_FORMAT,
                            CHECKPOINT_MARK, NUDGE, PRECOMPUTED_TAIL_SHARE,
                            PRECOMPUTE_LEAD, PRECOMPUTE_MAX_FAILURES,
                            RENDER_TOOL_CAP, START_COMMANDS, START_PROMPT,
                            SUMMARY_END, SUMMARY_FRAME_PRIMARY,
                            SUMMARY_FRAME_UPDATE, SUMMARY_RULES,
                            SUMMARY_TEMPLATE, SUMMARY_VOLUME, SpeedStats,
                            TOKEN_CHAR_RATIO, TokenBudget, WIPE_COMMANDS,
                            WIPE_TEXT_DONE, WIPE_TEXT_EMPTY, WRAP_UP_NOTE,
                            WebSearchBudget, _AGENTS_CACHE, _AGENTS_CACHE_LOCK,
                            _DELIVERY_TOOLS, _OVERFLOW_MARKERS,
                            _SUMMARY_HEADINGS, _TOOL_CANCELLED_PREFIX,
                            _TOOL_ERROR_PREFIX, _TOOL_NO_EXECUTOR,
                            _TRANSCRIPT_CLIP, _TRANSCRIPT_LEVELS,
                            _agents_md_key, _agents_md_read,
                            _agents_md_sources, _agents_md_workdir,
                            _chat_context, _clip, _est_image_tokens,
                            _est_msg_tokens, _est_msgs, _est_tokens,
                            _has_heading, _is_context_overflow,
                            _render_history, _render_level,
                            _shrink_transcript, _sum_usage, _summary_prompt,
                            _today, _tool_cancelled, _tool_content,
                            _tool_failed, _turn_msgs, _with_images,
                            _with_tool_images, build_messages,
                            collect_instructions, system_prompt)
from .harness_prompts import (SYSTEM_PROMPT_ADMIN, SYSTEM_PROMPT_USER,
                              _ADMIN_CHAT_HEAD, _ADMIN_DELIVERY_REPORT,
                              _ADMIN_TOOLS_TAIL)

# __all__ — список ре-экспорта (фасад): эти имена
# импортируются потребителями из данного модуля (агент-демон и тесты);
# внутри модуля не используются — unused-import закрыт
# списком (best practice ре-экспорта).
__all__ = [
     'AGENTS_MD_MAX_BYTES', 'AGENTS_MD_NAME', 'BG_JOIN_TIMEOUT', 'BUDGET_TEXT', 'CHECKPOINT_FORMAT',
     'CHECKPOINT_MARK', 'ClientOpts', 'CompactOpts', 'CtxOpts', 'DEFAULT_TIMEOUT', 'HandleHooks',
     'HandleOpts', 'Harness', 'INTERRUPT_TEXT', 'InstrOpts', 'LLMAbort', 'LLMClient', 'LLMError', 'LoopOpts',
     'NUDGE', 'PRECOMPUTED_TAIL_SHARE', 'PRECOMPUTE_LEAD', 'PRECOMPUTE_MAX_FAILURES', 'RENDER_TOOL_CAP',
     'RETRY_AFTER_MAX', 'RETRY_ATTEMPTS', 'RETRY_DELAYS', 'RunOpts', 'START_COMMANDS', 'START_PROMPT',
     'SUMMARY_END', 'SUMMARY_FRAME_PRIMARY', 'SUMMARY_FRAME_UPDATE', 'SUMMARY_RULES', 'SUMMARY_TEMPLATE',
     'SUMMARY_VOLUME', 'SYSTEM_PROMPT_ADMIN', 'SYSTEM_PROMPT_USER', 'Session', 'SessionStore',
     'SpeedStats', 'TOKEN_CHAR_RATIO', 'TokenBudget', 'TurnInterrupted', 'WIPE_COMMANDS', 'WIPE_TEXT_DONE',
     'WIPE_TEXT_EMPTY', 'WRAP_UP_NOTE', 'WebSearchBudget', '_ADMIN_CHAT_HEAD', '_ADMIN_DELIVERY_REPORT',
     '_ADMIN_TOOLS_TAIL', '_AGENTS_CACHE', '_AGENTS_CACHE_LOCK', '_CLEANUP_INTERVAL', '_CLEANUP_OVERHEAD',
     '_CLEANUP_ROW_OVERHEAD', '_DELIVERY_TOOLS', '_HISTORY_ROLES', '_OVERFLOW_MARKERS', '_SUMMARY_HEADINGS',
     '_TOOL_CANCELLED_PREFIX', '_TOOL_ERROR_PREFIX', '_TOOL_NO_EXECUTOR', '_TRANSCRIPT_CLIP',
     '_TRANSCRIPT_LEVELS', '_agents_md_key', '_agents_md_read', '_agents_md_sources', '_agents_md_workdir',
     '_cached_tokens', '_chat_context', '_clip', '_est_image_tokens', '_est_msg_tokens', '_est_msgs',
     '_est_tokens', '_has_heading', '_http_error_text', '_http_transport', '_interrupt_where',
     '_is_context_overflow', '_render_history', '_render_level', '_retry_after_seconds', '_shrink_transcript',
     '_sum_usage', '_summary_prompt', '_today', '_tool_cancelled', '_tool_content', '_tool_failed',
     '_turn_msgs', '_usage_int', '_with_images', '_with_tool_images', 'build_messages',
     'collect_instructions', 'interrupt_text', 'system_prompt',
]

_log = get_logger()

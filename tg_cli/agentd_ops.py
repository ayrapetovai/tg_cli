"""Операции сокет-протокола демона (op_*) и формат выдачи
(вынесено из agentd.py 2026-12-22 — миксин AgentDaemon).

Диспетчер (_handle_conn) остаётся в agentd.py: op-имена
резолвятся getattr(self, 'op_'+op) — переезд методов не виден
протоколу. Миксин: состояние демона — через self (lock, inbox,
счётчики).

Три мантии разделены на подмодули (п152, C0302 — размер
модуля): agentd_ops_agent.py (OpsAgentMixin),
agentd_ops_data.py (OpsDataMixin), agentd_ops_main.py (OpsMixin
+ базы); п167 (R0904): agentd_ops_send.py (SendOpsMixin —
send-операции). Здесь — ре-экспорт: пути импорта потребителей
(agentd.py, тесты) не меняются."""
from .agentd_ops_agent import OpsAgentMixin  # noqa: F401
from .agentd_ops_data import OpsDataMixin  # noqa: F401
from .agentd_ops_main import OpsMixin  # noqa: F401
from .agentd_ops_send import SendOpsMixin  # noqa: F401

# __all__ — список ре-экспорта (фасад): эти имена
# импортируются потребителями из данного модуля (agentd.py, тесты);
# внутри модуля не используются — unused-import закрыт
# списком (best practice ре-экспорта).
__all__ = [
     'OpsAgentMixin', 'OpsDataMixin', 'OpsMixin', 'SendOpsMixin',
]

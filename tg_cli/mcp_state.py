# -*- coding: utf-8 -*-
"""Холдеры параметров MCP (п155 R0917): хвосты сигнатур McpClient и
McpManager сгруппированы в объекты — McpClientOpts (соединение) и
McpManagerOpts (менеджер). Отдельный модуль — в mcp.py нет бюджета
на холдеры (C0302: 993/1000 строк); прецедент — harness_state.py
(батч 5). Имена реэкспортируются из mcp.py: потребители импортируют
их от mcp, как прежде."""


class McpClientOpts:
    """Опции соединения McpClient (п155 R0917): env/cwd — окружение
    и рабочая директория процесса сервера, call_timeout — таймаут
    вызова (сек), on_tools_changed — callback обновления списка
    тулзов (tools/list_changed)."""

    def __init__(self, env=None, cwd=None, call_timeout=60.0,
                 on_tools_changed=None):
        self.env = env
        self.cwd = cwd
        self.call_timeout = call_timeout
        self.on_tools_changed = on_tools_changed


class McpManagerOpts:
    """Опции McpManager (п155 R0917): call_timeout — дефолтный
    таймаут вызова серверов, workdir — рабочая директория серверов,
    base_schemas — базовые схемы тулзов (копия демона), sink — куда
    писать обновлённые схемы, retained_path — путь отложенных тулзов
    (mcp-config.jsonc)."""

    def __init__(self, call_timeout=60.0, workdir=None, base_schemas=None,
                 sink=None, retained_path=None):
        self.call_timeout = call_timeout
        self.workdir = workdir
        self.base_schemas = base_schemas
        self.sink = sink
        self.retained_path = retained_path

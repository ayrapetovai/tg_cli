# -*- coding: utf-8 -*-
"""Общий минимум инструментов харнеса (п82.4, 2026-12-25): тип ошибки
инструмента (ToolError — превращается в строку для модели), хелперы
аргументов/пути (_pos_int, _resolve) и общие потолки вывода
(MAX_READ_LINES/MAX_READ_BYTES — read и шелл-превью). Выделен, чтобы
harness_proc и harness_web зависели от него однонаправленно (иначе
цикл harness_tools ↔ новые модули); harness_tools реэкспортирует имена
— старые импорты работают как прежде."""

import os


# Потолки страницы read — как MAX_READ_LINES / MAX_READ_BYTES у
# opencode (packages/core/src/tool/read-filesystem.ts); общие для
# файловых тулз и _shell_preview (harness_proc: «те же потолки,
# что у read»)
MAX_READ_LINES = 2000
MAX_READ_BYTES = 50 * 1024


class ToolError(ValueError):
    """Ошибка инструмента: сообщение уходит модели (харнес превращает
    любое исключение в строку результата)."""


def _pos_int(value, name):
    """Целый аргумент >= 1: мусор — ToolError."""
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ToolError(f'{name}: ожидается целое число') from None
    if num < 1:
        raise ToolError(f'{name}: ожидается положительное целое число')
    return num


def _resolve(path_str, workdir):
    """Путь -> абсолютный путь. Относительные разрешаются от workdir
    (база удобства; сам workdir — не ограничение), абсолютные — по
    всей системе (решение владельца 2026-12-18: confinement снят)."""
    path = str(path_str or '').strip()
    if not path:
        raise ToolError('path: путь не задан')
    base = os.path.realpath(str(workdir or os.getcwd()))
    full = path if os.path.isabs(path) else os.path.join(base, path)
    return os.path.realpath(full)

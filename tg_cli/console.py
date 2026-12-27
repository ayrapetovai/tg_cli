# -*- coding: utf-8 -*-
"""Консольный вывод точек входа (cli.main, installer.py,
migrate_secrets.py)."""

import sys


def force_utf8_streams(*streams):
    """Стабильный UTF-8 вывод (консоли Windows по умолчанию cp866 —
    кириллица превращается в морзянку; errors='replace' — упрямые
    байты не роняют вывод). Сбой reconfigure (старый Python/нет
    атрибута) — не роняем. По умолчанию — stdout/stderr."""
    for stream in streams or (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

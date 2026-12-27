#!/usr/bin/env python3
"""Лаунчер tg-cli: работает из папки tg-cli без установки пакета.

    python main.py                    # REPL-режим
    python main.py send 123 "hi"      # CLI-режим (одна команда)
    python main.py --demo whoami      # демо-режим без токена
"""

import os
import sys

# Чтобы `import tg_cli` работал при запуске из любого места
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tg_cli.cli import main  # noqa: E402  # pylint: disable=wrong-import-position

if __name__ == '__main__':
    sys.exit(main())

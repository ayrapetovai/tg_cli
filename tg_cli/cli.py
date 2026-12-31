"""Точка входа: разбор глобальных флагов, CLI-режим (одна команда) и REPL."""

import argparse
import sys

from . import __version__, security
from .commands import Context, execute
from .config import Config
from .console import force_utf8_streams
from .repl import run_repl
from .ui import UI


def build_parser():
    """Построение argparse-парсера CLI (аргументы и режимы)."""
    parser = argparse.ArgumentParser(
        prog='tg-cli',
        description='Консольный клиент Telegram (Bot API). '
                    'Без аргументов запускается интерактивный режим (REPL). '
                    'Команды см. через help.',
    )
    parser.add_argument('--demo', action='store_true',
                        help='демо-режим: офлайн-симуляция API без токена')
    parser.add_argument('--user', action='store_true',
                        help='стартовать в user-режиме (MTProto/Telethon)')
    parser.add_argument('--config', metavar='PATH',
                        help='путь к файлу конфигурации')
    parser.add_argument('--no-color', action='store_true',
                        help='отключить цвета в выводе')
    parser.add_argument('--version', action='version',
                        version=f'tg-cli {__version__}')
    return parser


def main(argv=None):
    """Точка входа CLI: разбор argv и запуск команды."""
    argv = list(sys.argv[1:] if argv is None else argv)

    # Стабильный UTF-8 вывод в консолях Windows
    force_utf8_streams()

    ns, rest = build_parser().parse_known_args(argv)

    config = Config(ns.config)
    ui = UI(force_color=False if ns.no_color else None)
    ui.msg_colors = bool(config.data.get('msg_colors', True))

    # Общий лог клиента (~/.tg_cli/logs.jsonl, ротация по размеру);
    # сбой настройки не роняет клиент (logging_setup: тихий фолбэк)
    from .logging_setup import setup_logging
    setup_logging(config)

    # Безопасность: если у чувствительных файлов/папок слишком широкие
    # права — спросить; согласие → исправить и продолжить, отказ → выход.
    if not security.audit_permissions(config, ui):
        return 1

    ctx = Context(config)
    ctx.ui = ui  # для сообщений анти-flood (user-режим)
    ctx.demo = ns.demo
    if ns.user:
        ctx.backend = 'user'  # флажок — на эту сессию, без записи в конфиг

    if rest:
        # CLI-режим: выполнить одну команду и завершиться; код возврата
        # выставляет команда (agent-режим: 1 при {"ok": false})
        execute(ctx, rest, ui)
        return ctx.exit_code
    run_repl(ctx, ui)
    return 0


if __name__ == '__main__':
    main()

# -*- coding: utf-8 -*-
"""Общее логирование клиента (решение владельца, 2026-12-17).

Один файл ~/.tg_cli/client.log: ротация по размеру (log_max_mb /
log_backups), формат «время уровень сообщение». Логи только в файл —
stdout остаётся чистым JSON-выводом машины. Файл защищается так же,
как конфиг (0600). Ошибки настройки не роняют клиент: без файла
клиент работает как раньше, просто без журнала.

Токен и содержимое конфига в лог никогда не пишутся: события несут
только явные поля (ID, чат, результат). Тексты сообщений в INFO не
попадают (лог не раздувается)."""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import security

LOGGER_NAME = 'tg_cli'
LOG_FILENAME = 'client.log'

# Тихий фолбэк до setup_logging: без хендлера WARNING ушёл бы в stderr
# через logging.lastResort — stdout/stderr машины не засоряем
logging.getLogger(LOGGER_NAME).addHandler(logging.NullHandler())


def setup_logging(config):
    """Настроить логгер tg_cli: RotatingFileHandler в каталоге конфига.

    Возвращает логгер. При любой ошибке — NullHandler (молча, без
    файла): логирование не должно ронять клиент."""
    log = logging.getLogger(LOGGER_NAME)
    log.propagate = False
    for h in list(log.handlers):        # повторный setup не дублирует
        log.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    log.setLevel(logging.INFO)
    try:
        path = Path(config.path).parent / LOG_FILENAME
        security.create_private_dir(path.parent)
        h = RotatingFileHandler(
            path, maxBytes=int(config.log_max_mb * 1024 * 1024),
            backupCount=config.log_backups, encoding='utf-8')
        h.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s %(message)s'))
        log.addHandler(h)
        try:
            security.harden_file(path)
        except OSError:
            pass
    except Exception:
        log.addHandler(logging.NullHandler())
    return log


def get_logger():
    """Логгер tg_cli (без настройки — если setup не вызывался, пишет
    в никуда: no-handler + propagate=False)."""
    return logging.getLogger(LOGGER_NAME)

# -*- coding: utf-8 -*-
"""Общее логирование клиента (решение владельца, 2026-12-17).

Один файл ~/.tg_cli/journal.log: ротация по размеру (log_max_mb /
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
from .config import mask_secret_line

LOGGER_NAME = 'tg_cli'
LOG_FILENAME = 'journal.log'


class _SecretMaskFilter(logging.Filter):
    """Маскировка секретов в записях лога (п103 уровень 0, п. в;
    решение владельца 2026-12-23).

    Токен-подобные подстроки в сообщении и строковых аргументах
    записи — замаскированы: превью команд/кода (shell/code), бан-
    хвосты и URL не оставляют секретов в journal.log. Ошибка
    маскировки лог не роняет (best effort)."""

    def filter(self, record):
        try:
            record.msg = mask_secret_line(record.msg)
            args = record.args
            if args:
                if isinstance(args, tuple):
                    record.args = tuple(
                        mask_secret_line(a) if isinstance(a, str) else a
                        for a in args)
                elif isinstance(args, dict):
                    record.args = {
                        k: mask_secret_line(v) if isinstance(v, str) else v
                        for k, v in args.items()}
                elif isinstance(args, str):
                    record.args = mask_secret_line(args)
        except Exception:
            pass
        return True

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
    # Фильтр маскировки — без дублей при повторном setup (п103 п. в)
    log.filters = [f for f in log.filters
                   if not isinstance(f, _SecretMaskFilter)]
    log.addFilter(_SecretMaskFilter())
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

# -*- coding: utf-8 -*-
"""Общее логирование клиента (решение владельца, 2026-12-17; п121
2026-12-26: полный переход на JSONL — решение владельца, человекоче-
таемость не в приоритете).

Один файл ~/.tg_cli/logs.jsonl: JSON Lines — каждая запись ОДНА
строка-JSON; ротация по размеру (log_max_mb / log_backups). Логи
только в файл — stdout остаётся чистым JSON-выводом машины. Файл
защищается так же, как конфиг (0600). Ошибки настройки не роняют
клиент: без файла клиент работает как раньше, просто без журнала.

Формат записи (п121): {"ts": ISO-8601 с таймзоной и мс, "level":
"INFO", "msg": текст события, "module"/"func"/"line" — Call-site
автоматом из record, "fields": key=value-поля, выцепленные из
текста msg, <поля extra call-site>}. Полный инвентарь call-sites
покрыт автоматически: каждый сайт идентифицируется module/func/line
без правок call-sites; семантические поля — через extra={'event':
…, …} на call-site (formatter их кладёт верхним уровнем).

Миграция (п121): старый journal.log переименовывается в
journal.log.legacy один раз при старте новой версии (если
journal.log.legacy ещё нет).

Токен и содержимое конфига в лог никогда не пишутся: события несут
только явные поля (ID, чат, результат). Маскировка секретов — msg,
строковые аргументы записи И строковые значения extra (п103
уровень 0, п. в)."""

import json
import logging
import re
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import security
from .config import mask_secret_line

LOGGER_NAME = 'tg_cli'
LOG_FILENAME = 'logs.jsonl'
LEGACY_FILENAME = 'journal.log.legacy'

# Стандартные атрибуты Record — не дублируем их в extra-ключи JSON
_RESERVED = frozenset({
    'args', 'asctime', 'created', 'exc_info', 'exc_text', 'filename',
    'funcName', 'levelname', 'levelno', 'lineno', 'message', 'msecs',
    'module', 'msg', 'name', 'pathname', 'process', 'processName',
    'relativeCreated', 'stack_info', 'thread', 'threadName', 'taskName',
})

# key=value-поля из текста msg (ASCII-ключ, значение — число/слово):
# чат=473734258, сообщение=2835, rc=1 … — полем в "fields"
_KV_RE = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]*)=(-?\d+|[A-Za-z0-9_.:-]+)')


class _SecretMaskFilter(logging.Filter):
    """Маскировка секретов в записях лога (п103 уровень 0, п. в;
    решение владельца 2026-12-23; п121 — строковые значения extra).

    Токен-подобные подстроки в сообщении и строковых аргументах
    записи — замаскированы: превью команд/кода (shell/code), бан-
    хвосты и URL не оставляют секретов в журнале. Строковые
    значения extra-полей тоже маскируются. Ошибка маскировки лог
    не роняет (best effort)."""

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
            for k, v in list(record.__dict__.items()):
                if k in _RESERVED or not isinstance(v, str):
                    continue
                record.__dict__[k] = mask_secret_line(v)
        except Exception:
            pass
        return True


# Тихий фолбэк до setup_logging: без хендлера WARNING ушёл бы в stderr
# через logging.lastResort — stdout/stderr машины не засоряем
logging.getLogger(LOGGER_NAME).addHandler(logging.NullHandler())


class JsonLineFormatter(logging.Formatter):
    """Одна запись — одна строка JSON (п121). Не-сериализуемые extra —
    str(); сбой сериализации — фолбэк plain-строкой old-формата
    (логирование не роняет клиент)."""

    def format(self, record):
        try:
            msg = record.getMessage()
            data = {
                'ts': datetime.fromtimestamp(
                    record.created).astimezone().isoformat(
                        timespec='milliseconds'),
                'level': record.levelname,
                'msg': msg,
                'module': getattr(record, 'module', None),
                'func': getattr(record, 'funcName', None),
                'line': getattr(record, 'lineno', None),
            }
            fields = {}
            for m in _KV_RE.finditer(msg):
                fields.setdefault(m.group(1), m.group(2))
            if fields:
                data['fields'] = fields
            for k, v in record.__dict__.items():
                if k not in _RESERVED:
                    data[k] = v
            return json.dumps(data, ensure_ascii=False, default=str)
        except Exception:
            return '%(asctime)s %(levelname)s %(message)s' % {
                'asctime': self.formatTime(record),
                'levelname': record.levelname,
                'message': record.getMessage(),
            }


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
        _migrate_legacy(path)
        h = RotatingFileHandler(
            path, maxBytes=int(config.log_max_mb * 1024 * 1024),
            backupCount=config.log_backups, encoding='utf-8')
        h.setFormatter(JsonLineFormatter())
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


def _migrate_legacy(path):
    """Один раз: старый journal.log → journal.log.legacy (п121).
    Новый файл не существует, а старый есть — переименовываем;
    legacy-имя занято — не трогаем (история останется)."""
    try:
        legacy = path.parent / 'journal.log'
        if not path.exists() and legacy.exists():
            target = path.parent / LEGACY_FILENAME
            if not target.exists():
                legacy.rename(target)
    except Exception:
        pass
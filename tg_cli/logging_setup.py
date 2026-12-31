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

Миграция (п121; уточнение владельца 2026-12-26): старый journal.log*
конвертируется в JSONL и записывается в НАЧАЛО logs.jsonl — логи
непрерывны (старые записи перед новыми, в одном файле). Ротации
берутся в хронологическом порядке; если logs.jsonl уже существует
(например, пустой — его создал CLI-вызов до демона), конвертированные
записи ставятся ПЕРЕД его содержимым. Исходники удаляются после
проверенной конвертации.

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

# Старый формат записи: «2026-12-26 03:09:03,965 INFO текст»
_LEGACY_RECORD_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+'
    r'(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s?(.*)$')
_LEGACY_TS_FMT = '%Y-%m-%d %H:%M:%S,%f'
_LEGACY_FILE_RE = re.compile(r'journal\.log(?:\.(\d+))?')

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
                        mask_secret_line(arg) if isinstance(arg, str) else arg
                        for arg in args)
                elif isinstance(args, dict):
                    record.args = {
                        k: mask_secret_line(value) if isinstance(value, str) else value
                        for k, value in args.items()}
                elif isinstance(args, str):
                    record.args = mask_secret_line(args)
            for k, value in list(record.__dict__.items()):
                if k in _RESERVED or not isinstance(value, str):
                    continue
                record.__dict__[k] = mask_secret_line(value)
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
            for match in _KV_RE.finditer(msg):
                fields.setdefault(match.group(1), match.group(2))
            if fields:
                data['fields'] = fields
            for k, value in record.__dict__.items():
                if k not in _RESERVED:
                    data[k] = value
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
    for handler in list(log.handlers):        # повторный setup не дублирует
        log.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    # Фильтр маскировки — без дублей при повторном setup (п103 п. в)
    log.filters = [filt for filt in log.filters
                   if not isinstance(filt, _SecretMaskFilter)]
    log.addFilter(_SecretMaskFilter())
    log.setLevel(logging.INFO)
    try:
        path = Path(config.path).parent / LOG_FILENAME
        security.create_private_dir(path.parent)
        _migrate_legacy(path)
        handler = RotatingFileHandler(
            path, maxBytes=int(config.log_max_mb * 1024 * 1024),
            backupCount=config.log_backups, encoding='utf-8')
        handler.setFormatter(JsonLineFormatter())
        log.addHandler(handler)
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


def _collect_legacy_sources(path):
    """Журналы journal.log* каталога path.parent → список (N, путь);
    N — номер ротации (journal.log = 0). Хронологический порядок:
    убывание N (самый старый первым). Перенос из _migrate_legacy."""
    sources = []
    for entry in path.parent.iterdir():
        if not entry.is_file():
            continue
        match = _LEGACY_FILE_RE.fullmatch(entry.name)
        if match:
            sources.append((int(match.group(1)) if match.group(1) else 0, entry))
    # .N: больше N — старее; journal.log (0) — самый свежий.
    # Хронологический порядок: убывание N, затем journal.log
    sources.sort(key=lambda src: src[0], reverse=True)
    return sources


def _legacy_jsonl_lines(sources):
    """Строки JSONL из старых журналов (перенос из _migrate_legacy)."""
    lines = []
    for _, path in sources:
        for ts_raw, level, msg in _parse_legacy_file(path):
            lines.append(_legacy_json(ts_raw, level, msg))
    return lines


def _migrate_legacy(path):
    """Конвертация старого журнала в JSONL (п121; уточнение владельца
    2026-12-26 — логи непрерывны).

    Старые journal.log* (ротации в хронологическом порядке: от самой
    старой journal.log.N к journal.log) конвертируются в записи JSONL
    и записываются в НАЧАЛО logs.jsonl — новая история продолжается
    в том же файле. Если logs.jsonl уже существует (например, пустой —
    его создал CLI-вызов до демона), конвертированные записи ставятся
    ПЕРЕД его содержимым. Исходники удаляются только после проверки:
    все строки результата — валидный JSON и число записей совпало.
    Любая ошибка молчит: логирование не роняет клиент (исходники
    останутся нетронутыми)."""
    try:
        sources = _collect_legacy_sources(path)
        if not sources:
            return
        lines = _legacy_jsonl_lines(sources)
        if not lines:
            return
        existing = path.read_text(encoding='utf-8') if path.exists() else ''
        if existing and not existing.endswith('\n'):
            existing += '\n'    # обрезанная последняя строка — не склеим
        content = '\n'.join(lines) + '\n' + existing
        tmp = path.parent / (path.name + '.tmp')
        with open(tmp, 'w', encoding='utf-8') as filt:
            filt.write(content)
        try:
            count = 0
            with open(tmp, encoding='utf-8') as filt:
                for l in filt:
                    json.loads(l)
                    count += 1
        except Exception:
            tmp.unlink(missing_ok=True)
            return
        if count != len(lines) + len(existing.splitlines()):
            tmp.unlink(missing_ok=True)
            return
        tmp.replace(path)          # атомарная перезапись (Windows-safe)
        for _, legacy in sources:
            legacy.unlink()
    except Exception:
        pass


def _parse_legacy_file(path):
    """Старый журнал → список записей (ts_raw, level, msg).
    Многострочные записи (превью команд/шаблоны): строки без
    стартового паттерна дописываются к предыдущей записи через \\n.
    Мусор до первой записи — отдельная запись с ts=None."""
    recs = []
    orphans = []
    for line in path.read_text(encoding='utf-8',
                               errors='replace').splitlines():
        match = _LEGACY_RECORD_RE.match(line)
        if match:
            recs.append([match.group(1), match.group(2), match.group(3)])
        elif recs:
            recs[-1][2] += '\n' + line
        else:
            orphans.append(line)
    if orphans:
        recs.insert(0, [None, None, '\n'.join(orphans)])
    return recs


def _legacy_json(ts_raw, level, msg):
    """Старая запись → строка JSONL (тот же формат, что и новые
    записи; module/func/line у старых нет — ключей нет).
    ts — ISO-8601 с таймзоной и мс; msg маскируется (журнал до п103
    мог содержать несемаскированные секреты); key=value-поля —
    в fields (как у новых записей)."""
    ts = None
    if ts_raw:
        try:
            ts = datetime.strptime(ts_raw, _LEGACY_TS_FMT).astimezone() \
                .isoformat(timespec='milliseconds')
        except ValueError:
            ts = None
    msg = mask_secret_line(msg)
    data = {'ts': ts, 'level': level, 'msg': msg}
    fields = {}
    for match in _KV_RE.finditer(msg):
        fields.setdefault(match.group(1), match.group(2))
    if fields:
        data['fields'] = fields
    return json.dumps(data, ensure_ascii=False, default=str)

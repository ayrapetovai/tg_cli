# -*- coding: utf-8 -*-
"""Планировщик заданий (PROPOSALS.md п29, версия 1): персистентные
напоминания и периодические проверки.

Задания переживают рестарт демона (файл schedule.json рядом с
конфигом — как harness.session / file_snapshots); в отличие от
эфемерной очереди send-later (п10 — быстрая разовая задержка, не
трогается).

Тип задания (type, п54 v2 — решение владельца 2026-12-21):
    'text' — напоминание: текст уходит в чат при срабатывании (v1);
    'task' — задача для харнеса: событие-инструкция уходит в
            сессию чата создания (автономный ход; план HARNESS.md
            «Версия 2»). Тип обязателен; записи без type из файлов
            старого формата не загружаются (обратная совместимость
            не нужна).

Формат задания:
    {id, kind: 'once'|'interval', type: 'text'|'task', chat, text,
     when | interval_sec, created, last_fired, status}

Расписание (парсер):
    разовое:  --in N+s/m/h/d  (через N отnow; ЛЮБОЕ целое: 30m,
              90m, 2h, 150m)  /  --at ВРЕМЯ;
    интервал: --every N+s/m/h/d  (каждые N; ЛЮБОЕ целое).
    --at ВРЕМЯ (решение владельца 2026-12-21 — расширение форматов:
    модель жаловалась, что дату/день недели приходится прикидывать
    в голове): HH:MM (сегодня или завтра, если время уже прошло),
    ДД.ММ.ГГГГ ЧЧ:ММ / ГГГГ-ММ-ДД ЧЧ:ММ (конкретная дата),
    день недели ЧЧ:ММ («понедельник 09:30» — ближайшее будущее
    вхождение).
    cron-подобное — не в v1 (решение владельца: только если
    понадобится).

Лимиты (конфиг harness.schedule_*):
    schedule_max_jobs      — потолок активных заданий (дефолт 20);
    schedule_min_interval  — минимум интервала, сек (дефолт 60);
    schedule_retention_days — TTL сработавших разовых (дефолт 7;
                             0 — не чистить по возрасту).

Догон просроченного (решение плана): разовые — догоняем (как
send-later); интервальные — пропускаем (иначе после простоя шквал).
"""
import datetime
import json
import os
import re
import time
import uuid
from pathlib import Path

# Дефолты лимитов (конфиг harness.schedule_* перекрывает)
DEFAULT_MAX_JOBS = 20
DEFAULT_MIN_INTERVAL = 60
DEFAULT_RETENTION_DAYS = 7

# Единицы времени парсера расписания: s/m/h/d (секунды)
_UNITS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}

# --in 30m / --every 2h / --at 15:30
_DURATION_RE = re.compile(r'^(\d+)\s*([smhd])$', re.IGNORECASE)
_TIME_RE = re.compile(r'^(\d{1,2}):(\d{2})$')
# --at с датой/днём недели (решение владельца 2026-12-21: модель
# жаловалась, что дату/день недели приходится прикидывать в голове):
# ДД.ММ.ГГГГ ЧЧ:ММ или ГГГГ-ММ-ДД ЧЧ:ММ; «понедельник 09:30»/«пн 09:30»
_DATE_DMY_RE = re.compile(
    r'^(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})$')
_DATE_ISO_RE = re.compile(
    r'^(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})$')
_WEEKDAYS = {   # названия дней недели (полные + краткие) → weekday()
    'понедельник': 0, 'пн': 0,
    'вторник': 1, 'вт': 1,
    'среда': 2, 'ср': 2,
    'четверг': 3, 'чт': 3,
    'пятница': 4, 'пт': 4,
    'суббота': 5, 'сб': 5,
    'воскресенье': 6, 'вс': 6,
}
# Список форматов --at для сообщений об ошибках: модель сама
# поправится, перечитав его
_AT_FORMATS = ('HH:MM (сегодня/завтра); ДД.ММ.ГГГГ ЧЧ:ММ или '
               'ГГГГ-ММ-ДД ЧЧ:ММ (дата); день недели ЧЧ:ММ '
               "('понедельник 09:30'/'пн 09:30' — ближайшее будущее)")


class ScheduleError(ValueError):
    """Ошибка планировщика: сообщение уходит владельцу/модели."""


def parse_duration(spec):
    """'30m'/'2h'/'1d'/'45s' → секунды; ЛЮБОЕ целое число с единицей
    ('90m' — тоже; владелец 2026-12-21: модель принимала примеры из
    описания за полный список). Мусор — ScheduleError."""
    m = _DURATION_RE.match(str(spec).strip())
    if not m:
        raise ScheduleError(
            f'неверный формат времени: {spec!r} (целое число + '
            'единицу s/m/h/d — ЛЮБОЕ: 30s, 15m, 90m, 2h, 1d)')
    return int(m.group(1)) * _UNITS[m.group(2).lower()]


def parse_at(spec, now=None):
    """Строка расписания → unix-время ближайшего срабатывания
    (решение владельца 2026-12-21 — расширение форматов):
    - 'HH:MM' — сегодня, если время ещё не прошло, иначе завтра;
    - 'ДД.ММ.ГГГГ ЧЧ:ММ' / 'ГГГГ-ММ-ДД ЧЧ:ММ' — конкретная дата
      (несуществующая дата или прошедшая — ошибка);
    - 'понедельник 09:30' / 'пн 09:30' — ближайшее будущее
      вхождение этого дня недели.
    Мусор — ScheduleError со списком форматов (модель сама
    поправится)."""
    s = str(spec).strip()
    now = now or time.time()
    m = _TIME_RE.match(s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            raise ScheduleError(f'некорректное время: {spec!r}')
        lt = time.localtime(now)
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                              hour, minute, 0, 0, 0, -1))
        if target <= now:
            target += 86400      # время уже прошло — завтра
        return target
    m = _DATE_DMY_RE.match(s)
    if m:
        return _mkdated(int(m.group(3)), int(m.group(2)),
                        int(m.group(1)), int(m.group(4)),
                        int(m.group(5)), now, spec)
    m = _DATE_ISO_RE.match(s)
    if m:
        return _mkdated(int(m.group(1)), int(m.group(2)),
                        int(m.group(3)), int(m.group(4)),
                        int(m.group(5)), now, spec)
    # День недели: «понедельник 09:30» / «пн 09:30» — ближайшее
    # будущее вхождение (сегодня, если ещё не прошло)
    parts = s.lower().split()
    if len(parts) == 2 and parts[0] in _WEEKDAYS:
        m = _TIME_RE.match(parts[1])
        if m:
            hour, minute = int(m.group(1)), int(m.group(2))
            if hour > 23 or minute > 59:
                raise ScheduleError(f'некорректное время: {spec!r}')
            lt = time.localtime(now)
            delta = (_WEEKDAYS[parts[0]] - lt.tm_wday) % 7
            target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                  hour, minute, 0, 0, 0, -1))
            if delta == 0 and target <= now:
                delta = 7    # сегодняшнее вхождение прошло — неделя
            return target + delta * 86400
    raise ScheduleError(
        f'неверный формат времени: {spec!r} (форматы: {_AT_FORMATS})')


def _mkdated(year, mon, day, hour, minute, now, spec):
    """Дата + время → unix (для parse_at): несуществующая дата
    (31.02) или прошедшая — ScheduleError (прошедшая дата не должна
    молча превращаться в немедленный догон-срабатывание)."""
    if hour > 23 or minute > 59:
        raise ScheduleError(f'некорректное время: {spec!r}')
    try:
        ddate = datetime.date(year, mon, day)
    except ValueError:
        raise ScheduleError(f'некорректная дата: {spec!r}') from None
    target = time.mktime((ddate.year, ddate.month, ddate.day,
                          hour, minute, 0, 0, 0, -1))
    if target <= now:
        raise ScheduleError(f'дата в прошлом: {spec!r}')
    return target


# Формат человекочитаемой даты срабатывания (when_str — решение
# владельца 2026-12-21)
WHEN_STR_FMT = '%d.%m.%Y %H:%M'


def format_when(ts):
    """unix-время → человекочитаемая дата локального времени
    ('21.12.2026 15:30'). Нужна там, где дату видят модель и админ
    без конвертации unix-ts в голове (ошибкопригодно): квитанции
    инструмента schedule (list/add) и CLI schedule list (решение
    владельца 2026-12-21). None/мусор — None."""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    return time.strftime(WHEN_STR_FMT, time.localtime(ts))


class Scheduler:
    """Хранилище расписаний: файл рядом с конфигом, переживает
    рестарт. Операции: add / list / del / tick. Все изменения —
    атомарная запись (tmp + replace, как Config.save)."""

    def __init__(self, path, max_jobs=DEFAULT_MAX_JOBS,
                 min_interval=DEFAULT_MIN_INTERVAL,
                 retention_days=DEFAULT_RETENTION_DAYS):
        self.path = Path(path)
        self.max_jobs = int(max_jobs)
        self.min_interval = int(min_interval)
        self.retention_days = retention_days
        self._jobs = {}       # id → задание
        self._loaded = False
        self._raw = None      # содержимое файла при последней
                              # чтении/записи (детекция изменений, п78)

    # ---- загрузка/сохранение ---------------------------------------------

    def _load(self):
        """Загрузить расписание. Повторно — только если файл изменился
        на диске; детекция — по СОДЕРЖИМОМУ, не по mtime (п78,
        2026-12-21: у таймстампа файла конечная гранулярность — две
        записи в один такт часов дают идентичный st_mtime, и изменение
        CLI-процесса пропускалось бы; файл мал, чтение дёшево).
        Задания создаёт и удаляет CLI (отдельный процесс), а демон
        держит своё состояние. Перечитывание — ЗАМЕНА состояния,
        а не слияние: иначе задание, удалённое через CLI, осталось бы
        в памяти демона и воскресало при следующем сохранении (баг
        полных тестов п29, 2026-12-18)."""
        try:
            raw = self.path.read_text(encoding='utf-8')
        except OSError:
            raw = None
        if raw is not None and self._loaded and raw == self._raw:
            return    # содержимое не менялось — память актуальна
        self._loaded = True
        self._raw = raw
        jobs = {}
        if raw is not None:
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and isinstance(data.get('jobs'),
                                                         list):
                    for j in data['jobs']:
                        if isinstance(j, dict) and j.get('id'):
                            # записи без корректного type пропускаются:
                            # обратная совместимость не нужна (решение
                            # владельца 2026-12-21) — файлы старого
                            # формата не мигрируются
                            if j.get('type') not in ('text', 'task'):
                                continue
                            jobs[str(j['id'])] = j
            except ValueError:
                pass       # битый файл — пустое расписание
        self._jobs = jobs

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            data = {'jobs': list(self._jobs.values())}
            tmp = self.path.with_suffix('.tmp')
            text = json.dumps(data, ensure_ascii=False, indent=1)
            tmp.write_text(text, encoding='utf-8')
            os.replace(tmp, self.path)
            self._raw = text    # своя запись — содержимое известно
        except OSError:
            pass    # расписание — не критично ронять демон записью

    # ---- операции ----------------------------------------------------------

    def add(self, chat, text, type, when=None, interval_sec=None,
            now=None):
        """Создать задание. type — 'text' (напоминание: текст в чат)
        или 'task' (задача для харнеса, п54 v2); when — unix-время
        (разовое) ИЛИ interval_sec (интервал). Возвращает задание."""
        self._load()
        now = now or time.time()
        text = str(text or '').strip()
        if not text:
            raise ScheduleError('пустой текст задания')
        chat = str(chat).strip()
        if not chat:
            raise ScheduleError('не указан чат')
        type = str(type or '').strip().lower()
        if type not in ('text', 'task'):
            raise ScheduleError(
                f'неизвестный тип задания: {type!r} (text или task)')
        if (when is None) == (interval_sec is None):
            raise ScheduleError('нужно одно: when (разовое) или '
                                'interval_sec (интервал)')
        if interval_sec is not None:
            interval_sec = int(interval_sec)
            if interval_sec < self.min_interval:
                raise ScheduleError(
                    f'интервал меньше минимума ({self.min_interval} с)')
        active = [j for j in self._jobs.values()
                  if j.get('status') == 'active']
        if len(active) >= self.max_jobs:
            raise ScheduleError(
                f'достигнут потолок активных заданий ({self.max_jobs})')
        job = {'id': uuid.uuid4().hex[:12], 'chat': chat, 'text': text,
               'type': type, 'created': now, 'status': 'active'}
        if when is not None:
            job['kind'] = 'once'
            job['when'] = float(when)
        else:
            job['kind'] = 'interval'
            job['interval_sec'] = interval_sec
            job['when'] = now + interval_sec    # первое срабатывание
        self._jobs[job['id']] = job
        self._save()
        return dict(job)

    def list_jobs(self):
        """Активные задания (отсортированы по когда сработает)."""
        self._load()
        active = [j for j in self._jobs.values()
                  if j.get('status') == 'active']
        active.sort(key=lambda j: j.get('when', 0))
        return [dict(j) for j in active]

    def delete(self, job_id):
        """Удалить задание по id. Возвращает задание или None."""
        self._load()
        job = self._jobs.pop(str(job_id), None)
        if job is not None:
            self._save()
        return dict(job) if job else None

    def tick(self, now=None):
        """Обработать наступившие задания. Возвращает список
        сработавших {id, chat, text, kind, type} (демон по типу
        выбирает действие: 'text' — текст в чат, 'task' — событие
        в сессию харнеса). Разовые после сработки уходят в статус
        'fired' (TTL-чистка); интервальные перепланируются на
        следующий интервал. Догон: разовые просроченные —
        срабатывают; интервальные просроченные — одно срабатывание
        + перепланирование отnow (пропуск шквала).

        Статусное изменение (fired / перепланирование) происходит
        при вызове тика — до отправки: при сбое отправки интервал
        не зациклится (when уже сдвинут, повтор — через интервал).
        confirm_delivered(id, ok) — результат отправки: при ok=True
        разовое уходит в fired, при ok=False (сеть легла между
        тиком и отправкой) — задание возвращается в активные."""
        self._load()
        now = now or time.time()
        fired = []
        changed = False
        for job in list(self._jobs.values()):
            if job.get('status') != 'active':
                continue
            if job.get('when', 0) > now:
                continue
            fired.append({'id': job['id'], 'chat': job['chat'],
                          'text': job['text'], 'kind': job['kind'],
                          'type': job['type']})
            if job['kind'] == 'interval':
                # интервал: перепланирование отnow при тике (пропуск
                # шквала после простоя — одно срабатывание; при сбое
                # отправки не зациклится: when уже сдвинут)
                job['when'] = now + job['interval_sec']
            job['pending_delivered'] = False   # ждём confirm от демона
            changed = True
        if changed:
            self._save()
        # TTL fired — независимо от того, были ли сработки этим тиком
        # (иначе старый fired копился бы до следующей сработки)
        self._purge_fired(now)
        return fired

    def confirm_delivered(self, job_id, ok):
        """Результат доставки сработавшего задания (демон зовёт после
        отправки текста в чат или инъекции события в харнес). ok=True
        — разовое уходит в fired (last_fired
        ставится здесь — при сбое отправки TTL не засчитает
        недоставленное); ok=False — задание возвращается в активные
        (разовое —when не менялся, повтор на следующем тике;
        интервал —when уже сдвинут при тике, повтор через интервал,
        не шквал)."""
        self._load()
        job = self._jobs.get(str(job_id))
        if job is None or 'pending_delivered' not in job:
            return
        job.pop('pending_delivered')
        now = time.time()
        if ok:
            if job.get('kind') == 'once':
                job['status'] = 'fired'
            job['last_fired'] = now
        else:
            if job.get('kind') == 'once':
                job['status'] = 'active'
        self._save()

    def _purge_fired(self, now):
        """TTL сработавших разовых: старше retention_days — удалить
        из расписания."""
        if not self.retention_days or self.retention_days <= 0:
            return
        cutoff = now - self.retention_days * 86400
        for jid in list(self._jobs.keys()):
            j = self._jobs[jid]
            if (j.get('status') == 'fired'
                    and j.get('last_fired', 0) < cutoff):
                self._jobs.pop(jid, None)

    def status_summary(self):
        """Кратко для agent status: активные + ближайшее срабатывание."""
        self._load()
        active = [j for j in self._jobs.values()
                  if j.get('status') == 'active']
        nxt = min((j.get('when', 0) for j in active), default=None)
        return {'active': len(active), 'next': nxt}

    def total_jobs(self):
        """Всего заданий в расписании (включая fired — для отладки)."""
        self._load()
        return len(self._jobs)


def make_scheduler(cfg):
    """Scheduler из конфига (harness.schedule_*; отсутствие/мусор —
    дефолты модуля). Путь: schedule.json рядом с конфигом."""
    h = cfg.harness if hasattr(cfg, 'harness') else {}

    def _i(key, default):
        v = h.get(key, default) if isinstance(h, dict) else default
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    return Scheduler(
        Path(str(cfg.path)).parent / 'schedule.json',
        max_jobs=_i('schedule_max_jobs', DEFAULT_MAX_JOBS),
        min_interval=_i('schedule_min_interval', DEFAULT_MIN_INTERVAL),
        retention_days=_i('schedule_retention_days',
                          DEFAULT_RETENTION_DAYS))
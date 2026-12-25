# -*- coding: utf-8 -*-
"""Планировщик заданий (PROPOSALS.md п29, версия 1): персистентные
напоминания и периодические проверки.

Задания переживают рестарт демона: хранилище — таблица schedule в
реестре runtime.db рядом с конфигом (п108.2, решение владельца
2026-12-25; прецедент harness.session / file_snapshots). Легаси-файл
schedule.json мигрирует при первом обращении (идемпотентно, файл
удаляется после успешной миграции — маркер миграции; прецедент:
легаси-ключи конфига, п106/п108). Записи — per-job upsert: CLI и
демон пишут в одну таблицу без взаимной перезаписи. В отличие от
очереди send-later (п10 — быстрая разовая задержка; с п108.2 она
тоже персистентна — очередь демона в реестре).

Тип задания (type, п54 v2 — решение владельца 2026-12-21):
    'text' — напоминание: текст уходит в чат при срабатывании (v1);
    'task' — задача для харнеса: событие-инструкция уходит в
            сессию чата создания (автономный ход; план HARNESS.md
            «Версия 2»). Тип обязателен; записи без type из файлов
            старого формата не загружаются (обратная совместимость
            не нужна).

Формат задания:
    {id, kind: 'once'|'interval'|'recurring', type: 'text'|'task',
     chat, text, when | interval_sec | recur, created, last_fired,
     status}

Расписание (парсер):
    разовое:  --in N+s/m/h/d  (через N отnow; ЛЮБОЕ целое: 30m,
              90m, 2h, 150m)  /  --at ВРЕМЯ;
    интервал: --every N+s/m/h/d  (каждые N; ЛЮБОЕ целое);
    якорный повтор (п55 ч.1 п.5 — решение владельца 2026-12-21,
    ограниченная форма вместо cron): --every «ключ ЧЧ:ММ» —
    фиксированный момент по расписанию (не интервал отnow):
    «daily 09:00» / «ежедневно 09:00» — ежедневно; «weekdays
    09:00» / «будни 09:00» — по будням; «пн 09:30» (день недели)
    — еженедельно в этот день. Пропущенное время не копит шквал:
    одно срабатывание и прыжок к следующему по расписанию.
    --at ВРЕМЯ (решение владельца 2026-12-21 — расширение форматов:
    модель жаловалась, что дату/день недели приходится прикидывать
    в голове): HH:MM (сегодня или завтра, если время уже прошло),
    ДД.ММ.ГГГГ ЧЧ:ММ / ГГГГ-ММ-ДД ЧЧ:ММ (конкретная дата),
    день недели ЧЧ:ММ («понедельник 09:30» — ближайшее будущее
    вхождение).
    Полный cron — не в v1 (решение владельца: ограниченная форма
    daily/weekdays вместо cron; полный cron — только если
    понадобится).

Лимиты (конфиг harness.schedule_*):
    schedule_max_jobs      — потолок активных заданий (дефолт 20);
    schedule_min_interval  — минимум интервала, сек (дефолт 60);
    schedule_retention_days — TTL сработавших разовых (дефолт 7;
                             0 — не чистить по возрасту).

Догон просроченного (решение плана): разовые — догоняем (как
send-later); интервальные — пропускаем (иначе после простоя шквал).

Правка на лету (п79.3/п80, решения владельца 2026-12-25):
    reschedule — смена расписания задания (ровно одно из when/
    interval_sec/recur — правила те же, что у add; смена kind:
    новое расписание определяет поведение ПОЛНОСТЬЮ, старые поля
    стираются; created/last_fired/имя сохраняются); skip — пропуск
    одного срабатывания без отправки (interval — when + интервал;
    recurring — следующий слот по расписанию; once — пометка
    status='skipped' и TTL-чистка как у fired). reschedule/skip
    НЕ видят задания в окне доставки/подтверждения (маркер
    pending_delivered) и неактивные — «не найдено».
"""
import datetime
import json
import re
import time
import uuid
from pathlib import Path

from . import runtime_store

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


# Якорный повтор для every (п55 ч.1 п.5, решение владельца
# 2026-12-21): фиксированный момент по расписанию (не интервал от
# now). Формат '<ключ> HH:MM': 'daily'/'ежедневно' — ежедневно;
# 'weekdays'/'будни' — по будням; день недели — еженедельно в этот
# день ('пн 09:30'). Ключ однословный (пробел от времени).
_RECUR_DAILY = ('daily', 'ежедневно', 'everyday')
_RECUR_WEEKDAYS = ('weekdays', 'будни', 'workdays')
_WEEKDAY_IDX = [0, 1, 2, 3, 4]      # пн..пт (weekday(): 0..4)


def parse_recur(spec):
    """Якорный повтор → {'hour', 'minute', 'days'} (days=None —
    ежедневно). Формат: '<ключ> HH:MM', ключ — daily/ежедневно,
    weekdays/будни или день недели. Мусор — ScheduleError."""
    s = str(spec).strip().lower()
    parts = s.split()
    if len(parts) != 2:
        raise ScheduleError(
            f'неверный формат повтора: {spec!r} (ожидалось ключ + '
            "время: 'daily 09:00' / 'будни 09:00' / 'пн 09:30')")
    key, tspec = parts
    m = _TIME_RE.match(tspec)
    if not m:
        raise ScheduleError(
            f'неверное время в повторе: {spec!r} (ЧЧ:ММ после ключа: '
            'daily/ежедневно, weekdays/будни, день недели)')
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        raise ScheduleError(f'некорректное время: {spec!r}')
    if key in _RECUR_DAILY:
        days = None
    elif key in _RECUR_WEEKDAYS:
        days = list(_WEEKDAY_IDX)
    elif key in _WEEKDAYS:
        days = [_WEEKDAYS[key]]
    else:
        raise ScheduleError(
            f'неизвестный ключ повтора: {key!r} (daily/ежедневно, '
            'weekdays/будни или день недели: пн..вс)')
    return {'hour': hour, 'minute': minute, 'days': days}


def next_recur_time(recur, after=None):
    """Ближайшее срабатывание якорного повтора, СТРОГО после `after`
    (якорь — от расписания, не от now: пропущенное не копит шквал —
    одно срабатывание и прыжок к следующему по расписанию). recur —
    {'hour','minute','days'}."""
    now = time.time() if after is None else float(after)
    hour, minute = int(recur['hour']), int(recur['minute'])
    days = recur.get('days')
    lt = time.localtime(now)
    target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                          hour, minute, 0, 0, 0, -1))
    for _ in range(8):        # максимум неделя + сутки
        tdl = time.localtime(target)
        if target > now and (days is None or tdl.tm_wday in days):
            return target
        target += 86400
    raise ScheduleError('не удалось вычислить ближайшее срабатывание '
                        f'повтора: {recur!r}')


def parse_every(spec):
    """Значение every/--every → kwargs для Scheduler.add: интервал
    ('30m' → interval_sec) ИЛИ якорный повтор ('daily 09:00' →
    recur). п55 ч.1 п.5."""
    s = str(spec).strip()
    parts = s.lower().split()
    if parts and (parts[0] in _RECUR_DAILY
                  or parts[0] in _RECUR_WEEKDAYS
                  or parts[0] in _WEEKDAYS):
        return {'recur': parse_recur(s)}
    return {'interval_sec': parse_duration(s)}


def format_recur(recur):
    """Якорный повтор → человекочитаемо ('ежедневно 09:00', 'по
    будням 09:00', 'понедельник 09:30'). Для квитанций (модель/админ
    видят расписание без конвертации). None/мусор — None."""
    if not isinstance(recur, dict):
        return None
    try:
        hour, minute = int(recur['hour']), int(recur['minute'])
    except (KeyError, TypeError, ValueError):
        return None
    days = recur.get('days')
    hhmm = f'{hour:02d}:{minute:02d}'
    if days is None:
        return f'ежедневно {hhmm}'
    if sorted(days) == _WEEKDAY_IDX:
        return f'по будням {hhmm}'
    names = [next((k for k, v in _WEEKDAYS.items() if v == d), str(d))
             for d in sorted(days)]
    return ', '.join(names) + ' ' + hhmm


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


# Относительное время для квитанций (п55 ч.1, решение владельца
# 2026-12-21): «через N / опоздала на N» рядом с when_str, чтобы
# модель и админ не конвертировали разницу unix-ts в голове (та же
# философия, что у when_str). Единицы — те же s/m/h/d, что в in/every;
# округление до целых (порог 60 с).


def _plural(n, one, few, many):
    """Русская плюрализация после числительного: 1 час / 2 часа /
    5 часов. Формы передаются явно (род отличается: минута / 1 минуту /
    2 минуты / 5 минут)."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def _delta_n_unit(delta):
    """Модуль разницы (сек) → (целое, форма единицы с учётом числа).
    Порог 60 с: секунды / минуты / часы / дни."""
    delta = abs(float(delta))
    if delta < 60:
        n = int(round(delta))
        return n, _plural(n, 'секунду', 'секунды', 'секунд')
    if delta < 3600:
        n = int(round(delta / 60))
        return n, _plural(n, 'минуту', 'минуты', 'минут')
    if delta < 86400:
        n = int(round(delta / 3600))
        return n, _plural(n, 'час', 'часа', 'часов')
    n = int(round(delta / 86400))
    return n, _plural(n, 'день', 'дня', 'дней')


def format_delta(ts, now=None):
    """unix-время → относительная дельта ('через 5 минут', 'опоздала
    на 2 часа'). None/мусор — None. now — текущее время (тесты)."""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    now = time.time() if now is None else float(now)
    delta = ts - now
    n, unit = _delta_n_unit(delta)
    if delta < 0:
        return f'опоздала на {n} {unit}'
    return f'через {n} {unit}'


def format_late(sec):
    """Опоздание (сек) → фраза с количеством ('2 часа', '30 минут').
    Демон вешает её на опоздавшее событие задачи (п55 ч.1 п.4:
    задание должно было сработать раньше, но демон спал)."""
    n, unit = _delta_n_unit(sec)
    return f'{n} {unit}'


def _check_schedule(when, interval_sec, recur, min_interval):
    """Валидация расписания — общие правила add и reschedule
    (п79.3/п80): ровно одно из трёх; интервал — не меньше
    min_interval; recur — hour/minute/days в границах. Возвращает
    нормализованные значения (recur — словарь с тремя ключами).
    Мусор — ScheduleError (сообщения те же, что были в add)."""
    schedules = [s is not None
                 for s in (when, interval_sec, recur)]
    if sum(schedules) != 1:
        raise ScheduleError('нужно ровно одно расписание: when '
                            '(разовое), interval_sec (интервал) '
                            'или recur (якорный повтор)')
    if interval_sec is not None:
        interval_sec = int(interval_sec)
        if interval_sec < min_interval:
            raise ScheduleError(
                f'интервал меньше минимума ({min_interval} с)')
    if recur is not None:
        # якорный повтор (п55 ч.1 п.5): hour/minute/days в границах
        try:
            hour, minute = int(recur['hour']), int(recur['minute'])
        except (KeyError, TypeError, ValueError):
            raise ScheduleError(
                'recur должен быть словарём с hour/minute/days'
            ) from None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ScheduleError(
                f'некорректное время повтора: {hour}:{minute}')
        days = recur.get('days')
        if days is not None:
            days = [int(d) for d in days]
            if not days or not all(0 <= d <= 6 for d in days):
                raise ScheduleError(
                    'recur days — список weekday() 0 (пн) .. 6 (вс)')
            recur = {'hour': hour, 'minute': minute, 'days': days}
        else:
            recur = {'hour': hour, 'minute': minute, 'days': None}
    return when, interval_sec, recur


def _not_found_msg(job_id, name):
    """Сообщение «не найдено» для reschedule/skip (п79.3/п80) — тот
    же формат, что у del в op_schedule."""
    target = str(job_id or '').strip() or str(name or '').strip()
    return f'задание {target!r} не найдено'


class Scheduler:
    """Хранилище расписаний: таблица schedule в реестре runtime.db
    рядом с конфигом (п108.2), переживает рестарт. Операции:
    add / list / del / reschedule / skip / tick. Записи — per-job
    upsert: CLI и демон — писатели одной таблицы, взаимной
    перезаписи нет. Аргумент store — RuntimeErrorStore ИЛИ путь к
    файлу БД (своё хранилище; прямое конструирование/тесты)."""

    def __init__(self, store, max_jobs=DEFAULT_MAX_JOBS,
                 min_interval=DEFAULT_MIN_INTERVAL,
                 retention_days=DEFAULT_RETENTION_DAYS,
                 legacy_path=None):
        if isinstance(store, runtime_store.RuntimeErrorStore):
            self.store = store
        else:
            # путь (str/Path) — своё хранилище в этом файле; None —
            # только память (страховка: расписание не критично)
            self.store = (runtime_store.RuntimeErrorStore(store)
                          if store is not None else None)
        self.legacy_path = (Path(legacy_path) if legacy_path
                            else None)
        self.max_jobs = int(max_jobs)
        self.min_interval = int(min_interval)
        self.retention_days = retention_days
        self._jobs = {}       # id → задание (кеш на время операции)
        self._migration_tried = False   # легаси-миграция — раз на
                                        # экземпляр (битый файл не
                                        # спамил бы предупреждением)

    # ---- загрузка/сохранение ---------------------------------------------

    def _load(self):
        """Загрузить расписание из реестра. Таблица мала — чтение
        каждый раз (источник истины — таблица; память — кеш на время
        операции). Задания создаёт и удаляет CLI (отдельный процесс),
        а демон держит своё состояние: перечитывание — ЗАМЕНА
        состояния, а не слияние: иначе задание, удалённое через CLI,
        осталось бы в памяти демона и воскресало при следующем
        сохранении (баг полных тестов п29, 2026-12-18)."""
        self._maybe_migrate()
        self._jobs = (self.store.jobs_all()
                      if self.store is not None else {})

    def _maybe_migrate(self):
        """Легаси schedule.json → реестр (п108.2): один раз на
        экземпляр. Файл — маркер миграции: после успешного переноса
        удаляется (прецедент: легаси-ключи конфига, п106/п108).
        Идемпотентно: upsert по job_id — параллельный старт CLI и
        демона безопасен. Сбой записи — файл остаётся (повтор при
        следующем обращении); битый JSON — пустое расписание (старая
        семантика п29), файл не удаляем (данные не трогаем)."""
        if (self._migration_tried or self.store is None
                or self.legacy_path is None
                or not self.legacy_path.exists()):
            return
        self._migration_tried = True
        try:
            raw = self.legacy_path.read_text(encoding='utf-8')
        except OSError:
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return       # битый файл — пустое расписание
        jobs = []
        if isinstance(data, dict) and isinstance(data.get('jobs'), list):
            for j in data['jobs']:
                if (isinstance(j, dict) and j.get('id')
                        # записи без корректного type пропускаются:
                        # обратная совместимость не нужна (решение
                        # владельца 2026-12-21)
                        and j.get('type') in ('text', 'task')):
                    jobs.append(j)
        ok = True
        for j in jobs:
            if not self.store.job_put(str(j['id']), j):
                ok = False
        if ok:
            try:
                self.legacy_path.unlink()
            except OSError:
                pass

    def _store_put(self, job):
        """Записать одно задание в реестр (per-job upsert — CLI и
        демон не перезаписывают друг друга)."""
        if self.store is not None and job is not None:
            self.store.job_put(str(job.get('id')), job)

    def _store_del(self, job_id):
        """Удалить одно задание из реестра."""
        if self.store is not None:
            self.store.job_del(str(job_id))

    # ---- операции ----------------------------------------------------------

    def add(self, chat, text, type, when=None, interval_sec=None,
            recur=None, now=None, name=None):
        """Создать задание. type — 'text' (напоминание: текст в чат)
        или 'task' (задача для харнеса, п54 v2); ровно одно
        расписание: when (разовое unix-время), interval_sec
        (интервал) или recur (якорный повтор {'hour','minute','days'},
        п55 ч.1 п.5); name — опциональное имя (п55 ч.1: отмена по
        имени, коллизии запрещены). Возвращает задание."""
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
        # name (п55 ч.1): опциональное короткое имя — отмена по имени
        # без поиска id. Коллизия запрещена: отказ со списком id
        # кандидатов (решение владельца 2026-12-21).
        name = str(name or '').strip()
        if name:
            dup = [j['id'] for j in self._jobs.values()
                   if j.get('status') == 'active'
                   and str(j.get('name') or '') == name]
            if dup:
                raise ScheduleError(
                    f'имя {name!r} уже занято (id: {", ".join(dup)}) — '
                    'выбери другое имя или отменить старое')
        # валидация расписания — общая с reschedule (п79.3/п80)
        when, interval_sec, recur = _check_schedule(
            when, interval_sec, recur, self.min_interval)
        active = [j for j in self._jobs.values()
                  if j.get('status') == 'active']
        if len(active) >= self.max_jobs:
            raise ScheduleError(
                f'достигнут потолок активных заданий ({self.max_jobs})')
        job = {'id': uuid.uuid4().hex[:12], 'chat': chat, 'text': text,
               'type': type, 'created': now, 'status': 'active'}
        if name:
            job['name'] = name
        if when is not None:
            job['kind'] = 'once'
            job['when'] = float(when)
        elif interval_sec is not None:
            job['kind'] = 'interval'
            job['interval_sec'] = interval_sec
            job['when'] = now + interval_sec    # первое срабатывание
        else:
            # якорный повтор (п55 ч.1 п.5): первое срабатывание —
            # ближайшее по расписанию, дальше tick перепланирует от
            # расписания (не от now)
            job['kind'] = 'recurring'
            job['recur'] = recur
            job['when'] = next_recur_time(recur, now)
        self._jobs[job['id']] = job
        self._store_put(job)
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
            self._store_del(job['id'])
        return dict(job) if job else None

    def delete_by_name(self, name):
        """Удалить задание по имени (п55 ч.1). Среди активных заданий
        имена уникальны (коллизии запрещены при add), поэтому совпадение
        единственно. Возвращает задание или None."""
        self._load()
        name = str(name or '').strip()
        if not name:
            return None
        for jid, job in self._jobs.items():
            if (job.get('status') == 'active'
                    and str(job.get('name') or '') == name):
                job = self._jobs.pop(jid)
                self._store_del(jid)
                return dict(job)
        return None

    def _find_editable(self, job_id, name):
        """Задание для reschedule/skip (п79.3/п80): активное и НЕ в
        окне доставки/подтверждения (без маркера pending_delivered —
        решение владельца 2026-12-25: reschedule/skip такие задания
        не видят). Приоритет — id, затем имя (имена уникальны среди
        активных). Не найдено — None."""
        self._load()
        job_id = str(job_id or '').strip()
        name = str(name or '').strip()
        if job_id:
            job = self._jobs.get(job_id)
            if (job is not None
                    and job.get('status') == 'active'
                    and 'pending_delivered' not in job):
                return job
            return None
        if name:
            for j in self._jobs.values():
                if (j.get('status') == 'active'
                        and 'pending_delivered' not in j
                        and str(j.get('name') or '') == name):
                    return j
        return None

    def reschedule(self, job_id=None, name=None, when=None,
                   interval_sec=None, recur=None, now=None):
        """Смена расписания задания (п79.3/п80, решения владельца
        2026-12-25): kind и расписание заменяются ПОЛНОСТЬЮ (правила
        те же, что у add: первое срабатывание — when / now +
        interval_sec / next_recur_time); старые поля расписания
        (when/interval_sec/recur) стираются. Сохраняются created/
        last_fired/name/type/chat/text. Задания в окне доставки/
        подтверждения (pending_delivered) и неактивные не видятся.
        Не найдено или мусор в расписании — ScheduleError."""
        job = self._find_editable(job_id, name)
        if job is None:
            raise ScheduleError(_not_found_msg(job_id, name))
        now = now or time.time()
        when, interval_sec, recur = _check_schedule(
            when, interval_sec, recur, self.min_interval)
        # смена kind (решение владельца 2026-12-25): новое
        # расписание — полная картина, старые поля стираются
        for k in ('when', 'interval_sec', 'recur'):
            job.pop(k, None)
        if when is not None:
            job['kind'] = 'once'
            job['when'] = float(when)
        elif interval_sec is not None:
            job['kind'] = 'interval'
            job['interval_sec'] = interval_sec
            job['when'] = now + interval_sec    # первое срабатывание
        else:
            # якорный повтор: первое срабатывание — ближайшее по
            # расписанию (как в add)
            job['kind'] = 'recurring'
            job['recur'] = recur
            job['when'] = next_recur_time(recur, now)
        self._store_put(job)
        return dict(job)

    def skip(self, job_id=None, name=None, now=None):
        """Пропуск одного срабатывания без отправки (п79.3/п80,
        решения владельца 2026-12-25): interval — when сдвигается
        на один интервал вперёд (слот от старого when, не от now);
        recurring — на следующий слот по расписанию (строго после
        текущего when); once — задание помечается пропущенным
        (status='skipped', last_fired ставится — TTL-чистка как у
        fired; решение владельца 2026-12-25: «пометить пропущенным
        и всё»). Просрочка не трактуется специально: если после
        сдвига when ещё в прошлом, следующий тик сработает с
        пометкой опоздания (шквал не копится). Не найдено —
        ScheduleError."""
        job = self._find_editable(job_id, name)
        if job is None:
            raise ScheduleError(_not_found_msg(job_id, name))
        now = now or time.time()
        kind = job.get('kind')
        if kind == 'once':
            job['status'] = 'skipped'
            job['last_fired'] = now
        elif kind == 'interval':
            try:
                job['when'] = (float(job['when'])
                               + int(job['interval_sec']))
            except (KeyError, TypeError, ValueError):
                raise ScheduleError(
                    'задание повреждено: нет when/interval_sec'
                ) from None
        elif kind == 'recurring':
            try:
                job['when'] = next_recur_time(job['recur'],
                                              job.get('when') or 0)
            except (KeyError, TypeError, ValueError):
                raise ScheduleError(
                    'задание повреждено: нет recur') from None
        else:
            raise ScheduleError(f'неизвестный вид задания: {kind!r}')
        self._store_put(job)
        return dict(job)

    def tick(self, now=None):
        """Обработать наступившие задания. Возвращает список
        сработавших {id, chat, text, kind, type} (демон по типу
        выбирает действие: 'text' — текст в чат, 'task' — событие
        в сессию харнеса). Разовые после сработки уходят в статус
        'fired' (TTL-чистка); интервальные перепланируются на
        следующий интервал; якорные повторы — на ближайшее
        срабатывание по расписанию (строго после now). Догон:
        разовые просроченные — срабатывают; интервальные и
        якорные просроченные — одно срабатывание + перепланирование
        вперёд (пропуск шквала).

        Статусное изменение (fired / перепланирование) происходит
        при вызове тика — до отправки: при сбое отправки интервал
        не зациклится (when уже сдвинут, повтор — через интервал).
        confirm_delivered(id, ok) — результат отправки: при ok=True
        разовое уходит в fired, при ok=False (сеть легла между
        тиком и отправкой) — задание возвращается в активные."""
        self._load()
        now = now or time.time()
        fired = []
        for job in list(self._jobs.values()):
            if job.get('status') != 'active':
                continue
            if job.get('when', 0) > now:
                continue
            fired.append({'id': job['id'], 'chat': job['chat'],
                          'text': job['text'], 'kind': job['kind'],
                          'type': job['type'],
                          # late_sec (п55 ч.1 п.4): насколько срабатывание
                          # просрочено (демон спал в момент when) — демон
                          # вешает пометку на событие (порог там же)
                          'late_sec': max(
                              0, now - float(job.get('when') or 0))})
            if job['kind'] == 'interval':
                # интервал: перепланирование отnow при тике (пропуск
                # шквала после простоя — одно срабатывание; при сбое
                # отправки не зациклится: when уже сдвинут)
                job['when'] = now + job['interval_sec']
            elif job['kind'] == 'recurring':
                # якорный повтор (п55 ч.1 п.5): следующее срабатывание
                # СТРОГО после now по расписанию (пропущенное не копит
                # шквал — одно срабатывание и прыжок вперёд)
                job['when'] = next_recur_time(job['recur'], now)
            job['pending_delivered'] = False   # ждём confirm от демона
            # статусное изменение — в реестр сразу (per-job upsert:
            # при сбое отправки интервал не зациклится)
            self._store_put(job)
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
        self._store_put(job)

    def _purge_fired(self, now):
        """TTL сработавших и пропущенных разовых: старше
        retention_days — удалить из расписания (skipped — п79.3/п80:
        «пометить пропущенным и всё», чистка как у fired)."""
        if not self.retention_days or self.retention_days <= 0:
            return
        cutoff = now - self.retention_days * 86400
        for jid in list(self._jobs.keys()):
            j = self._jobs[jid]
            if (j.get('status') in ('fired', 'skipped')
                    and j.get('last_fired', 0) < cutoff):
                self._jobs.pop(jid, None)
                self._store_del(jid)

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
    дефолты модуля). Хранилище — реестр runtime.db рядом с конфигом
    (п108.2); легаси schedule.json мигрирует при первом обращении
    (Scheduler._maybe_migrate)."""
    h = cfg.harness if hasattr(cfg, 'harness') else {}

    def _i(key, default):
        v = h.get(key, default) if isinstance(h, dict) else default
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    return Scheduler(
        getattr(cfg, 'runtime', None),
        max_jobs=_i('schedule_max_jobs', DEFAULT_MAX_JOBS),
        min_interval=_i('schedule_min_interval', DEFAULT_MIN_INTERVAL),
        retention_days=_i('schedule_retention_days',
                          DEFAULT_RETENTION_DAYS),
        legacy_path=Path(str(cfg.path)).parent / 'schedule.json')
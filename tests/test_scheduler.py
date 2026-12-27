# -*- coding: utf-8 -*-
"""Юнит-тесты п29 v1 + п54 v2: планировщик заданий (scheduler.py).

Проверяет: парсер расписаний (parse_duration/parse_at: единицы,
мусор, HH:MM сегодня/завтра, дата ДД.ММ.ГГГГ/ГГГГ-ММ-ДД, день
недели); Scheduler (add once/interval, лимиты
max_jobs/min_interval, list/del, tick: сработка разового + fired,
перепланирование интервала, догон просроченного, TTL fired);
персистентность (новый Scheduler видит задания); make_scheduler из
конфига; интеграция с демоном (_schedule_tick отправляет текст в чат,
статус — schedule). п54 v2: тип задания ('text'|'task', обратная
совместимость не нужна), задача для харнеса (событие ПРЯМОЙ put'ом в
очередь чата — занятый ход ждёт конца; фолбэк при выключенном
харнеса), инструмент schedule (админ-гейт, add/del/list), CLI --task,
when_str (человекочитаемая дата срабатывания в квитанциях). п55:
имя задания (add --name / del по имени), in_str и пометка опоздания,
якорный повтор daily/weekdays (--every «ключ ЧЧ:ММ», kind recurring).
п79.3/п80: reschedule (смена kind — как при add; задания в окне
доставки невидимы) и skip (сдвиг на один слот; once — пометка
skipped и TTL-чистка) — планировщик и инструмент. п108.2 (решение
владельца 2026-12-25): хранилище — таблица schedule в реестре
runtime.db (per-job upsert: CLI и демон — писатели одной таблицы);
легаси schedule.json перенесён в реестр на живой машине — код
миграции удалён.

Запуск: python test_scheduler.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd, scheduler as sch_mod
from tg_cli.config import Config
from tg_cli.scheduler import (Scheduler, ScheduleError, ScheduleOpts,
                              parse_at, parse_duration)

TMP = Path(tempfile.gettempdir()) / 'tgcli_scheduler_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


# 1. Парсер длительностей
check('parse_duration: 30m → 1800', parse_duration('30m') == 1800)
check('parse_duration: 2h → 7200', parse_duration('2h') == 7200)
check('parse_duration: 1d → 86400', parse_duration('1d') == 86400)
check('parse_duration: 45s → 45', parse_duration('45s') == 45)
check('parse_duration: 90m — любое целое, не только из примеров',
      parse_duration('90m') == 5400)
check('parse_duration: 150m — любое целое',
      parse_duration('150m') == 9000)
check('parse_duration: регистр не важен', parse_duration('2H') == 7200)
try:
    parse_duration('abc')
    check('parse_duration: мусор — ошибка', False)
except ScheduleError:
    check('parse_duration: мусор — ошибка', True)
try:
    parse_duration('30x')
    check('parse_duration: неверная единица — ошибка', False)
except ScheduleError:
    check('parse_duration: неверная единица — ошибка', True)

# 2. Парсер времени HH:MM
now = time.mktime((2026, 12, 18, 10, 0, 0, 0, 0, -1))   # 10:00
r = parse_at('15:30', now=now)
lt = time.localtime(r)
check('parse_at: будущее время — сегодня',
      lt.tm_hour == 15 and lt.tm_min == 30 and lt.tm_mday == 18)
r = parse_at('09:00', now=now)   # 09:00 уже прошло (сейчас 10:00)
lt = time.localtime(r)
check('parse_at: прошедшее время — завтра',
      lt.tm_hour == 9 and lt.tm_mday == 19)
try:
    parse_at('25:00')
    check('parse_at: неверный час — ошибка', False)
except ScheduleError:
    check('parse_at: неверный час — ошибка', True)
try:
    parse_at('abc')
    check('parse_at: мусор — ошибка', False)
except ScheduleError:
    check('parse_at: мусор — ошибка', True)

# 2b. parse_at: дата и день недели (решение владельца 2026-12-21:
# модель жаловалась, что дату/день недели приходится прикидывать
# в голове). now выше — ПЯТНИЦА 18.12.2026 10:00
r = parse_at('25.12.2026 10:00', now=now)
lt = time.localtime(r)
check('parse_at: дата ДД.ММ.ГГГГ ЧЧ:ММ',
      (lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour,
       lt.tm_min) == (2026, 12, 25, 10, 0))
r = parse_at('2026-12-25 09:30', now=now)
lt = time.localtime(r)
check('parse_at: дата ГГГГ-ММ-ДД ЧЧ:ММ',
      (lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour,
       lt.tm_min) == (2026, 12, 25, 9, 30))
try:
    parse_at('31.02.2026 10:00', now=now)
    check('parse_at: несуществующая дата — ошибка', False)
except ScheduleError:
    check('parse_at: несуществующая дата — ошибка', True)
try:
    parse_at('18.12.2026 09:00', now=now)   # уже прошло (сейчас 10:00)
    check('parse_at: дата в прошлом — ошибка', False)
except ScheduleError:
    check('parse_at: дата в прошлом — ошибка', True)
r = parse_at('понедельник 09:30', now=now)  # пт → ближайший пн
lt = time.localtime(r)
check('parse_at: день недели — ближайшее будущее',
      lt.tm_wday == 0 and lt.tm_mday == 21 and lt.tm_hour == 9)
r = parse_at('пт 12:00', now=now)           # пт, 12:00 не прошло — сегодня
lt = time.localtime(r)
check('parse_at: день недели — сегодня, если не прошло',
      lt.tm_wday == 4 and lt.tm_mday == 18 and lt.tm_hour == 12)
r = parse_at('пт 09:00', now=now)           # 09:00 прошло — неделя
lt = time.localtime(r)
check('parse_at: день недели — прошло → следующая неделя',
      lt.tm_wday == 4 and lt.tm_mday == 25)
try:
    parse_at('сенья 09:30', now=now)
    check('parse_at: неизвестный день недели — ошибка', False)
except ScheduleError:
    check('parse_at: неизвестный день недели — ошибка', True)
try:
    parse_at('пн 25:00', now=now)
    check('parse_at: день недели с неверным временем — ошибка', False)
except ScheduleError:
    check('parse_at: день недели с неверным временем — ошибка', True)
try:
    parse_at('завтра 09:30', now=now)
    check('parse_at: «завтра» — не формат, ошибка', False)
except ScheduleError:
    check('parse_at: «завтра» — не формат, ошибка', True)

# 3. Scheduler: add/list/del
sp = TMP / 'sched.json'
s = Scheduler(sp)
now = time.time()
j1 = s.add('100', 'напоминание тест', 'text',
           sched=ScheduleOpts(when=now + 3600))
check('add once: задание создано', j1['kind'] == 'once'
      and j1['status'] == 'active')
j2 = s.add('100', 'периодика', 'text',
           sched=ScheduleOpts(interval_sec=3600))
check('add interval: задание создано', j2['kind'] == 'interval'
      and j2['interval_sec'] == 3600)
check('list: оба активны, отсортированы по when',
      len(s.list_jobs()) == 2)
try:
    s.add('100', '', 'text', sched=ScheduleOpts(when=now + 60))
    check('add: пустой текст — ошибка', False)
except ScheduleError:
    check('add: пустой текст — ошибка', True)
try:
    s.add('', 'текст', 'text', sched=ScheduleOpts(when=now + 60))
    check('add: пустой чат — ошибка', False)
except ScheduleError:
    check('add: пустой чат — ошибка', True)
try:
    s.add('100', 'текст', 'text')
    check('add: без when/interval — ошибка', False)
except ScheduleError:
    check('add: без when/interval — ошибка', True)
try:
    s.add('100', 'текст', 'text',
          sched=ScheduleOpts(when=now + 60, interval_sec=60))
    check('add: оба when+interval — ошибка', False)
except ScheduleError:
    check('add: оба when+interval — ошибка', True)

# 4. Лимиты
s_min = Scheduler(TMP / 'sched_min.json', min_interval=60)
try:
    s_min.add('100', 'текст', 'text',
              sched=ScheduleOpts(interval_sec=30))
    check('минимум интервала: 30 < 60 — ошибка', False)
except ScheduleError as e:
    check('минимум интервала: 30 < 60 — ошибка', 'минимума' in str(e))
s_max = Scheduler(TMP / 'sched_max.json', max_jobs=2)
s_max.add('100', 'a', 'text',
          sched=ScheduleOpts(when=time.time() + 3600))
s_max.add('100', 'b', 'text',
          sched=ScheduleOpts(when=time.time() + 3600))
try:
    s_max.add('100', 'c', 'text',
              sched=ScheduleOpts(when=time.time() + 3600))
    check('потолок заданий: 3-е при max_jobs=2 — ошибка', False)
except ScheduleError as e:
    check('потолок заданий: 3-е при max_jobs=2 — ошибка',
          'потолок' in str(e))

# 5. del
got = s.delete(j1['id'])
check('del: задание удалено', got is not None and got['id'] == j1['id'])
check('del: список уменьшился', len(s.list_jobs()) == 1)
check('del: чужой id — None', s.delete('nope') is None)

# 6. tick: сработка разового
s_tick = Scheduler(TMP / 'sched_tick.json', retention_days=7)
past = time.time() - 10
j_once = s_tick.add('100', 'разовое', 'text', sched=ScheduleOpts(when=past))
# интервал с when в будущем — НЕ срабатывает сейчас
j_int = s_tick.add('100', 'интервал', 'text', sched=ScheduleOpts(interval_sec=3600))
fired = s_tick.tick()
check('tick: разовое сработало', any(f['id'] == j_once['id']
                                     for f in fired))
check('tick: интервал с when в будущем — не сработал',
      not any(f['id'] == j_int['id'] for f in fired))
# до confirm задание ещё активно (pending — ждём результат отправки)
check('tick: до confirm задание в активных (pending)',
      any(x['id'] == j_once['id'] for x in s_tick.list_jobs()))
s_tick.confirm_delivered(j_once['id'], True)
# разовое ушло в fired
jobs = s_tick.list_jobs()
once_gone = all(j['id'] != j_once['id'] for j in jobs)
check('tick: после confirm разовое — fired (не в активных)', once_gone)
# интервал активен, when не изменился
j_int_now = [j for j in jobs if j['id'] == j_int['id']][0]
check('tick: интервал активен, when в будущем',
      j_int_now['when'] > time.time())

# 7. Догон: интервал после простоя — одно срабатывание, не шквал
s_dog = Scheduler(TMP / 'sched_dog.json')
j = s_dog.add('100', 'периодика', 'text', sched=ScheduleOpts(interval_sec=60))
# «простоял» час: when давно прошёл
s_dog._load()
s_dog._jobs[j['id']]['when'] = time.time() - 3600
s_dog._store_put(s_dog._jobs[j['id']])
fired = s_dog.tick()
check('догон: интервал — одно срабатывание',
      len([f for f in fired if f['id'] == j['id']]) == 1)
j_now = [x for x in s_dog.list_jobs() if x['id'] == j['id']][0]
check('догон: перепланирование отnow при тике (when в будущем)',
      j_now['when'] > time.time())

# 7b. confirm_delivered: ok=True — разовое fired; ok=False — повтор
s_cf = Scheduler(TMP / 'sched_cf.json')
jc = s_cf.add('100', 'разовое', 'text', sched=ScheduleOpts(when=time.time() - 1))
fired = s_cf.tick()
check('confirm: до confirm задание активно (pending)',
      any(x['id'] == jc['id'] for x in s_cf.list_jobs()))
s_cf.confirm_delivered(jc['id'], True)
check('confirm ok=True: разовое → fired (TTL его видит)',
      s_cf.total_jobs() == 1
      and [x for x in s_cf._jobs.values()][0]['status'] == 'fired')
jr = s_cf.add('100', 'разовое2', 'text', sched=ScheduleOpts(when=time.time() - 1))
s_cf.tick()
s_cf.confirm_delivered(jr['id'], False)
check('confirm ok=False: разовое осталось активным (повтор)',
      any(x['id'] == jr['id'] for x in s_cf.list_jobs()))
# повторный тик — задание снова срабатывает (when не менялся)
fired2 = s_cf.tick()
check('confirm ok=False: повторный тик — сработка снова',
      any(f['id'] == jr['id'] for f in fired2))
# интервал при сбое отправки: when сдвинут при тике → повтор
# через интервал, не шквал
ji = s_cf.add('100', 'интервал', 'text', sched=ScheduleOpts(interval_sec=3600))
s_cf.tick()
s_cf.confirm_delivered(ji['id'], False)
jj = [x for x in s_cf.list_jobs() if x['id'] == ji['id']][0]
check('confirm ok=False (интервал): when уже сдвинут — не шквал',
      jj['when'] > time.time())

# 8. TTL fired
s_ttl = Scheduler(TMP / 'sched_ttl.json', retention_days=1)
j = s_ttl.add('100', 'разовое', 'text', sched=ScheduleOpts(when=time.time() - 10))
s_ttl.tick()   # fired (pending)
s_ttl.confirm_delivered(j['id'], True)
# подделываем last_fired старше TTL
s_ttl._load()
s_ttl._jobs[j['id']]['last_fired'] = time.time() - 86400 * 2
s_ttl._store_put(s_ttl._jobs[j['id']])
s_ttl2 = Scheduler(TMP / 'sched_ttl.json', retention_days=1)
s_ttl2._load()
s_ttl2.tick(now=time.time())   # purge при тике
check('TTL: fired старше retention удалён',
      s_ttl2.total_jobs() == 0)

# 9. Персистентность
sp2 = TMP / 'sched_persist.json'
s_a = Scheduler(sp2)
jx = s_a.add('100', 'живёт между store', 'text', sched=ScheduleOpts(when=time.time() + 3600))
s_b = Scheduler(sp2)   # новый store на том же файле
check('персистентность: новый store видит задание',
      any(j['id'] == jx['id'] for j in s_b.list_jobs()))

# 10. Битый файл — пустое расписание, без падения
(TMP / 'sched_bad.db').write_text('{битый', encoding='utf-8')
s_bad = Scheduler(TMP / 'sched_bad.db')
check('битый файл — пустое расписание', s_bad.list_jobs() == [])

# 11. make_scheduler из конфига
p = TMP / 'cfg.json'
p.write_text(json.dumps({'token': 'x', 'owner_id': '777',
                         'harness': {'enabled': True, 'model': 'm',
                                     'schedule_max_jobs': 5}}),
             encoding='utf-8')
cfg = Config(p)
s_cfg = sch_mod.make_scheduler(cfg)
check('make_scheduler: хранилище — runtime.db рядом с конфигом (п108.2)',
      s_cfg.store is not None
      and str(s_cfg.store._path).endswith('runtime.db'))
check('make_scheduler: конфиг schedule_max_jobs',
      s_cfg.max_jobs == 5)
check('make_scheduler: дефолты min_interval/retention',
      s_cfg.min_interval == sch_mod.DEFAULT_MIN_INTERVAL
      and s_cfg.retention_days == sch_mod.DEFAULT_RETENTION_DAYS)

# 12. Интеграция с демоном: _schedule_tick отправляет текст
class FakeAPI:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))
        return {'message_id': 1, 'text': text}

    def send_chat_action(self, chat):
        return True


d = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d)
d.cfg = cfg
d.api = FakeAPI()
d.log = __import__('logging').getLogger('test')
d._store.scheduler = Scheduler(TMP / 'sched_demo.json')
j_demo = d._store.scheduler.add('100', 'привет из планировщика', 'text', sched=ScheduleOpts(when=time.time() - 1))
d._schedule_tick()
check('демон: _schedule_tick отправил текст в чат',
      any('привет из планировщика' in t for _, t in d.api.sent))
check('демон: после confirm — fired (не в активных)',
      len(d._store.scheduler.list_jobs()) == 0)
# ошибка отправки не роняет виток; разовое возвращается в активные
class FailAPI:
    def send_message(self, chat, text, **kw):
        from tg_cli.api import TelegramError
        raise TelegramError('сеть молчит')


d.api = FailAPI()
j_fail = d._store.scheduler.add('100', 'не уйдёт', 'text', sched=ScheduleOpts(when=time.time() - 1))
try:
    d._schedule_tick()
    check('демон: ошибка отправки не роняет виток', True)
except Exception:
    check('демон: ошибка отправки не роняет виток', False)
check('демон: при сбое отправки задание осталось активным',
      any(x['id'] == j_fail['id'] for x in d._store.scheduler.list_jobs()))
# следующий тик — повторная попытка (when не менялся)
d.api = FakeAPI()
d._schedule_tick()
check('демон: после восстановления — доставка на следующем тике',
      any('не уйдёт' in t for _, t in d.api.sent)
      and len(d._store.scheduler.list_jobs()) == 0)

# 13. Статус демона: поле schedule
d2 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d2)
d2.cfg = cfg
d2.api = FakeAPI()
d2.log = __import__('logging').getLogger('test2')
d2.lock = __import__('threading').RLock()
d2._run.started = time.time()
d2._inbox.received = 0
d2._run.mode = 'allow'
d2._guards.strangers = {}
d2._guards.stranger_ok = set()
d2._inbox.inbox = []
d2._inbox.cursor = 0
d2._run.queue = []
d2._counters.fails = 0
d2._counters.last_error = None
d2._inbox.dropped = 0
d2._inbox.harness_dropped = 0
d2._run.filt_allow = None
d2._run.owner_id = None
d2._guards.banned = set()
d2._guards.hacks = {}
d2._guards.spam_drops = {}
d2._ui.interrupt_info = None
d2._core.harness = None
d2._store.scheduler = Scheduler(TMP / 'sched_status.json')
d2._store.scheduler.add('100', 'текст', 'text', sched=ScheduleOpts(when=time.time() + 3600))
st = d2.op_status({})
check('статус: поле schedule с активными',
      st.get('schedule', {}).get('active') == 1)

# 14. CLI-парсер флагов (rsplit по последнему '--'): текст со '--in'
# внутри не съедается; '--in=N' работает
import io
import contextlib
from types import SimpleNamespace
from tg_cli.commands import _agent_schedule, CommandError


def run_cli(args, cfg_path):
    """_agent_schedule с перехватом stdout; возвращает (ок, данные/
    исключение)."""
    from tg_cli.config import Config
    ctx = SimpleNamespace(config=Config(cfg_path))
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            _agent_schedule(ctx, args, None)
        return True, json.loads(buf.getvalue())
    except CommandError as e:
        return False, str(e)


cfg_cli = TMP / 'cfg_cli.json'
cfg_cli.write_text(json.dumps({'token': 'x', 'owner_id': '777',
                               'harness': {'enabled': True, 'model': 'm'}}),
                   encoding='utf-8')
# флаговая пара — в конце хвоста; '--in' как слово внутри текста
# (не последний токен) остаётся текстом — старый цикл его ронял
ok, data = run_cli(['add', '100', 'сказать', '--in', 'про это',
                    '--at', '09:00'], cfg_cli)
check('cli add: внутренний --in — текст, флаг в конце — срабатывает',
      ok and data['job']['text'] == 'сказать --in про это'
      and data['job']['kind'] == 'once')
# форма --in=N
ok, data = run_cli(['add', '100', 'текст', '--every=2h'], cfg_cli)
check('cli add: --every=N форма',
      ok and data['job']['kind'] == 'interval'
      and data['job']['interval_sec'] == 7200)
# нет флага в конце — ошибка использования (не NameError)
ok, msg = run_cli(['add', '100', 'текст'], cfg_cli)
check('cli add: без флага — CommandError', not ok
      and 'ровно один' in msg)
# флаг в середине без пары в конце — '--in текст' становится флаг+значение,
# но голова короче минимума (<chat>+<text>) → ошибка использования
ok, msg = run_cli(['add', '100', '--in', 'текст'], cfg_cli)
check('cli add: --in в середине без пары в конце — CommandError',
      not ok and 'Использование' in msg)
# --at HH:MM
ok, data = run_cli(['add', '100', 'встреча', '--at', '23:59'], cfg_cli)
check('cli add: --at HH:MM', ok and data['job']['kind'] == 'once')
# мусор в значении — ScheduleError → CommandError
ok, msg = run_cli(['add', '100', 'текст', '--in', 'abc'], cfg_cli)
check('cli add: мусор в --in — CommandError', not ok
      and 'формат времени' in msg)

# 15. Удаление через CLI не воскресает (баг слияния при перечитывании,
# найден полными тестами п29, 2026-12-18): демон (A) держит состояние
# в памяти, «CLI» (B) удаляет задание из файла; перечитывание A —
# замена, а не слияние (иначе удалённое задание остаётся в памяти A
# и возвращается в файл при следующем сохранении демона)
path15 = TMP / 'sched_del.json'
A15 = Scheduler(path15)
A15.add('100', 'первое', 'text', sched=ScheduleOpts(when=time.time() - 1))     # сработает тиком
A15.add('100', 'второе', 'text', sched=ScheduleOpts(when=time.time() + 600))
B15 = Scheduler(path15)                            # процесс CLI
job15 = [j for j in B15.list_jobs() if j['text'] == 'второе'][0]
B15.delete(job15['id'])                            # квитанция deleted
check('cli del: файл без удалённого',
      sorted(j['text'] for j in Scheduler(path15).list_jobs())
      == ['первое'])
fired15 = A15.tick()                               # демон перечитал файл
check('tick: сработало только первое',
      len(fired15) == 1 and fired15[0]['text'] == 'первое')
check('память демона: удалённое не воскресло',
      sorted(j['text'] for j in A15.list_jobs()) == ['первое'])
check('файл после тика демона: без воскресшего',
      sorted(j['text'] for j in Scheduler(path15).list_jobs())
      == ['первое'])
# добавление через CLI по-прежнему видно (регрессия перечитывания
# из 109c69d; п78 — детекция по содержимому вместо mtime)
C15 = Scheduler(path15)
C15.add('100', 'третье', 'text', sched=ScheduleOpts(when=time.time() + 900))
check('cli add после del демона: демон видит новое задание',
      any(j['text'] == 'третье' for j in A15.list_jobs()))
# п78: детекция изменений файла — по содержимому, не по mtime (у
# таймстампов Windows конечная гранулярность: две записи в один такт
# часов дают идентичный st_mtime; со старой детекцией это была монета
# ~2–14% на итерацию) — цикл последовательности: воскрешения не
# случается никогда
loop15_bad = 0
for k15 in range(30):
    p15 = TMP / f'sched_loop_{k15}.json'
    a15 = Scheduler(p15)
    a15.add('100', 'первое', 'text', sched=ScheduleOpts(when=time.time() - 1))
    a15.add('100', 'второе', 'text', sched=ScheduleOpts(when=time.time() + 600))
    b15 = Scheduler(p15)
    j15 = [j for j in b15.list_jobs() if j['text'] == 'второе'][0]
    b15.delete(j15['id'])
    a15.tick()
    if sorted(j['text'] for j in a15.list_jobs()) != ['первое']:
        loop15_bad += 1
check('цикл последовательности ×30: без воскрешений (п78)',
      loop15_bad == 0)

# 16. п54 v2: тип задания (type: 'text'|'task'), задача для харнеса —
# событие в очередь чата, инструмент schedule, CLI --task
import queue as queue16
import threading as thr16

# 16a. add: тип обязателен, в записи и в тике; записи без type —
# пропускаются (обратная совместимость не нужна, решение владельца
# 2026-12-21)
s16 = Scheduler(TMP / 'sched_v2.json')
jt16 = s16.add('100', 'проверь чат', 'task', sched=ScheduleOpts(when=time.time() - 1))
check('add task: тип в записи', jt16['type'] == 'task')
fired16 = s16.tick()
check('tick: сработавшее задание несёт type',
      any(f.get('type') == 'task' for f in fired16))
s16.confirm_delivered(jt16['id'], True)
check('confirm task: разовое → fired',
      list(s16._jobs.values())[0]['status'] == 'fired')
try:
    s16.add('100', 'текст', 'remind', sched=ScheduleOpts(when=time.time() + 60))
    check('add: неизвестный тип — ошибка', False)
except ScheduleError:
    check('add: неизвестный тип — ошибка', True)
p16 = TMP / 'sched_notype.json'
p16.write_text(json.dumps({'jobs': [
    {'id': 'x1', 'chat': '100', 'text': 'старое', 'kind': 'once',
     'when': time.time() + 600, 'status': 'active'}]}), encoding='utf-8')
check('загрузка: запись без type пропущена (без обр. совместимости)',
      Scheduler(p16).list_jobs() == [])

# 16b. демон: task → событие ПРЯМОЙ put'ом в очередь харнеса чата:
# занятый ход не прерывается и не драйвится steering'ом (решение
# владельца 2026-12-21, п54 п.5) — ждёт конца хода
d16 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d16)
d16.cfg = SimpleNamespace(send_md=False, harness_steer=True)
d16.log = __import__('logging').getLogger('test16')
d16.lock = thr16.Lock()
d16._store.sent_log = []
d16.api = FakeAPI()
d16._store.scheduler = Scheduler(TMP / 'sched_v2_demo.json')
d16._turn._harness_q = queue16.Queue()
d16._turn._harness_steer = {}
d16._turn._harness_turn_chat = '100'    # модель чата 100 ЗАНЯТА ходом
d16._core.harness = object()            # харнес «включён» (ветка очереди)
j16 = d16._store.scheduler.add('100', 'пришли сводку', 'task', sched=ScheduleOpts(when=time.time() - 1))
d16._schedule_tick()
check('демон task: событие в очереди харнеса',
      d16._turn._harness_q.qsize() == 1)
cid16, drec16 = d16._turn._harness_q.get_nowait()
check('демон task: чат события — чат задания', cid16 == '100')
check('демон task: пометка «[scheduled] Задача: »',
      drec16['text'].startswith(agentd.SCHED_TASK_MARK)
      and 'пришли сводку' in drec16['text'])
check('демон task: админский ход (инструменты нужны)',
      drec16['admin'] is True)
check('демон task: занятый ход не драйвинут steering'
      'ом (п54 п.5)', not d16._turn._harness_steer)
check('демон task: текст НЕ ушёл в чат', not d16.api.sent)
check('демон task: confirm — разовое fired',
      not any(x['id'] == j16['id']
              for x in d16._store.scheduler.list_jobs()))

# 16c. фолбэк (решение 2026-12-21, п54 п.d): харнес выключен —
# текст в чат как напоминание
d16._core.harness = None
j16f = d16._store.scheduler.add('200', 'фолбэк', 'task', sched=ScheduleOpts(when=time.time() - 1))
d16._schedule_tick()
check('демон task: харнес выключен — фолбэк текстом в чат',
      any(c == '200' and agentd.SCHED_TASK_MARK in t
          for c, t in d16.api.sent))
check('демон task: фолбэк — confirm (разовое fired)',
      not any(x['id'] == j16f['id']
              for x in d16._store.scheduler.list_jobs()))

# 16d. инструмент schedule (только админ): add/del/list; chat по
# умолчанию — текущий чат хода (строка, решение 2026-12-21)
d16t = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d16t)
d16t._store.scheduler = Scheduler(TMP / 'sched_tool.json')
d16t._turn_ctx._harness_is_admin = False
d16t._turn_ctx._harness_chat = '321'
try:
    d16t.op_schedule({'action': 'list'})
    check('schedule: не-админ — отказ', False)
except CommandError as e:
    check('schedule: не-админ — отказ', 'администратору' in str(e))
d16t._turn_ctx._harness_is_admin = True
r16 = d16t.op_schedule({'action': 'add', 'text': 'проверь чат',
                        'in': '30m'})
check('schedule add: задача создана (тип task)',
      r16.get('ok') and r16['job']['type'] == 'task')
check('schedule add: chat по умолчанию — текущий чат хода',
      r16['job']['chat'] == '321')
check('schedule add: when_str рядом с when (читаемая дата)',
      r16['job'].get('when_str')
      == sch_mod.format_when(r16['job'].get('when')))
try:
    d16t.op_schedule({'action': 'add', 'text': 'x', 'in': '30m',
                      'every': '1h'})
    check('schedule add: два расписания — отказ', False)
except CommandError:
    check('schedule add: два расписания — отказ', True)
try:
    d16t.op_schedule({'action': 'add', 'in': '30m'})
    check('schedule add: без текста — отказ', False)
except CommandError:
    check('schedule add: без текста — отказ', True)
try:
    d16t.op_schedule({'action': 'add', 'chat': '55',
                      'text': 'без расписания'})
    check('schedule add: без расписания — отказ', False)
except CommandError:
    check('schedule add: без расписания — отказ', True)
rl16 = d16t.op_schedule({'action': 'list'})
check('schedule list: активные', rl16.get('count') == 1
      and rl16['jobs'][0]['type'] == 'task')
check('schedule list: when_str у заданий',
      all(j.get('when_str') for j in rl16['jobs']))
rd16 = d16t.op_schedule({'action': 'del', 'id': r16['job']['id']})
check('schedule del: задание удалено', rd16.get('ok'))
try:
    d16t.op_schedule({'action': 'del', 'id': r16['job']['id']})
    check('schedule del: повтор — не найдено', False)
except CommandError:
    check('schedule del: повтор — не найдено', True)
try:
    d16t.op_schedule({'action': 'oops'})
    check('schedule: неизвестное действие — отказ', False)
except CommandError:
    check('schedule: неизвестное действие — отказ', True)
ra16 = d16t.op_schedule({'action': 'add', 'chat': '55',
                         'text': 'встреча', 'at': '23:59'})
check('schedule add: at HH:MM — явный chat',
      ra16['job']['kind'] == 'once' and ra16['job']['chat'] == '55')
re16 = d16t.op_schedule({'action': 'add', 'chat': '55',
                         'text': 'каждый час', 'every': '1h'})
check('schedule add: every — интервал',
      re16['job']['kind'] == 'interval')
# at с датой (решение владельца 2026-12-21): дата динамическая —
# тест не пруххнет после 25.12
future16 = time.strftime('%d.%m.%Y %H:%M',
                         time.localtime(time.time() + 86400))
rq16 = d16t.op_schedule({'action': 'add', 'chat': '55',
                         'text': 'с датой', 'at': future16})
check('schedule add: at с датой — задание создано',
      rq16.get('ok') and rq16['job']['kind'] == 'once')

# 16e. CLI: --task (позиция не важна), без флага — тип text
ok, data = run_cli(['add', '100', 'проверь чат', '--task', '--in', '30m'],
                   cfg_cli)
check('cli add --task: тип task',
      ok and data['job']['type'] == 'task'
      and data['job']['kind'] == 'once')
ok, data = run_cli(['add', '100', 'задача', '--at', '09:00', '--task'],
                   cfg_cli)
check('cli add --task после флага: тип task',
      ok and data['job']['type'] == 'task')
ok, data = run_cli(['add', '100', 'напоминание', '--every', '1h'],
                   cfg_cli)
check('cli add без --task: тип text',
      ok and data['job']['type'] == 'text')
ok, data = run_cli(['add', '100', 'с датой', '--at', future16],
                   cfg_cli)
check('cli add --at с датой: тип text, задание создано',
      ok and data['job']['type'] == 'text'
      and data['job']['kind'] == 'once')
ok, data = run_cli(['add', '100', 'по дням недели', '--at',
                    'понедельник 09:30'], cfg_cli)
check('cli add --at день недели: тип text',
      ok and data['job']['type'] == 'text')
ok, data = run_cli(['list'], cfg_cli)
check('cli list: type в выдаче',
      ok and data['jobs']
      and all('type' in j for j in data['jobs']))
check('cli list: when_str у заданий',
      ok and data['jobs']
      and all(j.get('when_str') for j in data['jobs']))

# 16f. format_when: человекочитаемая дата (решение владельца
# 2026-12-21) — локальный формат, None/мусор — None
known16 = time.mktime((2026, 12, 21, 15, 30, 0, 0, 0, -1))
check('format_when: 21.12.2026 15:30',
      sch_mod.format_when(known16) == '21.12.2026 15:30')
check('format_when: None — None', sch_mod.format_when(None) is None)
check('format_when: мусор — None', sch_mod.format_when('abc') is None)

# 17. п55 ч.1 (решение владельца 2026-12-21): имена заданий (отмена
# по имени, коллизии запрещены), относительное время in_str в list,
# пометка опоздания срабатывания (демон спал)
import queue as q17
import threading as thr17

# 17a. add с именем: поле в записи; без имени поля нет; list видит
s17 = Scheduler(TMP / 'sched_p55_name.json')
jn17 = s17.add('100', 'привет', 'task', name='привет', sched=ScheduleOpts(when=time.time() + 600))
check('add name: имя в записи', jn17.get('name') == 'привет')
jn217 = s17.add('100', 'без имени', 'task', sched=ScheduleOpts(when=time.time() + 700))
check('add без name: поля name нет', 'name' not in jn217)
check('list: имя у задания',
      any(j.get('name') == 'привет' for j in s17.list_jobs()))
# коллизия имён запрещена: отказ со списком id-кандидатов
try:
    s17.add('100', 'дубль', 'task', name='привет', sched=ScheduleOpts(when=time.time() + 800))
    check('add: коллизия имени — отказ', False)
except ScheduleError as e:
    check('add: коллизия имени — отказ со списком id',
          'уже занято' in str(e) and jn17['id'] in str(e))
# после удаления имя освобождается
s17.delete(jn17['id'])
check('add: имя освобождается после удаления',
      s17.add('100', 'новое', 'task', name='привет', sched=ScheduleOpts(when=time.time() + 900)).get('name') == 'привет')

# 17b. del по имени: единственное совпадение (коллизий среди активных
# не бывает — add их запрещает)
s17b = Scheduler(TMP / 'sched_p55_delname.json')
s17b.add('100', 'задача А', 'task', name='альфа', sched=ScheduleOpts(when=time.time() + 600))
s17b.add('100', 'задача Б', 'task', name='бета', sched=ScheduleOpts(when=time.time() + 700))
jd17 = s17b.delete_by_name('альфа')
check('delete_by_name: удалено по имени',
      jd17 is not None and jd17['text'] == 'задача А')
check('delete_by_name: второе задание целое',
      [j['text'] for j in s17b.list_jobs()] == ['задача Б'])
check('delete_by_name: нет такого имени — None',
      s17b.delete_by_name('гамма') is None)
check('delete_by_name: пустое имя — None',
      s17b.delete_by_name('   ') is None)

# 17c. format_delta / format_late: относительное время + русская
# плюрализация (порог 60 с, округление до целых)
now17 = 1_000_000.0
check('format_delta: через 5 минут',
      sch_mod.format_delta(now17 + 300, now=now17) == 'через 5 минут')
check('format_delta: через 2 часа',
      sch_mod.format_delta(now17 + 7200, now=now17) == 'через 2 часа')
check('format_delta: через 1 час',
      sch_mod.format_delta(now17 + 3600, now=now17) == 'через 1 час')
check('format_delta: через 30 секунд',
      sch_mod.format_delta(now17 + 30, now=now17) == 'через 30 секунд')
check('format_delta: через 2 дня',
      sch_mod.format_delta(now17 + 172800, now=now17) == 'через 2 дня')
check('format_delta: опоздала на 10 минут',
      sch_mod.format_delta(now17 - 600, now=now17)
      == 'опоздала на 10 минут')
check('format_delta: None — None',
      sch_mod.format_delta(None, now=now17) is None)
check('format_late: 2 часа', sch_mod.format_late(7200) == '2 часа')
check('format_late: 30 минут', sch_mod.format_late(1800) == '30 минут')
check('format_late: 1 час', sch_mod.format_late(3600) == '1 час')

# 17d. tick: late_sec у сработавших (порог опоздания — у демона)
s17l = Scheduler(TMP / 'sched_p55_latesec.json')
s17l.add('100', 'просроченная', 'task', sched=ScheduleOpts(when=time.time() - 10800))
fl17 = s17l.tick()
check('tick: late_sec просроченного >= 10800',
      fl17 and fl17[0].get('late_sec', 0) >= 10800)
s17l2 = Scheduler(TMP / 'sched_p55_latesec2.json')
s17l2.add('100', 'вовремя', 'task', sched=ScheduleOpts(when=time.time()))
fl217 = s17l2.tick()
check('tick: late_sec сработавшего вовремя < 120 (джиттер тика)',
      fl217 and fl217[0].get('late_sec', 999) < 120)

# 17e. демон: пометка опоздания в событии-задаче (порог 120 с)
d17 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d17)
d17.cfg = SimpleNamespace(send_md=False, harness_steer=True)
d17.log = __import__('logging').getLogger('test17')
d17.lock = thr17.Lock()
d17._store.sent_log = []
d17.api = FakeAPI()
d17._store.scheduler = Scheduler(TMP / 'sched_p55_late_task.json')
d17._turn._harness_q = q17.Queue()
d17._turn._harness_steer = {}
d17._turn._harness_turn_chat = '100'
d17._core.harness = object()
d17._store.scheduler.add('100', 'старая задача', 'task', sched=ScheduleOpts(when=time.time() - 10800))
d17._schedule_tick()
cid17, drec17 = d17._turn._harness_q.get_nowait()
check('демон task: пометка опоздания (3 часа) в событии',
      'просрочено на 3 часа' in drec17['text'])
# вовремя — пометки нет
d17._store.scheduler.add('100', 'своевременно', 'task', sched=ScheduleOpts(when=time.time()))
d17._schedule_tick()
cid17b, drec17b = d17._turn._harness_q.get_nowait()
check('демон task: вовремя — пометки опоздания нет',
      'просрочено' not in drec17b['text'])

# 17f. демон: пометка опоздания в текстовом напоминании
d17t = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d17t)
d17t.cfg = SimpleNamespace(send_md=False, harness_steer=True)
d17t.log = __import__('logging').getLogger('test17t')
d17t.lock = thr17.Lock()
d17t._store.sent_log = []
d17t.api = FakeAPI()
d17t._store.scheduler = Scheduler(TMP / 'sched_p55_late_text.json')
d17t._core.harness = None
d17t._store.scheduler.add('100', 'старое напоминание', 'text', sched=ScheduleOpts(when=time.time() - 7200))
d17t._schedule_tick()
check('демон text: пометка опоздания (2 часа) в чате',
      any('просрочено на 2 часа' in t for _, t in d17t.api.sent))

# 17g. инструмент schedule: name в add/list, del по имени, in_str в
# квитанции list
d17s = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d17s)
d17s._store.scheduler = Scheduler(TMP / 'sched_p55_tool.json')
d17s._turn_ctx._harness_is_admin = True
d17s._turn_ctx._harness_chat = '321'
r17 = d17s.op_schedule({'action': 'add', 'text': 'проверь',
                        'in': '90m', 'name': 'дефис'})
check('schedule add: имя в квитанции',
      r17.get('ok') and r17['job'].get('name') == 'дефис')
rl17 = d17s.op_schedule({'action': 'list'})
check('schedule list: name и in_str у заданий',
      all(j.get('in_str') for j in rl17['jobs'])
      and any(j.get('name') == 'дефис' for j in rl17['jobs']))
rd17 = d17s.op_schedule({'action': 'del', 'name': 'дефис'})
check('schedule del по имени: удалено', rd17.get('ok'))
check('schedule del по имени: список пуст',
      d17s.op_schedule({'action': 'list'}).get('count') == 0)

# 17h. CLI: --name в add, del --name, in_str/name в list (изолированный
# cfg — свой подкаталог, свой runtime.db)
cfg17dir = TMP / 'p55_cli'
cfg17dir.mkdir(exist_ok=True)
cfg17 = cfg17dir / 'cfg.json'
cfg17.write_text(json.dumps({'token': 'x', 'owner_id': '777',
                             'harness': {'enabled': True,
                                         'model': 'm'}}),
                 encoding='utf-8')
ok, data = run_cli(['add', '100', 'cli задание', '--in', '30m',
                    '--name', 'клай'], cfg17)
check('cli add --name: имя в задании',
      ok and data['job'].get('name') == 'клай')
ok, data = run_cli(['list'], cfg17)
check('cli list: in_str и name у заданий',
      ok and data['jobs']
      and all(j.get('in_str') for j in data['jobs'])
      and any(j.get('name') == 'клай' for j in data['jobs']))
ok, data = run_cli(['del', '--name', 'клай'], cfg17)
check('cli del --name: задание удалено', ok and data.get('deleted'))
ok, data = run_cli(['list'], cfg17)
check('cli del --name: в списке нет',
      ok and not any(j.get('name') == 'клай' for j in data['jobs']))
# del без аргументов и без имени — ошибка использования
ok, msg = run_cli(['del'], cfg17)
check('cli del без аргументов — CommandError',
      not ok and 'Использование' in msg)

# ================================================================= п55 ч.1 п.5
# 18. Якорный повтор (daily/weekdays): парсер, ближайшее срабатывание,
# add/tick, демон, инструмент schedule, CLI. Решение владельца
# 2026-12-21 (пожелания #1523 п.5): ограниченная форма вместо cron.

# 18a. parse_recur: форматы и мусор
check('parse_recur: daily 09:00',
      sch_mod.parse_recur('daily 09:00')
      == {'hour': 9, 'minute': 0, 'days': None})
check('parse_recur: ежедневно 09:30 — русский ключ',
      sch_mod.parse_recur('ежедневно 09:30')
      == {'hour': 9, 'minute': 30, 'days': None})
check('parse_recur: weekdays 08:15',
      sch_mod.parse_recur('weekdays 08:15')
      == {'hour': 8, 'minute': 15, 'days': [0, 1, 2, 3, 4]})
check('parse_recur: будни 08:00 — русский ключ',
      sch_mod.parse_recur('будни 08:00')['days'] == [0, 1, 2, 3, 4])
check('parse_recur: пн 09:30 — день недели',
      sch_mod.parse_recur('пн 09:30')
      == {'hour': 9, 'minute': 30, 'days': [0]})
check('parse_recur: понедельник 09:30 — полное имя',
      sch_mod.parse_recur('понедельник 09:30')['days'] == [0])
check('parse_recur: сб 10:00 — суббота',
      sch_mod.parse_recur('сб 10:00')['days'] == [5])
check('parse_recur: daily 9:05 — час из одной цифры',
      sch_mod.parse_recur('daily 9:05')
      == {'hour': 9, 'minute': 5, 'days': None})
for bad in ('daily', 'daily 25:00', 'foo 09:00',
            'daily 09:00 extra', ''):
    try:
        sch_mod.parse_recur(bad)
        check(f'parse_recur: мусор {bad!r} — ошибка', False)
    except ScheduleError:
        check(f'parse_recur: мусор {bad!r} — ошибка', True)

# 18b. next_recur_time: ближайшее срабатывание СТРОГО после заданного
# момента (опорная среда 23.12.2026 10:00; 21.12.2026 — понедельник)
WED10 = time.mktime((2026, 12, 23, 10, 0, 0, 0, 0, -1))
check('next_recur_time: daily 09:00 после среды 10:00 — четверг 09:00',
      sch_mod.next_recur_time({'hour': 9, 'minute': 0, 'days': None},
                              after=WED10)
      == time.mktime((2026, 12, 24, 9, 0, 0, 0, 0, -1)))
check('next_recur_time: daily 10:00 при now 10:00 — строго после '
      '(завтра)',
      sch_mod.next_recur_time({'hour': 10, 'minute': 0, 'days': None},
                              after=WED10)
      == time.mktime((2026, 12, 24, 10, 0, 0, 0, 0, -1)))
check('next_recur_time: daily 10:01 после 10:00 — сегодня',
      time.localtime(sch_mod.next_recur_time(
          {'hour': 10, 'minute': 1, 'days': None},
          after=WED10)).tm_mday == 23)
lt = time.localtime(sch_mod.next_recur_time(
    {'hour': 9, 'minute': 0, 'days': [0, 1, 2, 3, 4]}, after=WED10))
check('next_recur_time: будни 09:00 после среды 10:00 — четверг',
      lt.tm_mday == 24 and lt.tm_wday == 3)
lt = time.localtime(sch_mod.next_recur_time(
    {'hour': 11, 'minute': 0, 'days': [0, 1, 2, 3, 4]}, after=WED10))
check('next_recur_time: будни 11:00 после среды 10:00 — сегодня',
      lt.tm_mday == 23 and lt.tm_wday == 2)
check('next_recur_time: пн 09:30 после среды — следующий понедельник',
      sch_mod.next_recur_time({'hour': 9, 'minute': 30, 'days': [0]},
                              after=WED10)
      == time.mktime((2026, 12, 28, 9, 30, 0, 0, 0, -1)))
check('next_recur_time: пт 09:30 после среды — пятница этой недели',
      sch_mod.next_recur_time({'hour': 9, 'minute': 30, 'days': [4]},
                              after=WED10)
      == time.mktime((2026, 12, 25, 9, 30, 0, 0, 0, -1)))

# 18c. parse_every: интервал ИЛИ якорный повтор (п155: возврат
# ScheduleOpts вместо kwargs-словаря)
check('parse_every: 30m — интервал (регрессия)',
      sch_mod.parse_every('30m').interval_sec == 1800)
check('parse_every: 2h — интервал',
      sch_mod.parse_every('2h').interval_sec == 7200)
check('parse_every: daily 09:00 — якорный повтор',
      sch_mod.parse_every('daily 09:00').recur
      == {'hour': 9, 'minute': 0, 'days': None})
check('parse_every: будни 09:00 — якорный повтор',
      sch_mod.parse_every('будни 09:00').recur['days']
      == [0, 1, 2, 3, 4])
check('parse_every: пн 09:30 — еженедельно',
      sch_mod.parse_every('пн 09:30').recur['days'] == [0])

# 18d. format_recur: человекочитаемо для квитанций
check('format_recur: ежедневно 09:00',
      sch_mod.format_recur({'hour': 9, 'minute': 0, 'days': None})
      == 'ежедневно 09:00')
check('format_recur: по будням 09:00',
      sch_mod.format_recur(
          {'hour': 9, 'minute': 0, 'days': [0, 1, 2, 3, 4]})
      == 'по будням 09:00')
check('format_recur: понедельник 09:30',
      sch_mod.format_recur({'hour': 9, 'minute': 30, 'days': [0]})
      == 'понедельник 09:30')
check('format_recur: список дней — через запятую',
      sch_mod.format_recur({'hour': 10, 'minute': 0, 'days': [0, 4]})
      == 'понедельник, пятница 10:00')
check('format_recur: None/мусор — None',
      sch_mod.format_recur(None) is None
      and sch_mod.format_recur('мусор') is None)

# 18e. Scheduler.add: kind recurring, валидация recur
s_r = Scheduler(TMP / 'sched_recur.json')
job = s_r.add('100', 'якорь', 'text', sched=ScheduleOpts(recur={'hour': 9, 'minute': 0, 'days': None}, now=WED10))
check('add recur: kind recurring', job['kind'] == 'recurring')
check('add recur: первое срабатывание — четверг 09:00',
      job['when'] == time.mktime((2026, 12, 24, 9, 0, 0, 0, 0, -1)))
for bad_sched, bad_name in (
        (ScheduleOpts(recur={'hour': 25, 'minute': 0}, now=WED10),
         'час 25'),
        (ScheduleOpts(recur={'hour': 9, 'minute': 0, 'days': [7]},
                      now=WED10), 'день 7'),
        (ScheduleOpts(recur={'hour': 9}, now=WED10), 'без minute'),
        (ScheduleOpts(recur='мусор', now=WED10), 'не словарь'),
        (ScheduleOpts(when=WED10 + 60,
                      recur={'hour': 9, 'minute': 0}, now=WED10),
         'два расписания')):
    try:
        s_r.add('100', 'тест', 'text', sched=bad_sched)
        check(f'add recur: {bad_name} — ошибка', False)
    except ScheduleError:
        check(f'add recur: {bad_name} — ошибка', True)

# 18f. tick: recurring перепланирует ОТ РАСПИСАНИЯ (якорь, не now);
# догон — одно срабатывание без шквала
s_t = Scheduler(TMP / 'sched_recur_tick.json')
job = s_t.add('100', 'ежедневно 09:00', 'text', sched=ScheduleOpts(recur={'hour': 9, 'minute': 0, 'days': None}, now=time.mktime((2026, 12, 28, 8, 0, 0, 0, 0, -1))))
jid = job['id']
check('add recur: when — понедельник 09:00 (в тот же день)',
      job['when'] == time.mktime((2026, 12, 28, 9, 0, 0, 0, 0, -1)))
# демон спал: тик в среду 30.12 10:00, when — понедельник 09:00 (просрочен)
fired = s_t.tick(now=time.mktime((2026, 12, 30, 10, 0, 0, 0, 0, -1)))
check('tick recurring: сработало одно', len(fired) == 1
      and fired[0]['id'] == jid)
check('tick recurring: late_sec записан', fired[0]['late_sec'] > 0)
check('tick recurring: следующее — четверг 09:00 (якорь, не now+24ч)',
      s_t._jobs[jid]['when']
      == time.mktime((2026, 12, 31, 9, 0, 0, 0, 0, -1)))
s_t.confirm_delivered(jid, True)
check('tick recurring: confirm ok — остаётся активным (не once)',
      s_t._jobs[jid]['status'] == 'active')
# будни: просроченная пятница 09:00, тик в понедельник 10:00 → вторник
s_w = Scheduler(TMP / 'sched_recur_week.json')
job = s_w.add('100', 'будни', 'text', sched=ScheduleOpts(recur={'hour': 9, 'minute': 0, 'days': [0, 1, 2, 3, 4]}, now=time.mktime((2026, 12, 25, 8, 0, 0, 0, 0, -1))))
jidw = job['id']
fired = s_w.tick(now=time.mktime((2026, 12, 28, 10, 0, 0, 0, 0, -1)))
check('tick будни: догон — одно срабатывание', len(fired) == 1)
check('tick будни: следующее — вторник 09:00 (выходные пропущены)',
      s_w._jobs[jidw]['when']
      == time.mktime((2026, 12, 29, 9, 0, 0, 0, 0, -1)))
# персистентность: recur переживает JSON round-trip
s_t2 = Scheduler(TMP / 'sched_recur_tick.json')
jobs2 = s_t2.list_jobs()
check('recurring: новый Scheduler видит задание с целым recur',
      len(jobs2) == 1 and jobs2[0]['kind'] == 'recurring'
      and jobs2[0].get('recur')
      == {'hour': 9, 'minute': 0, 'days': None})

# 18g. демон: recurring-задача срабатывает через _schedule_tick
# (событие в очередь харнеса + пометка опоздания)
import queue as q18
import threading as thr18
d18 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d18)
d18.cfg = SimpleNamespace(send_md=False, harness_steer=True)
d18.log = __import__('logging').getLogger('test18')
d18.lock = thr18.Lock()
d18._store.sent_log = []
d18.api = FakeAPI()
d18._store.scheduler = Scheduler(TMP / 'sched_recur_daemon.json')
d18._turn._harness_q = q18.Queue()
d18._turn._harness_steer = {}
d18._turn._harness_turn_chat = '100'
d18._core.harness = object()
j18 = d18._store.scheduler.add('100', 'якорная задача', 'task', sched=ScheduleOpts(recur={'hour': 9, 'minute': 0, 'days': None}, now=time.time()))
d18._store.scheduler._jobs[j18['id']]['when'] = time.time() - 10800  # 3 ч назад
d18._store.scheduler._store_put(d18._store.scheduler._jobs[j18['id']])
d18._schedule_tick()
cid18, drec18 = d18._turn._harness_q.get_nowait()
check('демон recurring task: событие в очереди харнеса',
      'якорная задача' in drec18['text'])
check('демон recurring task: пометка опоздания (3 часа)',
      'просрочено на 3 часа' in drec18['text'])

# 18h. инструмент schedule: every — якорный повтор, recur_str в квитанции
d18s = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d18s)
d18s._store.scheduler = Scheduler(TMP / 'sched_recur_tool.json')
d18s._turn_ctx._harness_is_admin = True
d18s._turn_ctx._harness_chat = '321'
r18 = d18s.op_schedule({'action': 'add', 'text': 'повтор',
                        'every': 'daily 09:00'})
check('инструмент add every daily: kind recurring + recur_str',
      r18.get('ok') and r18['job']['kind'] == 'recurring'
      and r18['job']['recur_str'] == 'ежедневно 09:00')
rl18 = d18s.op_schedule({'action': 'list'})
check('инструмент list: recur_str у задания',
      any(j.get('recur_str') == 'ежедневно 09:00' for j in rl18['jobs']))
rd18 = d18s.op_schedule({'action': 'del', 'id': r18['job']['id']})
check('инструмент del: удалено', rd18.get('ok'))

# 18i. CLI: --every «daily 09:00» / «будни 09:00» + регрессия интервала
# (cfg17 — изолированный из секции 17h)
ok, data = run_cli(['add', '100', 'cli якорь', '--every', 'daily 09:00',
                    '--name', 'якорь'], cfg17)
check('cli add --every daily: kind recurring',
      ok and data['job']['kind'] == 'recurring'
      and data['job']['recur'] == {'hour': 9, 'minute': 0, 'days': None})
ok, data = run_cli(['add', '100', 'cli будни', '--every', 'будни 09:00'],
                   cfg17)
check('cli add --every будни: days пн–пт',
      ok and data['job']['recur']['days'] == [0, 1, 2, 3, 4])
ok, data = run_cli(['add', '100', 'cli интервал', '--every', '30m'],
                   cfg17)
check('cli add --every 30m: интервал (регрессия)',
      ok and data['job']['kind'] == 'interval'
      and data['job']['interval_sec'] == 1800)
ok, data = run_cli(['add', '100', 'текст', '--every=daily 09:00'], cfg17)
check('cli add --every=daily 09:00: форма с равно',
      ok and data['job']['kind'] == 'recurring')
ok, data = run_cli(['list'], cfg17)
check('cli list: recur_str у заданий',
      ok and any(j.get('recur_str') == 'ежедневно 09:00'
                 for j in data['jobs'])
      and any(j.get('recur_str') == 'по будням 09:00'
              for j in data['jobs']))
ok, data = run_cli(['del', '--name', 'якорь'], cfg17)
check('cli del --name якорь: удалено', ok and data.get('deleted'))
# мусор в --every — ошибка с форматом
ok, msg = run_cli(['add', '100', 'текст', '--every', 'мусор'], cfg17)
check('cli add --every мусор — CommandError',
      not ok and 'формат времени' in msg)
ok, msg = run_cli(['add', '100', 'текст', '--every', 'daily 25:00'], cfg17)
check('cli add --every daily 25:00 — CommandError',
      not ok and 'время' in msg)

# 19. п79.3/п80: правка на лету — reschedule/skip (решения
# владельца 2026-12-25: смена kind — как при add (новое расписание
# определяет поведение полностью, старые поля стираются); skip —
# сдвиг на один слот (interval — от старого when, recurring —
# следующий слот по расписанию, once — пометка skipped); задания в
# окне доставки (pending_delivered) и неактивные не видятся;
# подтверждение владельцем — гейт (секция 23c
# test_harness_send_approval.py))
t19 = time.mktime((2026, 12, 25, 8, 0, 0, 0, 0, -1))
s19 = Scheduler(TMP / 'sched_resched.json')
j19 = s19.add('100', 'правь меня', 'task', name='фикс19', sched=ScheduleOpts(when=t19 + 3600))
# 19a. смена kind: once → interval (старый when заменён)
r19 = s19.reschedule(j19['id'], sched=ScheduleOpts(interval_sec=1800, now=t19))
check('reschedule once→interval: kind и interval_sec',
      r19['kind'] == 'interval' and r19['interval_sec'] == 1800)
check('reschedule: первое срабатывание — now + интервал',
      r19['when'] == t19 + 1800)
check('reschedule: created/name/text/chat/type сохранены',
      r19['created'] == j19['created']
      and r19.get('name') == 'фикс19' and r19['text'] == 'правь меня'
      and r19['chat'] == '100' and r19['type'] == 'task')
# 19b. interval → recurring: interval_sec стёрт, when — по расписанию
r19b = s19.reschedule(name='фикс19', sched=ScheduleOpts(recur={'hour': 9, 'minute': 0, 'days': None}, now=t19))
check('reschedule interval→recurring: recur задан, interval_sec стёрт',
      r19b['kind'] == 'recurring' and 'interval_sec' not in r19b
      and r19b['when']
      == time.mktime((2026, 12, 25, 9, 0, 0, 0, 0, -1)))
# 19c. recurring → once: recur стёрт
r19c = s19.reschedule(j19['id'], sched=ScheduleOpts(when=t19 + 600))
check('reschedule recurring→once: when задан, recur стёрт',
      r19c['kind'] == 'once' and 'recur' not in r19c
      and r19c['when'] == t19 + 600)
# 19d. last_fired сохраняется, status — active
s19._jobs[j19['id']]['last_fired'] = t19 - 100
s19._store_put(s19._jobs[j19['id']])
r19d = s19.reschedule(j19['id'], sched=ScheduleOpts(when=t19 + 900, now=t19))
check('reschedule: last_fired сохранён, status active',
      r19d.get('last_fired') == t19 - 100
      and r19d['status'] == 'active')
# 19e. валидация расписания — та же, что у add
for nm, sched in (('два расписания', ScheduleOpts(when=t19 + 60,
                                    interval_sec=600, now=t19)),
                  ('интервал ниже минимума',
                   ScheduleOpts(interval_sec=10, now=t19)),
                  ('мусор recur',
                   ScheduleOpts(recur={'hour': 25, 'minute': 0}, now=t19))):
    try:
        s19.reschedule(j19['id'], sched=sched)
        check(f'reschedule: {nm} — ошибка', False)
    except ScheduleError:
        check(f'reschedule: {nm} — ошибка', True)
# 19f. не найдено — id и имя
try:
    s19.reschedule('nosuchid', sched=ScheduleOpts(when=t19 + 60))
    check('reschedule: неведомый id — ошибка', False)
except ScheduleError as e:
    check('reschedule: неведомый id — ошибка', 'не найдено' in str(e))
try:
    s19.skip(name='nosuch')
    check('skip: неведомое имя — ошибка', False)
except ScheduleError as e:
    check('skip: неведомое имя — ошибка', 'не найдено' in str(e))
# 19g. skip interval: слот от старого when (не от now); просрочка —
# не специально (тих сработает с пометкой на следующем тике)
s19g = Scheduler(TMP / 'sched_skip.json')
jg = s19g.add('100', 'интервал', 'task', sched=ScheduleOpts(interval_sec=1800, now=t19))
wg = jg['when']    # t19 + 1800
skg = s19g.skip(jg['id'], now=t19 + 60)
check('skip interval: when + интервал (слот от старого when, не now)',
      skg['when'] == wg + 1800 and skg['status'] == 'active')
jg2 = s19g.add('100', 'просроченный', 'task', sched=ScheduleOpts(interval_sec=600, now=t19 - 7200))    # when = t19 - 6600 — в прошлом
skg2 = s19g.skip(jg2['id'], now=t19)
check('skip просроченного: слот вперёд, задание всё ещё активно',
      skg2['when'] == t19 - 6000 and skg2['status'] == 'active')
# 19h. skip recurring: следующий слот по расписанию (строго после when)
s19h = Scheduler(TMP / 'sched_skip_recur.json')
jh = s19h.add('100', 'якорь', 'task', sched=ScheduleOpts(recur={'hour': 9, 'minute': 0, 'days': None}, now=t19))
skh = s19h.skip(jh['id'], now=t19 + 60)
check('skip recurring: следующий слот расписания (строго после when)',
      skh['when'] == time.mktime((2026, 12, 26, 9, 0, 0, 0, 0, -1)))
# 19i. skip once: пометка skipped + last_fired; тик не срабатывает;
# TTL-чистка как у fired
s19i = Scheduler(TMP / 'sched_skip_once.json', retention_days=1)
ji = s19i.add('100', 'разовое', 'task', sched=ScheduleOpts(when=time.time() + 3600))
ski = s19i.skip(ji['id'])
check('skip once: status skipped + last_fired поставлен',
      ski['status'] == 'skipped' and ski.get('last_fired'))
fired_i = s19i.tick(now=time.time() + 7200)
check('skip once: тик не срабатывает',
      not any(f['id'] == ji['id'] for f in fired_i))
s19i._jobs[ji['id']]['last_fired'] = time.time() - 2 * 86400
s19i._store_put(s19i._jobs[ji['id']])
s19i.tick(now=time.time())
check('skip once: TTL-чистка как у fired',
      ji['id'] not in s19i._jobs)
# 19j. окно доставки и неактивные — не видятся; confirm не мешает
s19j = Scheduler(TMP / 'sched_pending.json')
jp = s19j.add('100', 'доставка', 'task', sched=ScheduleOpts(when=time.time() - 10))
s19j.tick()
check('pending: после тика задание в окне доставки',
      'pending_delivered' in s19j._jobs[jp['id']])
try:
    s19j.reschedule(jp['id'], sched=ScheduleOpts(interval_sec=600))
    check('reschedule: задание в окне доставки — невидимо', False)
except ScheduleError as e:
    check('reschedule: задание в окне доставки — невидимо',
          'не найдено' in str(e))
try:
    s19j.skip(jp['id'])
    check('skip: задание в окне доставки — невидимо', False)
except ScheduleError as e:
    check('skip: задание в окне доставки — невидимо',
          'не найдено' in str(e))
s19j.confirm_delivered(jp['id'], True)
check('pending: confirm_delivered не затронут (fired)',
      s19j._jobs[jp['id']].get('status') == 'fired')
try:
    s19j.skip(jp['id'])
    check('skip: fired-задание — невидимо', False)
except ScheduleError as e:
    check('skip: fired-задание — невидимо', 'не найдено' in str(e))
# 19k. инструмент schedule: ветки reschedule/skip (op_schedule)
d19 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
agentd._init_state(d19)
d19._store.scheduler = Scheduler(TMP / 'sched_tool19.json')
d19._turn_ctx._harness_is_admin = True
d19._turn_ctx._harness_chat = '321'
a19 = d19.op_schedule({'action': 'add', 'text': 'правка',
                       'in': '2h', 'name': 'тул19'})
jid19 = a19['job']['id']
r19op = d19.op_schedule({'action': 'reschedule', 'id': jid19,
                         'every': '30m'})
check('инструмент reschedule: interval + when_str в квитанции',
      r19op.get('ok') and r19op['job']['kind'] == 'interval'
      and r19op['job']['interval_sec'] == 1800
      and r19op['job'].get('when_str'))
sk19op = d19.op_schedule({'action': 'skip', 'name': 'тул19'})
check('инструмент skip по имени: when сдвинут на слот',
      sk19op.get('ok')
      and sk19op['job']['when'] == r19op['job']['when'] + 1800)
a19b = d19.op_schedule({'action': 'add', 'text': 'разовое',
                        'in': '1h'})
sk19b = d19.op_schedule({'action': 'skip', 'id': a19b['job']['id']})
check('инструмент skip once: status skipped в квитанции',
      sk19b.get('ok') and sk19b['job']['status'] == 'skipped')
# ошибки: не-админ / нет id и имени / мусор / не найдено
d19._turn_ctx._harness_is_admin = False
try:
    d19.op_schedule({'action': 'skip', 'id': jid19})
    check('инструмент skip: не-админ — отказ', False)
except CommandError as e:
    check('инструмент skip: не-админ — отказ', 'администратору' in str(e))
d19._turn_ctx._harness_is_admin = True
try:
    d19.op_schedule({'action': 'reschedule', 'every': '30m'})
    check('инструмент reschedule: нет id/имени — отказ', False)
except CommandError as e:
    check('инструмент reschedule: нет id/имени — отказ',
          'id' in str(e) and 'имя' in str(e))
try:
    d19.op_schedule({'action': 'reschedule', 'id': jid19,
                     'in': 'мусор'})
    check('инструмент reschedule: мусор в расписании — отказ', False)
except CommandError as e:
    check('инструмент reschedule: мусор в расписании — отказ',
          'формат' in str(e))
try:
    d19.op_schedule({'action': 'skip', 'id': 'zzz19'})
    check('инструмент skip: неведомый id — «не найдено»', False)
except CommandError as e:
    check('инструмент skip: неведомый id — «не найдено»',
          'не найдено' in str(e))

# 20. п108.2: два писателя одной таблицы (per-job upsert: CLI и
# демон не перезаписывают друг друга). Легаси schedule.json уже
# перенесено в реестр на живой машине — код миграции удалён
# (решение владельца 2026-12-25)
db20 = TMP / 'sched_rt20.db'
s_cli20 = Scheduler(db20)
s_dmn20 = Scheduler(db20)
jc20 = s_cli20.add('123', 'из CLI', 'text', name='cli20', sched=ScheduleOpts(when=time.time() + 3600))
s_dmn20.add('456', 'из демона', 'text', name='dmn20', sched=ScheduleOpts(when=time.time() + 7200))
names20 = {j.get('name') for j in s_dmn20.list_jobs()}
check('два писателя: CLI и демон видят задания друг друга',
      {'cli20', 'dmn20'} <= names20)
s_cli20.delete(jc20['id'])
names20 = {j.get('name') for j in s_dmn20.list_jobs()}
check('два писателя: удаление через CLI видит демон',
      'cli20' not in names20 and 'dmn20' in names20)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
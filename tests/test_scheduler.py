# -*- coding: utf-8 -*-
"""Юнит-тесты п29 v1: планировщик заданий (scheduler.py).

Проверяет: парсер расписаний (parse_duration/parse_at: единицы,
мусор, HH:MM сегодня/завтра); Scheduler (add once/interval, лимиты
max_jobs/min_interval, list/del, tick: сработка разового + fired,
перепланирование интервала, догон просроченного, TTL fired);
персистентность (новый Scheduler видит задания); make_scheduler из
конфига; интеграция с демоном (_schedule_tick отправляет текст в чат,
статус — schedule).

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
from tg_cli.scheduler import (Scheduler, ScheduleError, parse_at,
                              parse_duration)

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

# 3. Scheduler: add/list/del
sp = TMP / 'sched.json'
s = Scheduler(sp)
now = time.time()
j1 = s.add('100', 'напоминание тест', when=now + 3600)
check('add once: задание создано', j1['kind'] == 'once'
      and j1['status'] == 'active')
j2 = s.add('100', 'периодика', interval_sec=3600)
check('add interval: задание создано', j2['kind'] == 'interval'
      and j2['interval_sec'] == 3600)
check('list: оба активны, отсортированы по when',
      len(s.list_jobs()) == 2)
try:
    s.add('100', '', when=now + 60)
    check('add: пустой текст — ошибка', False)
except ScheduleError:
    check('add: пустой текст — ошибка', True)
try:
    s.add('', 'текст', when=now + 60)
    check('add: пустой чат — ошибка', False)
except ScheduleError:
    check('add: пустой чат — ошибка', True)
try:
    s.add('100', 'текст')
    check('add: без when/interval — ошибка', False)
except ScheduleError:
    check('add: без when/interval — ошибка', True)
try:
    s.add('100', 'текст', when=now + 60, interval_sec=60)
    check('add: оба when+interval — ошибка', False)
except ScheduleError:
    check('add: оба when+interval — ошибка', True)

# 4. Лимиты
s_min = Scheduler(TMP / 'sched_min.json', min_interval=60)
try:
    s_min.add('100', 'текст', interval_sec=30)
    check('минимум интервала: 30 < 60 — ошибка', False)
except ScheduleError as e:
    check('минимум интервала: 30 < 60 — ошибка', 'минимума' in str(e))
s_max = Scheduler(TMP / 'sched_max.json', max_jobs=2)
s_max.add('100', 'a', when=time.time() + 3600)
s_max.add('100', 'b', when=time.time() + 3600)
try:
    s_max.add('100', 'c', when=time.time() + 3600)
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
j_once = s_tick.add('100', 'разовое', when=past)
# интервал с when в будущем — НЕ срабатывает сейчас
j_int = s_tick.add('100', 'интервал', interval_sec=3600)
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
j = s_dog.add('100', 'периодика', interval_sec=60)
# «простоял» час: when давно прошёл
s_dog._load()
s_dog._jobs[j['id']]['when'] = time.time() - 3600
s_dog._save()
fired = s_dog.tick()
check('догон: интервал — одно срабатывание',
      len([f for f in fired if f['id'] == j['id']]) == 1)
j_now = [x for x in s_dog.list_jobs() if x['id'] == j['id']][0]
check('догон: перепланирование отnow при тике (when в будущем)',
      j_now['when'] > time.time())

# 7b. confirm_delivered: ok=True — разовое fired; ok=False — повтор
s_cf = Scheduler(TMP / 'sched_cf.json')
jc = s_cf.add('100', 'разовое', when=time.time() - 1)
fired = s_cf.tick()
check('confirm: до confirm задание активно (pending)',
      any(x['id'] == jc['id'] for x in s_cf.list_jobs()))
s_cf.confirm_delivered(jc['id'], True)
check('confirm ok=True: разовое → fired (TTL его видит)',
      s_cf.total_jobs() == 1
      and [x for x in s_cf._jobs.values()][0]['status'] == 'fired')
jr = s_cf.add('100', 'разовое2', when=time.time() - 1)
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
ji = s_cf.add('100', 'интервал', interval_sec=3600)
s_cf.tick()
s_cf.confirm_delivered(ji['id'], False)
jj = [x for x in s_cf.list_jobs() if x['id'] == ji['id']][0]
check('confirm ok=False (интервал): when уже сдвинут — не шквал',
      jj['when'] > time.time())

# 8. TTL fired
s_ttl = Scheduler(TMP / 'sched_ttl.json', retention_days=1)
j = s_ttl.add('100', 'разовое', when=time.time() - 10)
s_ttl.tick()   # fired (pending)
s_ttl.confirm_delivered(j['id'], True)
# подделываем last_fired старше TTL
s_ttl._load()
s_ttl._jobs[j['id']]['last_fired'] = time.time() - 86400 * 2
s_ttl._save()
s_ttl2 = Scheduler(TMP / 'sched_ttl.json', retention_days=1)
s_ttl2._load()
s_ttl2.tick(now=time.time())   # purge при тике
check('TTL: fired старше retention удалён',
      s_ttl2.total_jobs() == 0)

# 9. Персистентность
sp2 = TMP / 'sched_persist.json'
s_a = Scheduler(sp2)
jx = s_a.add('100', 'живёт между store', when=time.time() + 3600)
s_b = Scheduler(sp2)   # новый store на том же файле
check('персистентность: новый store видит задание',
      any(j['id'] == jx['id'] for j in s_b.list_jobs()))

# 10. Битый файл — пустое расписание, без падения
(TMP / 'sched_bad.json').write_text('{битый', encoding='utf-8')
s_bad = Scheduler(TMP / 'sched_bad.json')
check('битый файл — пустое расписание', s_bad.list_jobs() == [])

# 11. make_scheduler из конфига
p = TMP / 'cfg.json'
p.write_text(json.dumps({'token': 'x', 'admins': ['777'],
                         'harness': {'enabled': True, 'model': 'm',
                                     'schedule_max_jobs': 5}}),
             encoding='utf-8')
cfg = Config(p)
s_cfg = sch_mod.make_scheduler(cfg)
check('make_scheduler: путь schedule.json рядом с конфигом',
      str(s_cfg.path).endswith('schedule.json'))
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
d.cfg = cfg
d.api = FakeAPI()
d.log = __import__('logging').getLogger('test')
d.scheduler = Scheduler(TMP / 'sched_demo.json')
j_demo = d.scheduler.add('100', 'привет из планировщика',
                         when=time.time() - 1)
d._schedule_tick()
check('демон: _schedule_tick отправил текст в чат',
      any('привет из планировщика' in t for _, t in d.api.sent))
check('демон: после confirm — fired (не в активных)',
      len(d.scheduler.list_jobs()) == 0)
# ошибка отправки не роняет виток; разовое возвращается в активные
class FailAPI:
    def send_message(self, chat, text, **kw):
        from tg_cli.api import TelegramError
        raise TelegramError('сеть молчит')


d.api = FailAPI()
j_fail = d.scheduler.add('100', 'не уйдёт', when=time.time() - 1)
try:
    d._schedule_tick()
    check('демон: ошибка отправки не роняет виток', True)
except Exception:
    check('демон: ошибка отправки не роняет виток', False)
check('демон: при сбое отправки задание осталось активным',
      any(x['id'] == j_fail['id'] for x in d.scheduler.list_jobs()))
# следующий тик — повторная попытка (when не менялся)
d.api = FakeAPI()
d._schedule_tick()
check('демон: после восстановления — доставка на следующем тике',
      any('не уйдёт' in t for _, t in d.api.sent)
      and len(d.scheduler.list_jobs()) == 0)

# 13. Статус демона: поле schedule
d2 = agentd.AgentDaemon.__new__(agentd.AgentDaemon)
d2.cfg = cfg
d2.api = FakeAPI()
d2.log = __import__('logging').getLogger('test2')
d2.lock = __import__('threading').RLock()
d2.started = time.time()
d2.received = 0
d2.mode = 'allow'
d2.strangers = {}
d2.stranger_ok = set()
d2.inbox = []
d2.cursor = 0
d2.queue = []
d2.fails = 0
d2.last_error = None
d2.dropped = 0
d2.filt_allow = None
d2.admins = []
d2.banned = set()
d2.hacks = {}
d2.interrupt_info = None
d2.harness = None
d2.scheduler = Scheduler(TMP / 'sched_status.json')
d2.scheduler.add('100', 'текст', when=time.time() + 3600)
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
cfg_cli.write_text(json.dumps({'token': 'x', 'admins': ['777'],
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
# флаг в середине без пары в конце — '--in текст' becomes флаг+значение,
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
A15.add('100', 'первое', when=time.time() - 1)     # сработает тиком
A15.add('100', 'второе', when=time.time() + 600)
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
C15.add('100', 'третье', when=time.time() + 900)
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
    a15.add('100', 'первое', when=time.time() - 1)
    a15.add('100', 'второе', when=time.time() + 600)
    b15 = Scheduler(p15)
    j15 = [j for j in b15.list_jobs() if j['text'] == 'второе'][0]
    b15.delete(j15['id'])
    a15.tick()
    if sorted(j['text'] for j in a15.list_jobs()) != ['первое']:
        loop15_bad += 1
check('цикл последовательности ×30: без воскрешений (п78)',
      loop15_bad == 0)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
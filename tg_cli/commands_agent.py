"""Команды agent-режима (п152, C0302: дословный перенос из
commands.py): флаг/белый список, schedule, poll/wait/ask, serve/
status/tail/download/stop/restart/chats — тонкие сокет-клиенты
демона. Слой: common. Ре-экспорт — commands.py (фасад).
"""

import os
import time

from .commands_common import (CommandError, _agent_out, _chat_id_arg,
                              _int_arg, _pop_flag, _pop_opt)
from .logging_setup import get_logger as _get_log
from .secrets_store import SecretError

def _agent_flag(ctx, args, ui):
    """agent flag <author_id> [причина]: регистрация попытки промпт-хака.

    Судья — LLM (клиент семантику не понимает): команда регистрирует
    зафиксированную попытку, а счётчики и бан ведёт демон (решение
    владельца, 2026-12-17): счётчики и бан живут В ПАМЯТИ демона и
    сбрасываются при перезапуске; «бан до перезапуска клиента».
    Связь CLI → демон — сокет (модуль agentd). Бан при ПРЕВЫШЕНИИ
    порога (count > hack_ban_threshold, по умолчанию 3; ≤0 — бан
    выключен). Админов не флагую: у них нет права на хак.
    """
    if not args or not args[0].lstrip('-').isdigit():
        raise CommandError('Использование: agent flag <author_id> '
                           '[причина] (см. help agent)')
    author = args[0].strip()
    reason = ' '.join(args[1:]).strip() or None
    if author == ctx.config.owner_id:
        raise CommandError(f'{author} — владелец: флаг не ставится')
    from . import agentd
    resp = agentd.client_call(ctx.config, 'flag',
                              {'author': author, 'reason': reason})
    _agent_out({'ok': True, 'flagged': resp.get('flagged', author),
                'reason': resp.get('reason')})


def _agent_allow_stranger(ctx, args, ui):
    """agent allow-stranger <author_id>: разрешить незнакомцу писать.

    Незнакомец — автор, чьё сообщение отбросил белый список (в inbox не
    попадает; автор один раз запомнен в списке незнакомцев — в памяти
    демона). Команда разрешает автору писать до конца сессии — как будто
    он в белом списке. Судья — LLM (клиент семантику не понимает):
    разрешение живёт В ПАМЯТИ демона и сбрасывается при перезапуске.
    Связь CLI → демон — сокет (модуль agentd). Бан сильнее разрешения:
    забаненного автора allow-stranger не спасает.
    """
    if not args or not args[0].lstrip('-').isdigit():
        raise CommandError('Использование: agent allow-stranger '
                           '<author_id> (см. help agent)')
    author = args[0].strip()
    from . import agentd
    agentd.client_call(ctx.config, 'allow_stranger',
                       {'author': author})
    _agent_out({'ok': True, 'allowed': author})


def _agent_whitelist(ctx, args, ui, action):
    """agent whitelist-add|whitelist-del <author_id>: белый список на
    лету (PROPOSALS.md п19, решение владельца 2026-12-18).

    add: пишет ID в agent_allow конфига (персистентно) И добавляет в
    filt_allow в памяти демона (сокет-оп whitelist) — работает сразу,
    без рестарта. del: удаляет из обоих. Если демон не запущен —
    только конфиг (перечитывания конфига на лету нет: фильтр демона —
    как есть). Идентификаторы — пользователи (авторы), не чаты."""
    # п55.1 (ловушка): test_whitelist патчит commands._agent_out на
    # фасаде; ленивый резолв через фасад — иначе патч не долетает
    from . import commands
    _agent_out = commands._agent_out
    if not args or not args[0].lstrip('-').isdigit():
        raise CommandError(
            f'Использование: agent whitelist-{action} <author_id> '
            '(см. help agent)')
    author = args[0].strip()
    # 1. Конфиг (персистентно)
    if action == 'add':
        changed, allow_list = ctx.config.whitelist_add(author)
    else:
        changed, allow_list = ctx.config.whitelist_del(author)
    if not changed:
        if action == 'add':
            _agent_out({'ok': True, 'action': 'add', 'id': author,
                        'noop': True, 'allow': allow_list,
                        'daemon': False})
            return
        raise CommandError(f'whitelist-del: id {author} не в списке')
    # 2. Память демона (сокет-оп) — если демон жив
    daemon_updated = False
    try:
        from . import agentd
        resp = agentd.client_call(ctx.config, 'whitelist',
                                  {'action': action, 'id': author})
        daemon_updated = True
        allow_snapshot = resp.get('allow')
    except agentd.SessionNotRunning:
        allow_snapshot = allow_list
    except Exception as e:
        # демон есть, но отказал (режим open и т.п.) — конфиг уже
        # записан; честно сообщаем, что память не обновилась
        _agent_out({'ok': False, 'action': action, 'id': author,
                    'config': True, 'daemon': False,
                    'error': str(e)})
        return
    _agent_out({'ok': True, 'action': action, 'id': author,
                'config': True, 'daemon': daemon_updated,
                'allow': allow_snapshot})


def _schedule_list_cmd(ctx, rest):
    """agent schedule list: активные задания — перенос дословный из
    _agent_schedule."""
    if rest:
        raise CommandError('У schedule list нет аргументов')
    from . import scheduler as scheduler_mod
    sch = scheduler_mod.make_scheduler(ctx.config)
    jobs = sch.list_jobs()
    now = time.time()
    items = []
    for j in jobs:
        when = j.get('when')
        items.append({
            'id': j['id'], 'chat': j['chat'], 'text': j['text'],
            'type': j['type'], 'kind': j['kind'],
            'when': when,
            # when_str + in_str — человекочитаемая дата и
            # относительное время срабатывания (решение
            # владельца 2026-12-21)
            'when_str': scheduler_mod.format_when(when),
            'in_str': scheduler_mod.format_delta(when, now=now),
            'recur_str': scheduler_mod.format_recur(j.get('recur')),
            'name': j.get('name'),
            'in_sec': round(when - now) if when else None,
            'interval_sec': j.get('interval_sec'),
        })
    _agent_out({'ok': True, 'jobs': items,
                'summary': sch.status_summary()})


def _schedule_del_cmd(ctx, rest):
    """agent schedule del: отмена по id или --name — перенос дословный
    из _agent_schedule."""
    rest, name = _pop_opt(rest, '--name')
    if name is not None:
        if rest:
            raise CommandError(
                'Использование: agent schedule del --name <имя> '
                '(без позиционных аргументов)')
        target, by_name = name.strip(), True
    elif len(rest) == 1:
        target, by_name = rest[0].strip(), False
    else:
        raise CommandError(
            'Использование: agent schedule del <id> | '
            'agent schedule del --name <имя>')
    from . import scheduler as scheduler_mod
    sch = scheduler_mod.make_scheduler(ctx.config)
    job = (sch.delete_by_name(target) if by_name
           else sch.delete(target))
    if job is None:
        raise CommandError(f'задание {target!r} не найдено')
    _agent_out({'ok': True, 'deleted': job['id']})


def _schedule_flag(args2):
    """Флаг расписания — пара в КОНЦЕ хвоста: '--in 30m' (последние
    два токена) или '--in=30m' (последний токен). Текст с '--in'
    внутри (закавыченный аргумент) не путается: старый цикл «i от
    конца» перехватывал INTERNAL вхождения и ронял хвост текста.
    Перенос дословный из _schedule_add_cmd. Возврат (имя, значение,
    длина головы) или None."""
    if (args2 and '=' in args2[-1]
            and args2[-1].startswith('--')):
        fname, _, fval = args2[-1][2:].partition('=')
        if fname in ('in', 'at', 'every'):
            return (fname, fval, len(args2) - 1)
    elif (len(args2) >= 2
            and args2[-2] in ('--in', '--at', '--every')):
        return (args2[-2][2:], args2[-1], len(args2) - 2)
    return None


def _schedule_add_spec(args2):
    """--task-флаг + флаг расписания в КОНЦЕ хвоста + голова
    <chat> <текст...>. Перенос дословный из _schedule_add_cmd.
    Возврат (jtype, in_spec, at_spec, every_spec, chat, text)."""
    # --task (п54 v2): булев флаг — вырезаем из хвоста до поиска
    # флага расписания (позиция не важна: до или после пары)
    is_task = '--task' in args2
    if is_task:
        args2 = [arg for arg in args2 if arg != '--task']
    in_spec = at_spec = every_spec = None
    # Флаг в КОНЦЕ хвоста — _schedule_flag (перенос дословный)
    flag = _schedule_flag(args2)
    if flag is None:
        raise CommandError(
            'У schedule add нужен ровно один из --in/--at/--every '
            '(пара в конце: --in 30m | --at ВРЕМЯ | --every N, '
            'или --in=N; --at ВРЕМЯ: HH:MM, ДД.ММ.ГГГГ ЧЧ:ММ, '
            'день недели «пн 09:30»; --every: интервал N+единицу '
            '(30m, 2h) ИЛИ якорный повтор «daily 09:00» / '
            '«будни 09:00» / «пн 09:30» — значение с пробелами '
            'в кавычках; текст с такими словами — в кавычках)')
    fname, flag_val, head_len = flag
    if fname == 'at':
        at_spec = flag_val
    elif fname == 'in':
        in_spec = flag_val
    else:
        every_spec = flag_val
    head = args2[:head_len]
    if len(head) < 2:
        raise CommandError(
            'Использование: agent schedule add <chat> <текст> '
            '(--in N | --at ВРЕМЯ | --every N) [--task]')
    return ('task' if is_task else 'text',
            in_spec, at_spec, every_spec, head[0], ' '.join(head[1:]))


def _schedule_add_cmd(ctx, rest):
    """agent schedule add: постановка задания (текст + расписание) —
    перенос дословный из _agent_schedule."""
    # parse: <chat> <текст...> + ровно один флаг в конце хвоста:
    # '--in N' | '--at ВРЕМЯ' | '--every N' (или '--in=N').
    # Флаг отделяется по ПОСЛЕДНЕМУ '--' в хвосте (rsplit): текст
    # с '--in' внутри не съедается — старый цикл «i от конца»
    # ронял слова текста до флага.
    args2 = list(rest)
    # --name (п55 ч.1): опциональное имя задания — вырезаем до
    # поиска флага расписания (значение — один токен, с пробелами
    # в кавычках)
    args2, name = _pop_opt(args2, '--name')
    # --task + спеки + голова — _schedule_add_spec (перенос дословный)
    jtype, in_spec, at_spec, every_spec, chat, text = _schedule_add_spec(
        args2)
    from . import scheduler as scheduler_mod
    sch = scheduler_mod.make_scheduler(ctx.config)
    try:
        if in_spec is not None:
            when = time.time() + scheduler_mod.parse_duration(in_spec)
            job = sch.add(chat, text, jtype, name=name,
                          sched=scheduler_mod.ScheduleOpts(when=when))
        elif at_spec is not None:
            job = sch.add(chat, text, jtype, name=name,
                          sched=scheduler_mod.ScheduleOpts(
                              when=scheduler_mod.parse_at(at_spec)))
        else:
            job = sch.add(chat, text, jtype, name=name,
                          sched=scheduler_mod.parse_every(every_spec))
    except scheduler_mod.ScheduleError as e:
        raise CommandError(str(e)) from None
    _agent_out({'ok': True, 'job': job})


def _agent_schedule(ctx, args, ui):
    """agent schedule add|list|del: планировщик заданий (п29 v1, п54 v2).

    add <chat> <текст> (--in 30m|2h|1d | --at ВРЕМЯ | --every 1h)
    [--task]: создать задание (разовое или интервальное). ВРЕМЯ
    (--at): HH:MM (сегодня/завтра), ДД.ММ.ГГГГ ЧЧ:ММ /
    ГГГГ-ММ-ДД ЧЧ:ММ (дата), день недели ЧЧ:ММ («понедельник
    09:30» — ближайшее будущее вхождение); значение с пробелами —
    в кавычках. Без --task
    — напоминание: текст уходит в чат при срабатывании. С --task —
    задача для харнеса (п54 v2): текст — инструкция модели; при
    срабатывании событие уходит в сессию чата (автономный ход).
    list — активные задания. del <id> — отменить.
    Хранилище — таблица schedule в реестре runtime.db рядом с конфигом
    (п108.2, переживает рестарт); демон читает его в своём витке
    (_schedule_tick).
    Задания создаются из CLI и инструментом модели schedule (только
    админ)."""
    if not args:
        raise CommandError(
            'Использование: agent schedule add <chat> <текст> '
            '(--in N | --at ВРЕМЯ | --every N) [--task] | '
            'agent schedule list | '
            'agent schedule del <id> (см. help agent)')
    sub = args[0].lower()
    rest = args[1:]
    # Субкоманды — в хелперах (перенос дословный)
    if sub == 'list':
        _schedule_list_cmd(ctx, rest)
        return
    if sub == 'del':
        _schedule_del_cmd(ctx, rest)
        return
    if sub == 'add':
        _schedule_add_cmd(ctx, rest)
        return
    raise CommandError(
        f'Неизвестная субкоманда schedule: {sub}. '
        'Доступны: add, list, del')


def _agent_strangers(ctx, args, ui):
    """agent strangers: список незнакомцев сессии.

    Незнакомец — автор, чьё сообщение отбросил белый список (в inbox не
    попадает). Список живёт в памяти демона (сбрасывается при
    перезапуске): author_id, имя, момент первого замечания. Поле
    allowed — кто временно разрешён писать до конца сессии (команда
    agent allow-stranger). Счётчика сообщений и фрагментов нет
    (решение владельца, 2026-12-17).
    """
    if args:
        raise CommandError('У strangers нет аргументов (см. help agent)')
    from . import agentd
    resp = agentd.client_call(ctx.config, 'strangers')
    _agent_out({'ok': True, 'strangers': resp.get('strangers', []),
                'allowed': resp.get('allowed', [])})


def _agent_poll(ctx, args, ui):
    """agent poll [--typing]: непрочитанные сообщения сессии (cursor движется).

    Тонкий сокет-клиент демона (архитектура 2026-12-17): данные берутся
    из памяти сессии через сокет, а не из файлов.
    --typing: поднять «печатает…» для чатов пришедших сообщений (решение
    владельца: индикатор меньше зависит от ручной работы LLM-стороны).
    Квитанция может нести interrupt: стоп-слово админа подняло флаг
    прерывания (поле потребляется при выдаче — следующее poll без него).
    """
    from . import agentd
    args, typing_flag = _pop_flag(args, ('--typing',))
    if args:
        raise CommandError('У poll нет позиционных аргументов '
                           '(см. help agent)')
    resp = agentd.client_call(ctx.config, 'poll',
                              {'typing': typing_flag})
    # п45: мёртвого поля 'chat' нет — op_poll его не ставит (всегда None)
    out = {'ok': True, 'count': resp.get('count', 0),
           'messages': resp.get('messages', [])}
    if 'typing' in resp:
        out['typing'] = resp['typing']
    if resp.get('interrupt'):
        out['interrupt'] = True
        out['interrupt_detail'] = resp.get('interrupt_detail')
    _agent_out(out)


def _agent_wait(ctx, args, ui):
    """agent wait [--timeout 60] [--chat ID] [--typing]: ждать новых.

    Ожидание — на стороне демона (блокировка на сокете до сообщения или
    таймаута): если непрочитанные уже есть и подходят под --chat, ответ
    сразу; иначе ждём, пока inbox дорастёт. --chat — условие
    ПРОБУЖДЕНИЯ, а не фильтр выдачи (п45): при пробуждении возвращаются
    все непрочитанные от cursor (включая другие чаты), и cursor
    движется через всё. Останов: подходящее сообщение, таймаут, или
    остановка сессии.
    --typing: поднять «печатает…» для чатов пришедших сообщений (см. poll).
    Квитанция может нести interrupt: стоп-слово админа подняло флаг
    прерывания (см. poll).
    """
    from . import agentd
    args, tmo = _pop_opt(args, '--timeout')
    args, chat = _pop_opt(args, '--chat')
    args, typing_flag = _pop_flag(args, ('--typing',))
    if args:
        raise CommandError('У wait нет позиционных аргументов '
                           '(см. help agent)')
    timeout = 60.0
    if tmo is not None:
        try:
            timeout = float(tmo)
        except ValueError:
            raise CommandError(
                f'--timeout должен быть числом: {tmo!r}') from None
        if not 0 < timeout <= 3600:
            raise CommandError('--timeout должен быть от 0 до 3600 секунд')
    # Сокет живёт дольше, чем ждёт демон (у демона свой дедлайн)
    resp = agentd.client_call(ctx.config, 'wait',
                              {'timeout': timeout, 'chat': chat,
                               'typing': typing_flag},
                              timeout=timeout + 15.0)
    # п45: мёртвого поля 'chat' нет — op_wait его не ставит (всегда None)
    out = {'ok': True, 'timed_out': resp.get('timed_out', True),
           'count': resp.get('count', 0),
           'messages': resp.get('messages', [])}
    if 'typing' in resp:
        out['typing'] = resp['typing']
    if resp.get('interrupt'):
        out['interrupt'] = True
        out['interrupt_detail'] = resp.get('interrupt_detail')
    _agent_out(out)


def _agent_ask(ctx, args, ui):
    """agent ask <id> <текст...> [--timeout N]: прямой запрос к LLM
    харнеса (п42, решение владельца 2026-12-18) — отладка без Telegram.

    id — идентификатор пользователя (личный чат: chat_id == id
    пользователя, в том числе админский); --chat не нужен — чат
    выводится из идентификатора. Текст уходит в харнес этого чата
    ровно как настоящее сообщение (та же сессия, промпт, инструменты);
    автор — owner_id из конфига (хвост п55, решение владельца
    2026-12-26), admin — правило автора. Демон
    ждёт ответ хода до --timeout (дефолт 120 с, границы как у wait):
    ответ — JSON {timed_out, text, iterations, usage}. Таймаут НЕ
    отменяет ход: ход доработает, ответ придёт в чат по обычным
    правилам. ask в inbox не записывается (инъекция, не приём —
    п42). Сокет живёт дольше, чем ждёт демон (у демона свой дедлайн).
    """
    from . import agentd
    args, tmo = _pop_opt(args, '--timeout')
    if len(args) < 2:
        raise CommandError('Использование: agent ask <id> <текст...> '
                           '[--timeout N] (см. help agent)')
    chat, rest = args[0], args[1:]
    try:
        int(chat)
    except ValueError:
        raise CommandError(f'id должен быть целым числом: {chat!r}') from None
    text = ' '.join(rest)
    if not text.strip():
        raise CommandError('Пустой текст ask-запроса')
    timeout = agentd.ASK_TIMEOUT_DEFAULT
    if tmo is not None:
        try:
            timeout = float(tmo)
        except ValueError:
            raise CommandError(
                f'--timeout должен быть числом: {tmo!r}') from None
        if not 0 < timeout <= agentd.ASK_TIMEOUT_MAX:
            raise CommandError('--timeout должен быть от 0 до '
                               f'{agentd.ASK_TIMEOUT_MAX:g} секунд')
    resp = agentd.client_call(ctx.config, 'ask',
                              {'chat': chat, 'text': text,
                               'timeout': timeout},
                              timeout=timeout + 15.0)
    _agent_out({'ok': True,
                'timed_out': resp.get('timed_out', True),
                'text': resp.get('text'),
                'iterations': resp.get('iterations'),
                'usage': resp.get('usage'),
                'chat_id': resp.get('chat_id')})


def _serve_filt_allow(ctx):
    """Белый список для serve: agent_allow (список АВТОРОВ) или
    фолбэк owner_id (решение владельца 2026-12-26). Пустой запуск —
    ошибка (fail-closed). Перенос дословный из _agent_serve."""
    filt_allow = None
    if ctx.config.agent_allow:
        filt_allow = set(ctx.config.agent_allow)
    elif ctx.config.owner_id:
        # owner_id — фолбэк (решение владельца 2026-12-26): заданного
        # owner_id в конфиге достаточно для запуска демона — список —
        # только владелец
        filt_allow = {ctx.config.owner_id}
    if not filt_allow:
        raise CommandError(
            'Белый список не задан: впиши в конфиг agent_allow '
            '(список ID авторов) или owner_id')
    return filt_allow


def _serve_detached(serve_args, ctx, mode, filt_allow, owner_id):
    """Detached-демон: копия себя с флагом окружения и флагами
    отвязки от консоли (Windows: DETACHED_PROCESS; Unix: новая
    сессия). Ждём, пока демон поднимет сокет на порту конфига.
    Перенос дословный из _agent_serve."""
    from . import agentd

    proc = agentd.spawn_detached(serve_args, ctx)
    deadline = time.time() + 15.0
    pid = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise CommandError(
                f'демон не запустился (код возврата '
                f'{proc.returncode}) — см. logs.jsonl')
        try:
            resp = agentd.client_call(ctx.config, 'status', timeout=0.5)
            pid = resp.get('pid') or proc.pid
            break
        except (agentd.SessionNotRunning, CommandError):
            time.sleep(0.2)   # демон ещё поднимает сокет — ждём
    if pid is None:
        raise CommandError('демон не ответил за 15 секунд — '
                           'см. logs.jsonl')
    receipt = {'ok': True, 'serving': True, 'pid': pid,
               'mode': mode, 'detached': True,
               'port': ctx.config.agent_port}
    if filt_allow:
        receipt['allow'] = sorted(filt_allow)
    if owner_id:
        receipt['owner_id'] = owner_id
    _agent_out(receipt)


def _serve_restart_wait(ctx, restart_wait):
    """Дочка перезапуска (фикс фазы 16): ждём освобождения порта ДО
    конструирования демона — SessionStore грузит историю в
    __init__, и загрузка должна случиться уже после полной смерти
    старого демона (дренаж гарантирует: все его persist завершены),
    иначе дочка возьмёт устаревшую историю и потом перезапишет
    файл устаревшим состоянием (гонка: спавн — пока старый жив).
    п46: значение флага — секунды ожидания порта от старого демона
    (дренаж + запас): дочка не сдаётся раньше, чем старый демон
    гарантированно мёртв (рассогласование потолков 120/150 давало
    окно, где bind пробовался у живого демона); мусор — фолбэк
    RESTART_PORT_WAIT. Перенос дословный из _agent_serve."""
    from . import agentd

    try:
        port_wait = float(restart_wait)
    except (TypeError, ValueError):
        port_wait = agentd.RESTART_PORT_WAIT
    if not agentd.wait_port_free(ctx.config.agent_port,
                                 timeout=port_wait):
        _get_log().warning('перезапуск: порт %s не освободился за '
                           '%g с — пробуем bind',
                           ctx.config.agent_port, port_wait)


def _agent_serve(ctx, args, ui):
    """agent serve [--detach]:
    постоянная сессия — непрерывный приём сообщений.

    Архитектура (решение владельца, 2026-12-17): сессия — демон (модуль
    agentd): опрос Telegram, состояние В ПАМЯТИ, сокет-канал для
    клиентов. --detach — запустить detached-демон (переживает закрытие
    вызывающей консоли; Windows — DETACHED_PROCESS, Unix — новая
    сессия) и вернуться; без флага сессия работает в вызывающем
    процессе (foreground, останов — Ctrl+C или agent stop).

    Белый список (решения владельца 2026-12-17, 2026-12-19,
    2026-12-26 — фолбэк owner_id; 2026-12-27 — флаги --allow/--open
    удалены, п142) задаётся ТОЛЬКО конфигом:
      * agent_allow — список АВТОРОВ: сообщение проходит, если его
        автор в списке (чат-записи двери не открывают);
      * owner_id — фолбэк (решение владельца 2026-12-26): ни
        agent_allow, но owner_id задан — список — только владелец
        (заданного owner_id достаточно для запуска демона).
    Пустой запуск (ничего не задано) — ошибка: клиент не должен
    случайно обрабатывать сообщения незнакомцев (fail-closed).
    Пополняется на лету: agent whitelist-add/del (конфиг + память
    демона).
    Нажатия inline-кнопок сессия отвечает всегда (иначе «крутилка»
    вечная); запись нажатия в inbox — только из разрешённых чатов.

    Владелец (решение владельца, 2026-12-17; п107 — одно значение;
    п109 — owner_id): конфиг owner_id — ID пользователя (строка), ЧЬИ
    КОМАНДЫ можно исполнять на компьютере. Каждая запись inbox получает
    машинно-проверяемый маркер admin (true/false по author_id): LLM
    исполняет команды только по admin:true, остальным — только ответ
    в переписке. Маркер проставляется во всех режимах.

    Промпт-хаки (решение владельца, 2026-12-17): LLM регистрирует попытки
    командой agent flag; счётчики попыток и бан-лист живут В ПАМЯТИ
    демона и сбрасываются при перезапуске («бан до перезапуска»). Бан
    при превышении порога (count > hack_ban_threshold, по умолчанию 3;
    ≤0 — выключен); сообщения забаненных авторов не записываются,
    админы не банятся.

    Незнакомцы (решение владельца, 2026-12-17): сообщение от автора не из
    белого списка (в режиме allow) не записывается в inbox, а автор один
    раз запоминается в списке незнакомцев (id + имя) — В ПАМЯТИ демона,
    без счётчика сообщений и фрагментов; список виден командой agent
    strangers. Админы в список не попадают (фильтр пропускает их всегда).
    Команда agent allow-stranger <author_id> разрешает незнакомцу писать
    до конца сессии (как будто он в белом списке; в памяти, приоритет у
    бана).

    Адрес сокета и auth: agent_port — в конфиге, agent_auth — в
    keyring (п106): точки встречи нет, живость клиентов — по факту
    подключения. Offset свой — чужие команды не затрагиваются.
    Останов: agent stop (сокет-команда),
    Ctrl+C, или в демо — когда фейковые апдейты закончились.

    Устойчивость: сбойный опрос (сеть/API/обработка) не роняет сессию —
    цикл копит паузу (backoff) и повторяет; счётчик отказов и последняя
    ошибка видны в agent status.
    """
    from . import agentd
    # Дочка перезапуска (RESTART_WAIT_ENV, фаза 16): флаг потребляется
    # и убирается из environ — иначе он течёт во все дочерние процессы
    # (shell-инструменты харнеса наследуют всё окружение): чужой
    # `agent serve` ждёт освобождения порта вместо быстрого отказа и
    # может «воскреснуть» после смерти демона (инцидент 2026-12-18:
    # осиротевшая serve-дочка стала живым демоном). Инвариант безопасен:
    # RESTART_WAIT ставит только spawn_detached (op_restart) — вместе
    # с DETACH_ENV, такой процесс всегда идёт в foreground-ветку и
    # detached-дочку без флага не спавнит.
    restart_wait = os.environ.pop(agentd.RESTART_WAIT_ENV, None)
    # Флаг отчёта о перезапуске (фича 2026-12-22): pid старого демона —
    # замена пошлёт отчёт в чат бота; потребляется так же (не течёт в
    # shell-дети харнеса)
    restart_report = os.environ.pop(agentd.RESTART_REPORT_ENV, None)
    # Флаг продолжения (п104′): ключ сессии, куда новый демон
    # инжектнет «продолжай работу»; потребляется так же (не течёт в
    # shell-дети харнеса)
    restart_cont = os.environ.pop(agentd.RESTART_CONT_ENV, None)
    serve_args = list(args)   # для detached-дочки (REPL-запуск)
    args, detach = _pop_flag(args, ('--detach',))
    if args:
        raise CommandError('У serve нет позиционных аргументов и '
                           'флагов, кроме --detach (п142: --allow/'
                           '--open удалены) — белый список задаётся '
                           'в конфиге: agent_allow или owner_id '
                           '(см. help agent)')
    # Белый список (agent_allow или фолбэк owner_id) —
    # _serve_filt_allow (перенос дословный)
    filt_allow = _serve_filt_allow(ctx)
    mode = 'allow'
    owner_id = ctx.config.owner_id   # ID владельца (маркер admin)
    # Живая сессия этого же конфига — не поднимаем вторую (порт занят).
    # Таймаут с запасом: отказ loopback-сокета может доходить ~2 с.
    # Дочка перезапуска (RESTART_WAIT_ENV, фаза 16) — исключение: она
    # и есть замена уходящему демону; проверка отбросила бы её («сессия
    # уже работает»), а ожидание порта она делает ниже — до
    # конструирования демона (фикс v1.48.19).
    if not restart_wait:
        try:
            agentd.client_call(ctx.config, 'status', timeout=5.0)
            raise CommandError('Агент-сессия уже работает — '
                               'сначала agent stop')
        except agentd.SessionNotRunning:
            pass
    try:
        # auth-токен сокета — keyring (п103 уровень 1)
        ctx.config.ensure_agent_auth()
    except SecretError as e:
        raise CommandError(str(e)) from None
    # Токен/бэкенд проверяем ЗДЕСЬ (в родителе): ошибка конфига — сразу,
    # а не «демон не стартовал» в detached-режиме
    ctx.api  # pylint: disable=pointless-statement
    # Флаг detached-дочки потребляется ЗДЕСЬ (кеш + уборка из environ),
    # на любом пути запуска: демон спавнит детей (harness shell-
    # инструменты, opencode), они наследуют окружение; утёкший флаг
    # заставил бы их `agent serve --detach` поднять демона в
    # вызывающем процессе вместо спавна копии (инцидент 2026-12-21).
    # Тот же паттерн, что RESTART_WAIT_ENV выше (инцидент 2026-12-18).
    is_detached = agentd.consume_detached()
    if detach and not is_detached:
        # Detached-демон: копия себя с флагом окружения —
        # _serve_detached (перенос дословный)
        _serve_detached(serve_args, ctx, mode, filt_allow, owner_id)
        return
    # Foreground (или detached-дочка): демон в вызывающем процессе
    if restart_wait:
        # Дочка перезапуска: ждём освобождения порта —
        # _serve_restart_wait (перенос дословный)
        _serve_restart_wait(ctx, restart_wait)
    try:
        agentd.AgentDaemon(ctx, filt_allow, mode,
                           start=agentd.StartOpts(
                               restart_report_from=restart_report,
                               restart_continue_chat=restart_cont)).run()
    except Exception:
        # Сбой до главного цикла: у detached-дочки (и замены после
        # restart) stdio — /dev/null, traceback иначе теряется —
        # перезапуск «съедал» демона тихо (инцидент 2026-12-19: bind
        # не прошёл из-за TIME_WAIT, замена умерла без следа). Пишем
        # traceback в logs.jsonl, исключение — как раньше.
        _get_log().exception('демон: сбой запуска')
        raise


def _agent_status(ctx, args, ui):
    """agent status: живость сессии, pid, чат, непрочитанные.

    Живость — по факту подключения к сокету (точки встречи нет): порт
    отказал — сессия не запущена (running:false); демон не отвечает —
    ошибка команды. Для живой сессии — pid, получено/непрочитано,
    режим белого списка (mode/allow), админы, промпт-хаки
    (hacks/banned — счётчики попыток и бан-лист живут в памяти
    демона; сообщения забаненных молча отбрасываются), незнакомцы (strangers/stranger_ok; подробности — команда
    agent strangers), очередь отложенной отправки (queued/queued_failed),
    dropped (сообщения сверх лимита inbox), harness_dropped (сообщения,
    отброшенные переполненной очередью харнеса — п52),
    degraded/fails/last_error
    (жива, но перебирает сбои опроса), harness (состояние LLM-
    ассистента внутри демона: модель, сессии, токены за день,
    заполненность контекста по сессиям — contexts/context_max_pct —
    если харнес включён), mcp (статус MCP-серверов: {сервер: {status,
    tools}} — блок непустой, когда серверы настроены) и user_login
    (dual-режим USER_ASISTANCE.md §9: состояние user-клиента —
    connected/awaiting_login/error; блок при user_login_enabled).
    """
    if args:
        raise CommandError('У status нет аргументов (см. help agent)')
    from . import agentd
    try:
        resp = agentd.client_call(ctx.config, 'status')
    except agentd.SessionNotRunning:
        _agent_out({'ok': True, 'running': False})
        return
    out = {'ok': True, 'running': True}
    for k in ('pid', 'started', 'received', 'unread'):
        out[k] = resp.get(k)
    for k in ('mode', 'allow', 'owner_id', 'banned', 'hacks',
              'strangers', 'stranger_ok', 'fails',
              'last_error', 'dropped', 'harness_dropped',
              'queued', 'queued_failed', 'interrupt', 'harness',
              'mcp', 'user_login'):
        value = resp.get(k)
        if value:      # непустое — показываем
            out[k] = value
    if resp.get('fails'):
        out['degraded'] = True    # жива, но перебирает сбои (backoff)
    _agent_out(out)


def _agent_tail(ctx, args, ui):
    """agent tail [N]: хвост сырых апдейтов демона (диагностика).

    Демон — единственный потребитель потока токена (getUpdates):
    что Telegram прислал на самом деле — до фильтров демона (белый
    список, баны). Если сообщение «не дошло» — здесь видно почему:
    незнакомец, бан, чужой чат. N — сколько последних (по умолчанию
    20; кольцо демона — 100). В памяти сессии, сбрасывается при
    перезапуске.
    """
    limit = 20
    if args:
        try:
            limit = int(args[0])
        except ValueError:
            raise CommandError(
                f'tail: N — целое число (сколько апдейтов): {args[0]!r}'
            ) from None
    from . import agentd
    resp = agentd.client_call(ctx.config, 'tail', {'limit': limit})
    _agent_out(resp)


def _agent_download(ctx, args, ui):
    """agent download <chat_id> <message_id> [папка]: входящее медиа на диск.

    Фото/документы/аудио приходят в inbox только file_id — самого файла
    на диске нет, агент не может посмотреть его содержимое. Команда
    скачивает файл сообщения, записанного сессией (демон держит file_id
    в индексе памяти; запись могла быть уже прочитана poll/wait). Папка
    необязательна (по умолчанию системная Downloads). Квитанция:
    {ok, path, size}.
    """
    if len(args) < 2:
        raise CommandError('Использование: agent download '
                           '<chat_id> <message_id> [папка]')
    chat = _chat_id_arg(args)
    mid = _int_arg(args, 1, 'message_id')
    dest = args[2] if len(args) > 2 else None
    from . import agentd
    resp = agentd.client_call(ctx.config, 'download',
                              {'chat': chat, 'mid': mid, 'dest': dest})
    _get_log().info('download: chat=%s mid=%s path=%s',
                    chat, mid, resp.get('path'))
    _agent_out(resp)


def _agent_chats(ctx, args, ui):
    """agent chats: единый список чатов (п163) — объекты чата с
    chat_id из бот-стора и диалогов аккаунта владельца (dual-режим).

    Объект: chat_id, title, type/username (когда известны), unread,
    source (bot/user/bot+user); дубликаты по chat_id схлопнуты,
    сортировка — по названию; chat_id находится по имени.
    Маршрутизация при
    нескольких чатах: прочитай chat_id и отправь в тот же чат
    (agent send <chat_id> ...); agent wait --chat ID — проснуться на его
    сообщении (вернутся все непрочитанные — не фильтр, п45).
    """
    if args:
        raise CommandError('У chats нет аргументов (см. help agent)')
    from . import agentd
    resp = agentd.client_call(ctx.config, 'chats')
    _agent_out({'ok': True, 'chats': resp.get('chats', [])})


def _agent_stop(ctx, args, ui):
    """agent stop: попросить сессию остановиться (сокет-команда, ~2 сек)."""
    if args:
        raise CommandError('У stop нет аргументов (см. help agent)')
    from . import agentd
    try:
        resp = agentd.client_call(ctx.config, 'stop', timeout=5.0)
    except agentd.SessionNotRunning:
        _agent_out({'ok': True, 'running': False,
                    'note': 'агент-сессия не запущена'})
        return
    _agent_out({'ok': True, 'running': True, 'stopping': True,
                'pid': resp.get('pid')})


def _agent_restart(ctx, args, ui):
    """agent restart: перезапуск сессии без гонки (сокет-команда,
    фаза 16). Демон отвечает квитанцией сразу, спавнит дочку, которая
    ждёт освобождения порта, и останавливается после завершения
    текущего ответа (харнес успевает доехать подтверждением в чат).
    Прямой stop+serve гонится: stop асинхронна (~2 с), serve сразу
    после получает «сессия уже работает» — замена не поднимается."""
    if args:
        raise CommandError('у restart нет аргументов (см. help agent)')
    from . import agentd
    try:
        # п141: continue — обязательный аргумент и для CLI; CLI-
        # рестарт тихий (отчёт о замене приходит как раньше)
        resp = agentd.client_call(ctx.config, 'restart',
                                  {'continue': False}, timeout=10.0)
    except agentd.SessionNotRunning:
        raise CommandError(
            'агент-сессия не запущена — запусти agent serve --detach'
        ) from None
    _agent_out({'ok': True, 'restarting': True,
                'pid': resp.get('pid'), 'child_pid': resp.get('child_pid'),
                'port': resp.get('port'),
                'drain_sec': resp.get('drain_sec')})

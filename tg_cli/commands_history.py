"""История и диагностика agent (п152, C0302: дословный перенос из
commands.py): search/sent, _hist_*-парсеры, history/chat_stats/
batch/doctor. Слой: common. Ре-экспорт — commands.py (фасад).
"""

import json
import shutil
import sys

from pathlib import Path

from .commands_common import CommandError, _agent_out

def _agent_search(ctx, args, ui):
    """agent search <запрос...> [--chat ID] [--author ID] [--limit N].

    Регистронезависимый поиск по тексту inbox демона (включая
    прочитанные записи): запрос — все аргументы вне ключей,
    соединяются пробелом. Только в пределах жизни сессии демона
    (inbox — ОЗУ, стирается при рестарте). Квитанция: {count, total,
    matches:[{message_id, chat_id, date, author, text}]}.
    """
    parts, chat, author, limit = [], None, None, 20
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ('--chat', '--author', '--limit') and i + 1 < len(args):
            i += 1
            try:
                value = int(args[i])
            except ValueError:
                raise CommandError(
                    f'{arg}: целый номер: {args[i]!r}') from None
            if arg == '--chat':
                chat = value
            elif arg == '--author':
                author = value
            else:
                limit = value
        else:
            parts.append(arg)
        i += 1
    query = ' '.join(parts).strip()
    if not query:
        raise CommandError('Использование: agent search <запрос> '
                           '[--chat ID] [--author ID] [--limit N]')
    from . import agentd
    resp = agentd.client_call(ctx.config, 'search',
                              {'query': query, 'chat': chat,
                               'author': author, 'limit': limit})
    _agent_out(resp)


def _agent_sent(ctx, args, ui):
    """agent sent [N] [--chat ID] [--origin путь]: хвост журнала
    исходящих демона (п43).

    N — сколько последних записей (по умолчанию 50, потолок 200);
    --chat ID — фильтр по чату; --origin — фильтр по пути отправки
    (send/media/answer/schedule/queue/edit/forward; проверяет демон).
    Демон пишет журнал при каждой УСПЕШНОЙ отправке (send/media/
    ответ харнеса/планировщик/очередь/правка/пересылка) — «дошло ли
    до чата» проверяется без владельца. Квитанция: {count, messages:
    [{chat_id, message_id, date, text, origin}]} — новые сверху.
    Журнал в ОЗУ: стирается при рестарте.
    """
    count, chat, origin = 50, None, None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--chat':
            if i + 1 >= len(args):
                raise CommandError('--chat: нужен ID чата')
            i += 1
            try:
                chat = int(args[i])
            except ValueError:
                raise CommandError(
                    f'--chat: целый номер: {args[i]!r}') from None
        elif arg == '--origin':
            if i + 1 >= len(args):
                raise CommandError('--origin: нужен путь отправки '
                                   '(send/media/answer/schedule/'
                                   'queue/edit/forward)')
            i += 1
            origin = args[i]
        elif arg.startswith('-'):
            raise CommandError(f'Неизвестный ключ: {arg} (см. help agent)')
        else:
            try:
                count = int(arg)
            except ValueError:
                raise CommandError(f'N — целое число: {arg!r}') from None
            if count < 1:
                raise CommandError('N: положительное целое число')
        i += 1
    from . import agentd
    resp = agentd.client_call(ctx.config, 'sent',
                              {'limit': count, 'chat': chat,
                               'origin': origin})
    _agent_out({'ok': True, 'count': resp.get('count', 0),
                'messages': resp.get('messages', [])})


def _hist_int_arg(args, i, key, need):
    """Целое значение ключа: проверка наличия + парсинг — перенос
    дословный из _agent_history. Возврат int."""
    if i + 1 >= len(args):
        raise CommandError(f'{key}: {need}')
    try:
        return int(args[i + 1])
    except ValueError:
        raise CommandError(
            f'{key}: целый номер: {args[i + 1]!r}') from None


def _hist_float_arg(args, i, key):
    """Значение unix-времени ключа (--since/--until): проверка
    наличия + парсинг — перенос дословный из _agent_history.
    Возврат float."""
    if i + 1 >= len(args):
        raise CommandError(f'{key}: нужно unix-время (число)')
    try:
        return float(args[i + 1])
    except ValueError:
        raise CommandError(
            f'{key}: unix-время (число): {args[i + 1]!r}') from None


def _hist_str_arg(args, i, key, need):
    """Строковое значение ключа (--author): проверка наличия —
    перенос дословный из _agent_history."""
    if i + 1 >= len(args):
        raise CommandError(f'{key}: {need}')
    return args[i + 1]


def _hist_media(args, i, key):
    """--media: проверка наличия + тип из списка — перенос дословный
    из _agent_history."""
    if i + 1 >= len(args):
        raise CommandError('--media: нужен тип или any')
    from . import agentd
    types = agentd.CHAT_HISTORY_MEDIA_TYPES
    if args[i + 1] not in types:
        raise CommandError(
            '--media: тип из списка: ' + ', '.join(types))
    return args[i + 1]


def _hist_group_by(args, i, key):
    """--group-by: проверка наличия + значение из списка — перенос
    дословный из _agent_chat_stats."""
    if i + 1 >= len(args):
        raise CommandError('--group-by: author или day')
    if args[i + 1] not in ('author', 'day'):
        raise CommandError(
            f'--group-by: author или day: {args[i + 1]!r}')
    return args[i + 1]


def _hist_parse(args):
    """Ключи/запрос agent chat-history → dict фильтров запроса.

    Перенос дословный из _agent_history (dict — чтобы не заводить
    по переменной на каждый ключ, R0914)."""
    parts, chat, author = [], None, None
    limit = 50
    media = None
    regex = False
    # --since/--until и --reply-to/--before-id — по ключу (группа:
    # if/else выбора переменной слит в ключ)
    times = {'--since': None, '--until': None}
    ints = {'--reply-to': None, '--before-id': None}
    i = 0
    while i < len(args):
        arg = args[i]
        # значение и парсинг — в хелперах (перенос дословный)
        if arg == '--chat':
            chat = _hist_int_arg(args, i, arg, 'нужен ID чата')
            i += 1
        elif arg == '--author':
            author = _hist_str_arg(args, i, arg, 'нужно имя автора или ID')
            i += 1
        elif arg in ('--since', '--until'):
            times[arg] = _hist_float_arg(args, i, arg)
            i += 1
        elif arg == '--limit':
            limit = _hist_int_arg(args, i, arg, 'нужно число записей')
            if limit < 1:
                raise CommandError('--limit: положительное целое число')
            i += 1
        elif arg in ('--reply-to', '--before-id'):
            ints[arg] = _hist_int_arg(args, i, arg, 'нужно целое число')
            i += 1
        elif arg == '--media':
            media = _hist_media(args, i, arg)
            i += 1
        elif arg == '--regex':
            regex = True
        elif arg.startswith('-'):
            raise CommandError(f'Неизвестный ключ: {arg} (см. help agent)')
        else:
            parts.append(arg)
        i += 1
    return {'query': ' '.join(parts).strip() or None,
            'chat': chat, 'author': author,
            'since': times['--since'], 'until': times['--until'],
            'limit': limit, 'reply_to': ints['--reply-to'],
            'media': media, 'before_id': ints['--before-id'],
            'regex': regex}


def _agent_history(ctx, args, ui):
    """agent chat-history [запрос...] [--chat ID] [--author имя|ID]
    [--since TS] [--until TS] [--limit N] [--reply-to N] [--media Т]
    [--before-id N] [--regex]: чтение истории чата (персистентный аудит
    chat_history.db — переживает рестарт демона и /wipe; входящие
    после фильтров + ответы бота).

    Запрос — все аргументы вне ключей, соединяются пробелом (как
    agent search); без аргументов — хвост последних записей.
    --chat — фильтр по чату; --author — имя автора или ID;
    --since/--until — unix-время; --limit — 1..200 (по умолчанию
    50); --reply-to — номер сообщения, на который был ответ;
    --media — тип медиа или any; --before-id — курсор пагинации
    (записи старше внутреннего id); --regex — запрос как
    регулярное выражение (регистр не важен). Чтение через демона
    (harness должен быть включён).
    Квитанция: {count, total, messages:[{id, date, chat_id,
    message_id, author, author_id, out, origin, deleted_at, text}]}
    — новые сверху; id — внутренний (курсор before_id); text —
    полный текст."""
    from . import agentd
    resp = agentd.client_call(ctx.config, 'history', _hist_parse(args))
    _agent_out(resp)


def _agent_chat_stats(ctx, args, ui):
    """agent chat-stats [--group-by author|day] [--chat ID]
    [--since TS] [--until TS] [--limit N]: агрегаты истории чата
    (GROUP BY автор/день — число записей, символов, слов; голосовые
    — по транскрипту). Только ключи (позиционных аргументов нет).
    Чтение через демона (harness должен быть включён).
    Квитанция: {group_by, total_records, groups:[{key, count, chars,
    words}]} — автор: по убыванию count, день: по возрастанию даты;
    limit — потолок числа групп (по умолчанию 50)."""
    group_by, chat = 'author', None
    times = {'--since': None, '--until': None}
    limit = 50
    i = 0
    while i < len(args):
        arg = args[i]
        # значения и парсинг — в хелперах (перенос дословный)
        if arg == '--group-by':
            group_by = _hist_group_by(args, i, arg)
            i += 1
        elif arg == '--chat':
            chat = _hist_int_arg(args, i, arg, 'нужен ID чата')
            i += 1
        elif arg in ('--since', '--until'):
            times[arg] = _hist_float_arg(args, i, arg)
            i += 1
        elif arg == '--limit':
            limit = _hist_int_arg(args, i, arg, 'нужно число групп')
            if limit < 1:
                raise CommandError('--limit: положительное целое число')
            i += 1
        elif arg.startswith('-'):
            raise CommandError(f'Неизвестный ключ: {arg} (см. help agent)')
        else:
            raise CommandError(
                f'chat-stats: только ключи, не ожидаю аргумент: {arg!r}')
        i += 1
    from . import agentd
    resp = agentd.client_call(ctx.config, 'stats',
                              {'group_by': group_by, 'chat': chat,
                               'since': times['--since'],
                               'until': times['--until'],
                               'limit': limit})
    _agent_out(resp)


def _agent_batch(ctx, args, ui):
    """agent batch <json> — пачка операций демона одним вызовом.

    JSON-массив объектов: op (имя операции) + параметры. Без аргумента
    массив читается из stdin. Один вызов = один запуск интерпретатора
    = одно подключение к демону; у каждой операции своя квитанция
    (ошибка не фатальна). Блокирующие операции демон отклонит.
    """
    raw = args[0] if args else sys.stdin.read()
    try:
        ops = json.loads(raw)
    except ValueError as e:
        raise CommandError(f'batch: не разобрался JSON: {e}') from None
    if not isinstance(ops, list) or not ops:
        raise CommandError('batch: нужен непустой массив операций')
    from . import agentd
    resp = agentd.client_call(ctx.config, 'batch', {'ops': ops})
    _agent_out(resp)


def _doctor_local_checks(ctx):
    """Клиентские проверки doctor: лог, диск, PyAV, voice-модель →
    (log_size, free_gb, av_ok, voice_ok). Перенос дословный из
    _agent_doctor."""
    from . import voice as voice_mod
    from .logging_setup import LOG_FILENAME
    parent = Path(ctx.config.path).parent
    log_path = parent / LOG_FILENAME
    try:
        log_size = log_path.stat().st_size if log_path.is_file() else 0
    except OSError:
        log_size = 0
    try:
        free_gb = shutil.disk_usage(str(parent))
        free_gb = free_gb.free / (1024 ** 3)
    except OSError:
        free_gb = None
    try:
        voice_ok = bool(voice_mod.model_installed(ctx.config))
    except Exception:
        voice_ok = False
    try:
        import av  # PyAV: кодирование Opus для TTS (проба наличия)  # pylint: disable=unused-import
        av_ok = True
    except ImportError:
        av_ok = False
    return log_size, free_gb, av_ok, voice_ok


def _agent_doctor(ctx, args, ui):
    """agent doctor: полный снимок здоровья одним вызовом.

    Демон (живость, счётчики, inbox, токен через getMe) + клиент:
    размер лога, свободное место на диске, PyAV (Opus для TTS),
    voice-модель, версия. Квитанция: {ok, version,
    checks:[{name, ok, detail}]}.
    Демон мёртв — соединение не устанавливается, клиент честно
    скажет «демон не отвечает» (ошибка подключения).
    """
    from . import __version__
    from . import agentd
    from .logging_setup import LOG_FILENAME

    snap = agentd.client_call(ctx.config, 'doctor', {})
    tok = snap.get('token') or {}
    log_size, free_gb, av_ok, voice_ok = _doctor_local_checks(ctx)
    checks = [
        ('daemon', True,
         f'pid {snap.get("pid")}, аптайм {snap.get("uptime")} с, '
         f'режим {snap.get("mode")}, в очереди {snap.get("queued")}'),
        ('token', bool(tok.get('ok')),
         (f'@{tok.get("username")}' if tok.get('ok')
          else f'ошибка: {tok.get("error")}')),
        ('inbox', True,
         f'{snap.get("inbox_count")} записей / '
         f'{snap.get("inbox_bytes")} байт'),
        ('counters', not snap.get('fails'),
         f'получено {snap.get("received")}, отброшено '
         f'{snap.get("dropped")}, сбоев {snap.get("fails")}'),
        ('log', True, f'{log_size} байт ({LOG_FILENAME})'),
        ('disk', free_gb is None or free_gb > 1,
         (f'{free_gb:.1f} ГБ свободно' if free_gb is not None
          else 'диск не проверить')),
        ('opus', av_ok,
         'PyAV есть (Opus для TTS)' if av_ok
         else 'нет PyAV — TTS только в WAV'),
        ('voice', voice_ok,
         'установлена' if voice_ok else 'нет (установка: voice setup)'),
    ]
    if snap.get('last_error'):
        checks.append(('last_error', False, str(snap['last_error'])))
    _agent_out({'ok': True, 'version': __version__,
                'checks': [{'name': name, 'ok': o, 'detail': d}
                           for name, o, d in checks]})

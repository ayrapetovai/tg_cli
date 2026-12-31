"""Команды логина и user-режима (п152, C0302: дословный перенос
из commands.py): login/logout/secrets/status/demo/user/whoami +
_user_*-хелперы. Слои: common, core. Ре-экспорт — commands.py
(фасад).
"""

import sys

from .api import TelegramApi, TelegramError, sanitize_secret
from .commands_common import (CommandError, _daemon_user_connected,
                              _user_guard_notice, _user_session_busy_error)
from .commands_core import command
from .config import is_placeholder, mask_token
from .secrets_store import SecretError

# ---- команды: сессия ---------------------------------------------------------
@command('login', 'login',
         'Сохранить токен бота и проверить его (getMe). Токен вводится '
         'скрытым prompt\'ом (через командную строку запрещён — п103 '
         'уровень 1)',
         aliases=('set-token',))
def cmd_login(ctx, args, ui):
    """login: сохранить токен бота в keyring (скрытый ввод)."""
    import getpass

    if args:
        raise CommandError(
            'Токен через командную строку запрещён (виден всем процессам '
            'системы; п103 уровень 1). Использование: login — токен '
            'запросят скрытым вводом')
    token = ctx.config.token
    if token and is_placeholder(token):
        token = None    # плейсхолдер в keyring — не задан (переводим
                        # на скрытый ввод)
    if token:
        # Остатки вставки терминала в keyring (баг-репорт установки,
        # 2026-12-26): сохранённый токен чистим и перезаписываем —
        # иначе он ломает URL запросов (самолечение; чистый токен не
        # трогаем)
        clean = sanitize_secret(token)
        if clean != token:
            try:
                ctx.config.set_token(clean)
            except SecretError:
                pass    # keyring недоступен — работаем с чистым в памяти
            token = clean
        # Повторный вход без ввода токена: он уже есть в keyring
        who = ctx.api.get_me()  # бросит TelegramError при невалидном токене
        src = ctx.config.token_source
        ui.success(f'Уже залогинен: {who.get("first_name", "?")} '
                   f'(@{who.get("username", "?")}), токен {mask_token(token)} '
                   f'(источник: {src})')
        return
    if not sys.stdin.isatty():
        raise CommandError(
            'Сохранённого токена нет и интерактивного ввода нет: '
            'запусти login в терминале (токен введут скрытым '
            "prompt'ом)")
    token = sanitize_secret(getpass.getpass(
        'Токен бота (@BotFather, скрытый ввод): '))
    if not token:
        raise CommandError('Токен не введён')
    if ctx.demo:
        who = {'username': 'demo_bot', 'first_name': 'Демо-бот'}
    else:
        api = TelegramApi(token)  # бросит TelegramError при неверном токене
        who = api.get_me()
    try:
        ctx.config.set_token(token)
    except SecretError as e:
        raise CommandError(str(e)) from None
    ctx._api = None
    ui.success(f'Токен сохранён в keyring ({mask_token(token)}, источник: '
               f'{ctx.config.token_source}). '
               f'Бот: {who.get("first_name", "?")} (@{who.get("username", "?")})')


@command('logout', 'logout', 'Удалить сохранённый токен из keyring')
def cmd_logout(ctx, args, ui):
    """logout: удалить токен из keyring."""
    if not ctx.config.token_source:
        ui.warn('Токен и так не задан')
        return
    try:
        ctx.config.clear_token()
    except SecretError as e:
        raise CommandError(str(e)) from None
    ui.success('Токен удалён из keyring')


def _secrets_list(ctx, ui, secret_fields):
    """secrets list — список полей и статусы keyring. Перенос дословный
    из cmd_secrets."""
    ui.print('Секреты (keyring, сервис tg-harness):')
    states = {'keyring': 'задан (keyring)'}
    for name, _path, desc in secret_fields:
        st = ctx.config.secret_status(name)
        ui.print(f'  {name:<20} {states.get(st, "не задан"):<44}'
                 f'({desc})')


@command('secrets', 'secrets list|set <поле>|delete <поле>',
         'Секреты (keyring, сервис tg-harness; п103 уровень 1): '
         'list — что задано; set <поле> — скрытый ввод значения; '
         'delete <поле> — удалить. Легаси-поля старых конфигов '
         'игнорируются')
def cmd_secrets(ctx, args, ui):
    """secrets: list|set|delete — секреты keyring (скрытый ввод)."""
    import getpass

    from .secrets_store import FIELD_NAMES, SECRET_FIELDS, VISIBLE_FIELDS

    sub = (args[0] if args else 'list').lower()
    by_name = {name: (desc) for name, _path, desc in SECRET_FIELDS}

    if sub in ('list', 'ls', 'show'):
        if len(args) > 1:
            raise CommandError('Использование: secrets list')
        _secrets_list(ctx, ui, SECRET_FIELDS)
        return

    if len(args) < 2 or args[1] not in by_name:
        raise CommandError(
            'Использование: secrets set <поле> / secrets delete <поле> '
            '(поля: ' + ', '.join(FIELD_NAMES) + ')')
    name = args[1]
    desc = by_name[name]

    if sub in ('set', 'add', 'new'):
        if not sys.stdin.isatty():
            raise CommandError(
                f'secrets set {name}: ввод значения требует терминала '
                '(интерактивный режим)')
        if name in VISIBLE_FIELDS:
            # идентификаторы (телефон, api_id) — видимый prompt
            value = input(f'{desc} ({name}): ')
        else:
            value = getpass.getpass(f'{desc} ({name}, скрытый ввод): ')
        value = sanitize_secret(value)
        if not value:
            raise CommandError('Значение не введено')
        try:
            ctx.config.set_secret(name, value)
        except SecretError as e:
            raise CommandError(str(e)) from None
        ui.success(f'Секрет {name} сохранён (keyring)')
        return

    if sub in ('delete', 'del', 'rm', 'remove'):
        try:
            ctx.config.delete_secret(name)
        except SecretError as e:
            raise CommandError(str(e)) from None
        ui.success(f'Секрет {name} удалён')
        return

    raise CommandError(
        'Использование: secrets list|set <поле>|delete <поле>|migrate')


@command('status', 'status', 'Текущие настройки сессии')
def cmd_status(ctx, args, ui):
    """status: состояние сессии (токен маскируется, бэкенд виден)."""
    token = ctx.config.token
    src = ctx.config.token_source
    backend = 'user (MTProto/Telethon)' if ctx.backend == 'user' \
        else 'bot (Telegram Bot API)'
    ui.print(f'Конфиг:      {ctx.config.path}')
    ui.print(f'Бэкенд:      {backend}')
    if ctx.backend != 'user':
        ui.print(f'Токен:       {mask_token(token)}'
                 + (f'  ({src})' if src else ''))
    ui.print(f'Режим:       {"демо (офлайн-симуляция)" if ctx.demo else "боевой"}')
    ui.print(f'Offset поллинга:  {ctx.config.last_offset}')
    ui.print(f'Знакомых чатов:   {len(ctx.config.runtime.get_chats())}')


@command('demo', 'demo [on|off]',
         'Демо-режим: офлайн-симуляция API без токена и сети')
def cmd_demo(ctx, args, ui):
    """demo: офлайн-симуляция on|off."""
    if not args:
        ui.print(f'Демо-режим: {"включён" if ctx.demo else "выключен"}')
        return
    value = args[0].lower()
    if value in ('on', '1', 'true', 'вкл'):
        ctx.use_demo(True)
        ui.success('Демо-режим включён: команды выполняются офлайн на фейковых данных')
    elif value in ('off', '0', 'false', 'выкл'):
        ctx.use_demo(False)
        ui.print('Демо-режим выключен')
    else:
        raise CommandError('Использование: demo on|off')


# ---- команды: user-режим (MTProto) ----------------------------------------------

def _user_api_cmd(ctx, args, ui):
    """user api: сохранение API-реквизитов (api_id — идентификатор,
    видимый prompt; api_hash — скрытый). Перенос дословный из
    cmd_user."""
    import getpass

    if len(args) > 2:
        raise CommandError(
            'api_hash через командную строку запрещён (виден всем '
            'процессам системы; п103 уровень 1). Использование: '
            'user api [api_id] — api_hash запросят скрытым prompt\'ом')
    api_id = None
    if len(args) == 2:
        try:
            api_id = int(args[1])
        except ValueError:
            raise CommandError('api_id должен быть целым числом') from None
    if not sys.stdin.isatty():
        raise CommandError(
            'Использование: user api <api_id> в терминале '
            '(api_hash вводится скрытым prompt\'ом; api_id/api_hash '
            'бесплатны: https://my.telegram.org → API development '
            'tools)')
    if api_id is None:
        # api_id — идентификатор (не пароль): видимый prompt
        value = sanitize_secret(input('api_id (my.telegram.org): '))
        try:
            api_id = int(value)
        except ValueError:
            raise CommandError('api_id должен быть целым числом') from None
    api_hash = sanitize_secret(getpass.getpass('api_hash (скрытый ввод): '))
    if not api_hash:
        raise CommandError('api_hash не введён')
    try:
        ctx.config.set_user_api(api_id, api_hash)
    except SecretError as e:
        raise CommandError(str(e)) from None
    ui.success(f'API-реквизиты сохранены (api_id={api_id}; '
               'api_id/api_hash — в keyring)')


def _user_status_cmd(ctx, ui):
    """user status: бэкенд, API, сессия, телефон, анти-flood,
    авторизация. Перенос дословный из cmd_user."""
    session = ctx.config.path.parent / 'user.session'
    backend = 'user (MTProto)' if ctx.backend == 'user' else 'bot (Bot API)'
    ui.print(f'Бэкенд:       {backend}'
             + (' [демо]' if ctx.demo else ''))
    if ctx.config.user_api_id:
        ui.print(f'API:          api_id={ctx.config.user_api_id} '
                 '(api_hash сохранён)')
    else:
        ui.print('API:          не задан — user api [api_id] '
                 '(api_hash — скрытый prompt)')
    ui.print(f'Сессия:       {session} '
             + ('(есть)' if session.exists() else '(не создана)'))
    if ctx.config.user_phone:
        ui.print(f'Телефон:      {ctx.config.user_phone}')
    tmin, tmax = ctx.config.throttle
    if tmax > 0:
        ui.print(f'Анти-flood:   пауза {tmin:g}–{tmax:g} сек между '
                 'отправками')
    else:
        ui.print('Анти-flood:   выключен — user throttle <мин> [макс] '
                 '(напр. 3 10)')
    if ctx.backend == 'user' and not ctx.demo:
        try:
            api = ctx.api
            if api.connect():
                ui.print('Авторизован: да (сессия валидна)')
            else:
                ui.print('Авторизован: нет — выполни user login')
        except (CommandError, TelegramError) as e:
            ui.print(f'Авторизован: ? ({e})')


def _user_login_cmd(ctx, args, ui):
    """user login: вход под аккаунт (телефон + код + облачный
    пароль). Перенос дословный из cmd_user."""
    import getpass

    # п55.1 (ловушка): test_user_login патчит commands._new_user_api
    # на фасаде; ленивый резолв через фасад — иначе патч не долетает
    from . import commands
    _new_user_api = commands._new_user_api

    if ctx.demo:
        # Решение владельца 2026-12-20: логин НЕ переключает backend
        # (переключение — только явные user on/off)
        ui.success('Демо: user «вошёл» (Демо-Пользователь, офлайн); '
                   'backend не переключён')
        return
    # USER_ASISTANCE.md §9.1: при живом демоне с user_login_enabled
    # session-файл его — гонка недопустима
    busy = _user_session_busy_error(ctx)
    if busy:
        raise CommandError(busy)
    if not ctx.config.user_api_id or not ctx.config.user_api_hash:
        raise CommandError(
            'Сначала сохрани API-реквизиты: user api [api_id] '
            '(api_hash введут скрытым prompt\'ом; бесплатно на '
            'https://my.telegram.org)')
    if len(args) > 1:
        raise CommandError(
            'Телефон через командную строку запрещён (виден всем '
            'процессам системы; п103 уровень 1). Использование: '
            'user login — телефон запросят prompt\'ом (или заранее: '
            'secrets set user_phone)')
    phone = ctx.config.user_phone
    if not phone:
        if not sys.stdin.isatty():
            raise CommandError(
                'Телефон не сохранён и интерактивного ввода нет: '
                'запусти user login в терминале (телефон запросят '
                'prompt\'ом)')
        phone = sanitize_secret(input('Телефон (+79991234567): '))
    if not phone:
        raise CommandError('Телефон не введён')

    api = _new_user_api(ctx, notify=lambda msg: ui.dim(f'анти-flood: {msg}'))

    def prompt_code(sent):
        ui.info(f'Код отправлен ({getattr(sent, "type", "?")}). '
                'Проверь Telegram на устройстве.')
        return sanitize_secret(input('Код: '))

    def prompt_password():
        # Облачный пароль (2FA): пробелы в нём легальны — чистим
        # только маркеры вставки и управляющие символы (keep_ws)
        return sanitize_secret(
            getpass.getpass('Облачный пароль (2FA): '), keep_ws=True)

    try:
        me = api.login(phone, prompt_code, prompt_password)
    except Exception:
        api.close()
        raise
    ctx._api = api  # сохранить подключённый клиент (в памяти сессии)
    try:
        ctx.config.set_user_phone(phone)
    except SecretError as e:
        raise CommandError(
            f'Вход выполнен, но телефон не сохранён в keyring: {e}'
            ) from None
    # Решение владельца 2026-12-20: логин НЕ переключает backend —
    # сессия аккаунта сохраняется, режим переключают только явно
    # (user on/off). Инцидент 2026-12-20: переключение при логине
    # ломало поллинг демона (USER_ASISTANCE.md §9.7).
    ui.success(f'Вход выполнен: {me.get("first_name", "")} '
               f'{me.get("last_name", "")}'.rstrip()
               + (f' (@{me["username"]})' if me.get('username') else '')
               + f', id {me.get("id")}. Сессия сохранена; '
                 'backend не переключён')


def _user_logout_cmd(ctx, ui):
    """user logout: удаление user-сессии. Перенос дословный из
    cmd_user."""
    # USER_ASISTANCE.md §9.3: при живом демоне с user_login_enabled
    # файл его — удаление из CLI было бы гонкой
    busy = _user_session_busy_error(ctx)
    if busy:
        raise CommandError(busy)
    api = ctx._api
    if api is not None and hasattr(api, 'close'):
        api.close()
    ctx._api = None
    session = ctx.config.path.parent / 'user.session'
    removed = False
    for path in (session,
                 session.with_name(session.name + '-journal'),
                 session.with_name(session.name + '.session-journal')):
        try:
            if path.exists():
                path.unlink()
                removed = True
        except OSError:
            pass
    # Симметрия с логином (решение владельца 2026-12-20): логаут не
    # трогает backend — режим переключают только явные user on/off
    ui.success('User-сессия удалена'
               + ('' if removed else ' (файл не найден)'))


def _throttle_daemon_note(ctx, ui):
    """Нюанс политики throttle (п185.4): при живом user-клиенте
    демона (маршрутизация через демона) анти-flood паузу применяет
    клиент демона — значения из ТОГО ЖЕ конфига; работающий клиент
    демона берёт новые значения после переподключения (throttle
    читается при построении UserApi)."""
    if _daemon_user_connected(ctx):
        ui.dim('   Демон держит user-клиент: паузу применяет демон '
               '(значения — из этого же конфига); работающий клиент '
               'демона возьмёт их после переподключения')


def _user_throttle_cmd(ctx, args, ui):
    """user throttle: анти-flood пауза (показ/выключить/установить).
    Перенос дословный из cmd_user."""
    vals = args[1:]
    if not vals:
        tmin, tmax = ctx.config.throttle
        if tmax > 0:
            ui.print(f'Анти-flood пауза (user-режим): {tmin:g}–{tmax:g} сек')
        else:
            ui.print('Анти-flood пауза: выключена')
        ui.dim('   user throttle <мин> [макс] — случайная пауза между '
               'отправками (напр. 3 10); user throttle off — выключить')
        return
    if vals[0].lower() in ('off', '0', 'выкл'):
        ctx.config.set_throttle(0, 0)
        ui.success('Анти-flood пауза выключена')
        _throttle_daemon_note(ctx, ui)
        return
    try:
        tmin = float(vals[0])
        tmax = float(vals[1]) if len(vals) > 1 else tmin
        if tmin < 0 or tmax < tmin:
            raise ValueError
    except ValueError:
        raise CommandError(
            'Использование: user throttle <мин_сек> [макс_сек] '
            '(напр. user throttle 3 10) или user throttle off') from None
    ctx.config.set_throttle(tmin, tmax)
    ui.success(f'Анти-flood пауза: {tmin:g}–{tmax:g} сек между отправками '
               '(user-режим)')
    _throttle_daemon_note(ctx, ui)
    ui.dim('   Совет: первые дни — немного сообщений, только в свои чаты; '
           'не пиши незнакомцам (см. README, «Анти-flood»)')


# Субкоманды с унифицированной сигнатурой (ctx, args, ui) — таблица
# вместо if/elif-цепочки (п153 R0911, решение владельца 2026-12-27;
# прецедент _AGENT_SUBS, батч 2); status/logout принимают (ctx, ui) —
# обёрнуты лямбдой
_USER_SUBS = {
    'api': _user_api_cmd,
    'status': lambda ctx, args, ui: _user_status_cmd(ctx, ui),
    'login': _user_login_cmd,
    'logout': lambda ctx, args, ui: _user_logout_cmd(ctx, ui),
    'throttle': _user_throttle_cmd,
}


@command('user', 'user <status|api|login|logout|on|off|throttle>',
         'User-режим: вход под аккаунтом (MTProto/Telethon); on/off — '
         'переключение backend команд CLI; login/logout сессию хранят, '
         'backend не трогают; throttle — анти-flood пауза между '
         'отправками; при живом демоне REPL — тонкий клиент демона '
         '(user_call), user.session — у демона',
         aliases=('acct',))
def cmd_user(ctx, args, ui):
    """user: подкоманды user-режима (status/api/login/logout/on/off/throttle)."""
    sub = (args[0] if args else 'status').lower()

    if sub in ('on', 'вкл', 'true', '1'):
        ctx.set_backend('user')
        ui.success('User-режим включён (MTProto). Если ещё не входил — '
                   'user login (телефон запросят prompt\'ом)')
        # п185.4: гард п182 — предупреждение конфликта или
        # информационная строка маршрутизации через демона
        _user_guard_notice(ctx, ui)
        return
    if sub in ('off', 'выкл', 'false', '0'):
        ctx.set_backend('bot')
        ui.print('User-режим выключен: активен Bot API')
        return
    # Подкоманды — в таблице _USER_SUBS (тела перенесены дословно)
    handler = _USER_SUBS.get(sub)
    if handler is None:
        raise CommandError('Использование: user status|api <id> <hash>|'
                           'login [телефон]|logout|on|off|throttle '
                           '[мин] [макс]')
    handler(ctx, args, ui)


# ---- команды: бот ----------------------------------------------------------------
@command('whoami', 'whoami', 'Информация о боте (getMe)', aliases=('me',))
def cmd_whoami(ctx, args, ui):
    """whoami: кто я (getMe)."""
    me = ctx.api.get_me()
    ui.print(ui.render_user(me))

"""Реестр команд и диспетчер (п152, C0302: дословный перенос из
commands.py): Command/Registry/command, Context, REPL-команды
(colors/clear/help/exit), токенизация, автодополнение и execute.
Слой: common. Ре-экспорт наружу — commands.py (фасад).
"""

import os
import shlex

from dataclasses import dataclass

from .api import MockApi, TelegramApi, TelegramError
from .commands_common import (CommandError, _daemon_user_connected,
                              _looks_like_chat, _new_user_api)
from .user_api import MockUserApi
from .user_api_daemon import DaemonLostError, DaemonUserApi

@dataclass
class Command:
    """Одна команда реестра: имя, обработчик, справка, псевдонимы."""

    name: str
    handler: object
    usage: str = ''
    description: str = ''
    aliases: tuple = ()
    hidden: bool = False


class Registry:
    """Реестр команд: имя/псевдоним -> Command."""

    def __init__(self):
        self.commands = {}  # name -> Command
        self.aliases = {}   # alias -> Command

    def add(self, cmd):
        """add: зарегистрировать команду (ключ — имя в нижнем регистре)."""
        self.commands[cmd.name.lower()] = cmd
        for alias in cmd.aliases:
            self.aliases[alias.lower()] = cmd

    def get(self, name):
        """get: найти команду по имени (регистр не важен; None — нет)."""
        key = name.lower()
        return self.commands.get(key) or self.aliases.get(key)

    def visible(self):
        """visible: видимые команды (скрытые отсеются), по алфавиту."""
        return sorted((cmd for cmd in self.commands.values() if not cmd.hidden),
                      key=lambda cmd: cmd.name)


registry = Registry()


def command(name, usage='', description='', aliases=(), hidden=False):
    """@command: декоратор регистрации обработчика в реестре."""
    def deco(fn):
        registry.add(Command(name, fn, usage, description, tuple(aliases), hidden))
        return fn
    return deco


class Context:
    """Состояние сессии: конфиг, режим, ленивый клиент API."""

    def __init__(self, config):
        self.config = config
        self.demo = False
        self.backend = config.backend  # 'bot' | 'user'
        self.ui = None             # UI для сообщений анти-flood (ставит cli)
        self.exit_code = 0         # код возврата one-shot режима (agent)
        self._api = None

    @property
    def api(self):
        """api: ленивый клиент (demo → Mock, user → UserApi, bot → TelegramApi)."""
        if self._api is None:
            if self.demo:
                self._api = (MockUserApi() if self.backend == 'user'
                             else MockApi())
            elif self.backend == 'user':
                self._api = self._make_user_api()
            else:
                self._api = self._make_bot_api()
        return self._api

    def _make_bot_api(self):
        token = self.config.token
        if not token:
            raise CommandError(
                'Токен бота не задан. Сделай "login" '
                '(токен введут скрытым вводом; получить: @BotFather), '
                'запусти с --demo, или включи user-режим: user login')
        return TelegramApi(token)

    @property
    def bot_api(self):
        """Bot API независимо от backend: главный поллинг демона —
        всегда Bot API (демо — мок), не user-клиент (USER_ASISTANCE.md
        §9.7).

        Инцидент 2026-12-20: user login переключал backend на 'user' —
        демон строил ctx.api (UserApi) и «поллил» очередь user-событий:
        сообщения боту отсеивались как «своё эхо», апдейты токена
        копились неразобранными. backend — настройка CLI; демон на неё
        не смотрит (страховка и от ручного `user on` + рестарт).

        Инъекция (ctx._api — тесты/демо) имеет приоритет: подменянный
        клиент остаётся главным API сессии."""
        if self._api is not None:
            return self._api
        if self.demo:
            return MockApi()
        return self._make_bot_api()

    def _make_user_api(self):
        # п185.1 (решение 1): демон жив и user-клиент подключён —
        # тонкий клиент демона (DaemonUserApi — passthrough user_call;
        # один код UserApi на обоих путях); иначе локальный UserApi
        # (автономность п182: REPL работает без демона; проверка
        # api_id/api_hash — только для локального пути)
        if _daemon_user_connected(self):
            return DaemonUserApi(self.config)
        if not self.config.user_api_id or not self.config.user_api_hash:
            raise CommandError(
                'User-режим: не заданы api_id/api_hash. Получи их на '
                'https://my.telegram.org и сохрани: user api [api_id] '
                '(api_hash введут скрытым prompt\'ом)')
        if self.ui is not None:
            def notify(text):
                return self.ui.dim(f'анти-flood: {text}')
        else:
            notify = None
        return _new_user_api(self, notify=notify)

    def set_backend(self, backend):
        """Переключить бэкенд ('bot' | 'user') и сохранить выбор."""
        self.backend = backend
        self._api = None
        self.config.set_backend(backend)

    def use_demo(self, on):
        """use_demo: включить/выключить офлайн-симуляцию (demo)."""
        self.demo = bool(on)
        self._api = None

    def fallback_from_daemon(self):
        """Прозрачный фолбэк при смерти демона в сессии (п185.4,
        решение 1): сброс кеша клиента — следующий доступ к api
        перепроверит живость демона (_make_user_api): демон мёртв —
        локальный UserApi (user.session освобождается после смерти
        демона, инвариант владения §9.1); демон жив (не успел умереть
        до перепроверки) — маршрутизация через демона восстановится.
        Локальный путь недоступен (нет api_id/api_hash) —
        CommandError."""
        self._api = None
        return self.api


CHAT_ACTIONS = {'typing', 'upload_photo', 'record_video', 'upload_video',
                'record_voice', 'upload_voice', 'upload_document',
                'choose_sticker', 'find_location', 'record_video_note',
                'upload_video_note'}

# Команды, где аргумент — chat_id: для них Tab дополняет названия знакомых
# чатов в формате 'имя/chat_id' (разбор обратной записи — resolve_chat_ref)
CHAT_ARG_CMDS = frozenset({
    'send', 'reply', 'photo', 'doc', 'forward', 'edit', 'delete', 'pin',
    'unpin', 'typing', 'leave', 'chat', 'members', 'filemsg',
    'chatting',
})
CHAT_SECOND_ARG_CMDS = frozenset({'forward'})  # forward <откуда> <куда> <id>
# Команды, где аргумент — file_id: Tab дополняет знакомые файлы в формате
# 'подсказка/file_id' (разбор обратной записи — resolve_file_ref)
FILE_ARG_CMDS = frozenset({'file', 'voice'})


# Админ-меню бота (п88, владелец 2026-12-21): команды, которые бот
# понимает в админском чате. Имена — только латиница (требование
# Telegram: строчные буквы, цифры, _, -). Гейты на стороне демона:
# /stop — в группах только admin, в личках работает и у пользователя
# (agentd._check_interrupt; решение владельца 2026-12-22), /wipe —
# команды чата (harness.WIPE_COMMANDS; русские дублёры удалены тем же
# решением).
# /status — меню ТОЛЬКО админа (владелец 2026-12-22, уточнение
# v1.48.193: утреннее решение v1.48.188 понято неверно — /status
# должен был убираться из меню у обычных пользователей, у админа
# оставаться): базовое меню BOT_ADMIN_COMMANDS
# (scope=all_private_chats — в группах не светим) — stop/wipe;
# личный чат каждого админа (BotCommandScopeChat — приоритет выше
# all_private_chats) — BOT_ADMIN_CHAT_COMMANDS с /status.
# /start в меню НЕ отображается (решение владельца 2026-12-22, п99:
# ни у админа, ни у обычного пользователя) — сама команда продолжает
# работать (harness.START_COMMANDS, п89: приветствие от модели).
# Квитанция демона: статус + проба модели (agentd._status_summary,
# п91; гейт admin — как у /stop). С п128 команда обрабатывается на
# уровне демона (реестр DAEMON_COMMANDS) — работает и при
# выключенном харнесе.
# Меню пушится автоматически демоном на старте (agentd._push_bot_menu;
# решение владельца 2026-12-22 — ручной setcommands удалён).
_CMD_STATUS = {'command': 'status',
               'description': 'статус бота: сессии, токены, проба модели'}
_CMD_STOP = {'command': 'stop',
             'description': 'остановить текущий ход ассистента'}
_CMD_WIPE = {'command': 'wipe',
             'description': 'стереть историю сессии текущего чата'}
# Базовое меню — все личные чаты
BOT_ADMIN_COMMANDS = (_CMD_STOP, _CMD_WIPE)
# Меню личного чата каждого админа: базовое + /status
BOT_ADMIN_CHAT_COMMANDS = (_CMD_STATUS, _CMD_STOP, _CMD_WIPE)


# ---- служебные ---------------------------------------------------------------------------
@command('colors', 'colors [on|off]',
         'Раскраска текста сообщений: собеседник — зелёный, своё — '
         'красное; без аргумента — текущее состояние',
         aliases=('clr',))
def cmd_colors(ctx, args, ui):
    """colors: цветной вывод on|off."""
    arg = args[0].lower() if args else ''
    if not arg:
        state = ('включена (зелёный/красный)'
                 if ctx.config.data.get('msg_colors') else 'выключена')
        ui.print(f'Раскраска сообщений: {state}. '
                 'Переключение: colors on | colors off')
        return
    if arg in ('on', 'вкл', 'yes', 'да', '1', '+'):
        val = True
    elif arg in ('off', 'выкл', 'no', 'нет', '0', '-'):
        val = False
    else:
        raise CommandError('Использование: colors on|off')
    ctx.config.data['msg_colors'] = val
    ctx.config.save()
    ui.msg_colors = val
    ui.success('Раскраска сообщений: ' + ('включена' if val else 'выключена'))


@command('clear', 'clear', 'Очистить экран', aliases=('cls',), hidden=True)
def cmd_clear(ctx, args, ui):
    """clear: очистить экран (cls/clear)."""
    os.system('cls' if os.name == 'nt' else 'clear')


@command('help', 'help [команда]', 'Справка по командам', aliases=('h', '?'))
def cmd_help(ctx, args, ui):
    """help: справка по командам (без аргументов — список)."""
    if args:
        cmd = registry.get(args[0])
        if cmd is None:
            raise CommandError(f'Неизвестная команда: {args[0]}')
        ui.print(f'{ui.bold(cmd.name)} — {cmd.description}')
        ui.print(f'   Использование: {cmd.usage}')
        if cmd.aliases:
            ui.dim('   Алиасы: ' + ', '.join(cmd.aliases))
        return
    ui.header('tg-cli — команды:')
    rows = [(cmd.usage, cmd.description) for cmd in registry.visible()]
    ui.table(['команда', 'описание'], rows, max_width=52)
    ui.dim('\nПриёмы: кавычки для текста со пробелами; --demo для офлайн-режима.\n'
           '       Tab дополняет команды, '
           'знакомые чаты и файлы: send Али<Tab> → send Алиса/111111111, '
           'file notes<Tab> → file notes.txt/BwACdemo_doc\n       (знакомые '
           'чаты и файлы копятся из updates/watch/chatting)')


@command('exit', 'exit', 'Выход из REPL', aliases=('quit', 'q'), hidden=True)
def cmd_exit(ctx, args, ui):
    """exit: выход из REPL."""
    ui.print('Пока!')
    return False


# ---- токенизация -----------------------------------------------------------------------
def _strip_quotes(token):
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def tokenize(line):
    """Разбить строку ввода на аргументы (учитывая кавычки и пути Windows)."""
    try:
        if os.name == 'nt':
            # posix=False сохраняет обратные слеши в путях C:\...
            tokens = shlex.split(line, posix=False)
            return [_strip_quotes(token) for token in tokens if token and token.strip()]
        return shlex.split(line)
    except ValueError:
        return line.split()


# ---- диспетчер ------------------------------------------------------------------------
def all_command_names():
    """Все имена команд и алиасы (в нижнем регистре, отсортированы)."""
    names = set(registry.commands)
    for cmd in registry.commands.values():
        names.update(alias.lower() for alias in cmd.aliases)
    return sorted(names)


def complete_command_prefix(prefix):
    """Кандидаты для автодополнения: команды, начинающиеся с prefix."""
    prefix = prefix.lower()
    return [name for name in all_command_names() if name.startswith(prefix)]


def resolve_command(name):
    """Поиск команды: точное имя/алиас, иначе уникальный префикс (как в gdb).

    Возвращает (cmd, ambiguous): cmd — найденная команда или None;
    ambiguous — список команд-кандидатов при неоднозначном префиксе.
    """
    cmd = registry.get(name)
    if cmd is not None:
        return cmd, []
    matches = complete_command_prefix(name)
    by_cmd = {}
    for match in matches:
        by_cmd.setdefault(registry.get(match).name, []).append(match)
    if len(by_cmd) == 1:
        return registry.commands[next(iter(by_cmd))], []
    if len(by_cmd) > 1:
        return None, sorted(by_cmd)
    return None, []


# ---- автодополнение чатов (формат 'имя/chat_id') --------------------------------
def _chat_display_name(title, cid):
    """Отображаемое имя чата для автодополнения (пробелы в названии -> '_')."""
    return str(title or cid).replace(' ', '_')


def chat_completions(chats, prefix):
    """Кандидаты 'имя/chat_id' по префиксу.

    Префикс сопоставляется с началом названия (без учёта регистра; пробелы
    в названии уже заменены на '_') или с началом chat_id. Пустой префикс —
    все знакомые чаты; при нескольких совпадениях показываются кандидаты.
    """
    prefix = prefix.lstrip('"\'').lower()
    out = []
    for cid, title in (chats or {}).items():
        disp = _chat_display_name(title, cid)
        if disp.lower().startswith(prefix) or str(cid).startswith(prefix):
            out.append(f'{disp}/{cid}')
    return sorted(out)


def resolve_chat_ref(config, value):
    """Из формата автодополнения 'имя/chat_id' извлечь chat_id.

    Имя сверяется со знакомыми чатами (пробелы в названии -> '_'), поэтому
    случайный текст вида 'отчёт/2024' chat_id'ом не становится. Прочие
    формы (@username, голый id) возвращаются без изменений.
    """
    if '/' not in value:
        return value
    head, _, tail = value.rpartition('/')
    tail = tail.strip()
    if not head or not _looks_like_chat(tail):
        return value
    for cid, title in config.runtime.get_chats().items():
        if _chat_display_name(title, cid).lower() == head.lower():
            return tail
    return value


def complete_chat_arg(config, first_word, token):
    """Кандидаты чатов для аргумента команды first_word.

    None — команда не принимает chat_id (автодополнение не нужно).
    """
    cmd, _amb = resolve_command(first_word)
    if cmd is None or cmd.name not in CHAT_ARG_CMDS:
        return None
    return chat_completions(config.runtime.get_chats(), token)


# ---- автодополнение файлов (формат 'подсказка/file_id') --------------------------
def _file_display_name(hint, fid):
    """Отображаемая подсказка файла (пробелы в имени -> '_')."""
    return str(hint or fid).replace(' ', '_')


def file_completions(files, prefix):
    """Кандидаты 'подсказка/file_id' по префиксу.

    Префикс сопоставляется с началом подсказки (имя файла/тип медиа, без
    учёта регистра; пробелы -> '_') или с началом file_id. Пустой префикс —
    все знакомые файлы; при нескольких совпадениях показываются кандидаты.
    """
    prefix = prefix.lstrip('"\'').lower()
    out = []
    for fid, hint in (files or {}).items():
        disp = _file_display_name(hint, fid)
        if disp.lower().startswith(prefix) or str(fid).lower().startswith(prefix):
            out.append(f'{disp}/{fid}')
    return sorted(out)


def resolve_file_ref(config, value):
    """Из формата автодополнения 'подсказка/file_id' извлечь file_id.

    Подсказка сверяется со знакомыми файлами (пробелы в имени -> '_'),
    поэтому случайный текст вида 'отчёт/2024' file_id'ом не становится.
    Голый file_id (без '/') возвращается без изменений.
    """
    if '/' not in value:
        return value
    head, _, tail = value.rpartition('/')
    tail = tail.strip()
    if not head or not tail or ' ' in tail:
        return value
    for fid, hint in config.runtime.get_files().items():
        if _file_display_name(hint, fid).lower() == head.lower():
            return tail
    return value


def complete_command_arg(config, first_word, token):
    """Кандидаты для аргумента команды first_word.

    Чат-команды — знакомые чаты ('имя/chat_id'); команды с file_id —
    знакомые файлы ('подсказка/file_id'); None — аргумент не дополняется.
    """
    cmd, _amb = resolve_command(first_word)
    if cmd is None:
        return None
    if cmd.name in CHAT_ARG_CMDS:
        return chat_completions(config.runtime.get_chats(), token)
    if cmd.name in FILE_ARG_CMDS:
        return file_completions(config.runtime.get_files(), token)
    return None


def execute(ctx, tokens, ui):
    """Выполнить команду по списку токенов. False → выйти из REPL.
    п185.4: смерть демона в сессии — прозрачный фолбэк на локальный
    UserApi (user.session освобождён), команда повторяется один раз."""
    if not tokens:
        return True
    word = tokens[0]
    cmd, ambiguous = resolve_command(word)
    if cmd is None:
        if ambiguous:
            ui.error(f'Неоднозначная команда "{word}": '
                     f'кандидаты: {", ".join(ambiguous)}')
        else:
            ui.error(f'Неизвестная команда: {word}. Введи "help"')
        return True
    args = tokens[1:]
    if args and cmd.name in CHAT_ARG_CMDS:
        # формат автодополнения 'имя/chat_id' -> голый chat_id
        args[0] = resolve_chat_ref(ctx.config, args[0])
        if cmd.name in CHAT_SECOND_ARG_CMDS and len(args) > 1:
            args[1] = resolve_chat_ref(ctx.config, args[1])
    elif args and cmd.name in FILE_ARG_CMDS:
        # формат автодополнения 'подсказка/file_id' -> голый file_id
        args[0] = resolve_file_ref(ctx.config, args[0])
    def _report(e):
        """Сообщение об ошибке пользователю (CommandError — с
        usage, TelegramError — с кодом, KeyboardInterrupt —
        предупреждение; без изменений с п185.4)."""
        if isinstance(e, CommandError):
            ui.error(e)
            if cmd.usage:
                ui.dim(f'   {cmd.usage}')
        elif isinstance(e, TelegramError):
            code = f' (код {e.error_code})' if e.error_code else ''
            ui.error(f'Telegram API: {e.description}{code}')
        else:                                    # KeyboardInterrupt
            ui.warn('Прервано пользователем')

    result = None
    try:
        result = cmd.handler(ctx, args, ui)
    except DaemonLostError:
        # п185.4 (решение 1): демон умер в сессии — user.session
        # освобождён; прозрачный переключ на локальный UserApi
        # (уведомление) и повтор команды один раз
        try:
            ctx.fallback_from_daemon()
        except CommandError as e:
            ui.error(f'Связь с демоном потеряна, и локальный фолбэк '
                     f'недоступен: {e}')
            return True
        ui.warn('Связь с демоном потеряна (демон умер) — user.session '
                'освобождён; перехожу на локальный UserApi')
        try:
            result = cmd.handler(ctx, args, ui)
        except (CommandError, TelegramError, KeyboardInterrupt) as e:
            _report(e)
    except (CommandError, TelegramError, KeyboardInterrupt) as e:
        _report(e)
    return result is not False

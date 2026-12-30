"""Интерактивный REPL-режим.

Возможности ввода строки:
  * readline (Unix или pyreadline3): история, стрелки, Tab-автодополнение;
  * Windows без readline: свой мини-редактор на msvcrt (Tab, стрелки, история);
  * piped stdin (тесты): обычный input() без редактирования.

Автодополнение работает по первой команде строки: уникальное совпадение
подставляется вместе с пробелом в конце, неоднозначное — показываются
кандидаты (как в gdb). Префиксы команд (`snd` = `send`) распознаёт
диспетчер команд (resolve_command) и в CLI-режиме тоже.
"""

import atexit
import os
import sys

from . import __version__
from .commands import (CHAT_ARG_CMDS, FILE_ARG_CMDS, _user_guard_notice,
                       complete_command_arg, complete_command_prefix,
                       execute, resolve_command, tokenize)
from .config import mask_secret_line, mask_token
from .ui import Colors

BANNER = (
    'tg-cli v{version} — консольный клиент Telegram (Bot API / MTProto)\n'
    'help — список команд, exit — выход. Tab — автодополнение команд, '
    'чатов (send Али<Tab>) и файлов (file отчёт<Tab>); '
    'префиксы работают (wh = whoami).'
)

_HISTORY = []  # для msvcrt-редактора (когда readline недоступен)
_HISTORY_MAX = 500   # потолок msvcrt-бэкенда (readline — полный)


# ---- история ------------------------------------------------------------------------
# История живёт в реестре runtime.db (таблица repl_history — решение
# владельца 2026-12-25; history.txt упразднён). Секреты в историю не
# кладём (п103 уровень 0, п. г; решение владельца 2026-12-23): строки
# маскируются при загрузке (старые записи с токенами) и при записи;
# readline-история переприсваивается в run_repl сразу после ввода строки.
def _load_history_into_list(store):
    """Загрузить историю из реестра в список _HISTORY (msvcrt-бэкенд)."""
    try:
        _HISTORY.extend(
            mask_secret_line(ln.strip())
            for ln in store.history_all() if ln.strip())
    except Exception:
        pass


def _save_history_list(store):
    """Записать список _HISTORY в реестр (полная замена — история
    мала; потолок _HISTORY_MAX, маскировка при записи)."""
    try:
        store.history_sync(
            [mask_secret_line(ln.strip())
             for ln in _HISTORY[-_HISTORY_MAX:] if ln.strip()])
    except Exception:
        pass


# ---- автодополнение (общее для всех backend'ов) -------------------------------------
def _command_matches(text):
    """Кандидаты автодополнения для набранного префикса команды."""
    return complete_command_prefix(text)


# ---- backend 1: readline --------------------------------------------------------------
def _setup_readline(config):
    """Подключить readline/pyreadline3: история (реестр runtime.db,
    таблица repl_history) + Tab-автодополнение."""
    readline = None
    try:
        import readline  # Unix
    except ImportError:
        try:
            import pyreadline3 as readline  # Windows (необязательная зависимость)
        except ImportError:
            return None

    def completer(text, state):
        # Первое слово — команда; аргументы чат-команд — чаты 'имя/id',
        # аргумент file — файлы 'подсказка/file_id'.
        buf = readline.get_line_buffer()
        before = buf[:max(0, len(buf) - len(text))]
        words = before.split()
        if words:
            if len(words) >= 2:
                return None  # дальше первого аргумента не дополняем
            matches = complete_command_arg(config, words[0], text)
        else:
            matches = _command_matches(text)
        if not matches:
            return None
        if state == 0 and len(matches) == 1:
            return matches[0] + ' '  # уникальное совпадение → кандидат + пробел
        return matches[state] if state < len(matches) else None

    readline.set_completer(completer)
    try:
        readline.parse_and_bind('tab: complete')
    except Exception:
        pass

    # История — из реестра (таблица repl_history): загрузка на старте
    # (add_history — best effort: нет API — история просто не
    # загружается), полная запись на выходе (маскировка при записи)
    store = None
    try:
        store = config.runtime
    except Exception:
        pass
    if store is not None:
        try:
            if hasattr(readline, 'add_history'):
                for cmd in store.history_all():
                    readline.add_history(cmd)
        except Exception:
            pass

    def _save():
        try:
            if store is None:
                return
            lines = [readline.get_history_item(i)
                     for i in range(
                         1, readline.get_current_history_length() + 1)]
            store.history_sync([mask_secret_line(ln)
                                for ln in lines if ln and ln.strip()])
        except Exception:
            pass
    atexit.register(_save)
    return readline


# ---- backend 2: Windows без readline (msvcrt-мини-редактор) ---------------------------
def _msvcrt_arg_hint(cmd, config):
    """Подсказка пустого реестра (вместо тишины — откуда берутся
    данные): аргумент file — файлы, чат-команды — чаты. Перенос
    дословный из completer (п153 R0911)."""
    if (cmd.name in FILE_ARG_CMDS
            and not config.runtime.get_files()):
        return ([], 'Знакомых файлов нет: копятся из updates/'
                    'watch/chatting, фото чатов и photo/doc '
                    '(список — files)')
    if (cmd.name in CHAT_ARG_CMDS
            and not config.runtime.get_chats()):
        return ([], 'Знакомых чатов нет: демон наполняет реестр из '
                    'апдейтов/chats; также updates/watch/chatting')
    return None


def _read_line_msvcrt(prompt, config):
    """Строка ввода с Tab/стрелками/историей через msvcrt (editor.py).

    Колбэк дополнения: первое слово — команды; аргумент чат-команд —
    знакомые чаты ('имя/chat_id'), аргумент file — знакомые файлы
    ('подсказка/file_id'); дальше первого аргумента не дополняем.
    """
    from .editor import MsvcrtEditor

    def completer(before, word):
        prev_words = before.split()
        if prev_words:
            if len(prev_words) >= 2:
                return None  # дальше первого аргумента не дополняем
            matches = complete_command_arg(config, prev_words[0], word)
            if matches:
                return matches
            # пустой реестр: вместо тишины подсказка, откуда берутся данные
            cmd, _amb = resolve_command(prev_words[0])
            if cmd is None:
                return None
            return _msvcrt_arg_hint(cmd, config)
        if ' ' in before:
            return None      # ведущие пробелы (' send…') — не дополняем
        return _command_matches(word)

    return MsvcrtEditor().read_line(prompt, completer=completer,
                                    history=_HISTORY)

# ---- REPL ------------------------------------------------------------------------------
def _setup_msvcrt_history(ctx):
    """История msvcrt-редактора из реестра runtime.db (перенос из
    run_repl): store — best effort; при наличии — загрузка в список
    _HISTORY и автосохранение при выходе (atexit)."""
    try:
        store = ctx.config.runtime
    except Exception:
        store = None
    if store is not None:
        _load_history_into_list(store)
        atexit.register(_save_history_list, store)


def _mask_readline_history(readline, line):
    """Секретная строка — замаскировать в истории readline (п103
    уровень 0, п. г): переприсвоение последней записи; нет API —
    best effort (строка останется). Перенос из run_repl."""
    masked = mask_secret_line(line)
    if masked == line:
        return
    try:
        idx = readline.get_current_history_length() - 1
        if idx >= 0:
            readline.set_history_item(idx, masked)
    except Exception:
        pass


def run_repl(ctx, ui):
    """run_repl: цикл REPL — баннер, строка ввода, выполнение команд."""
    ui.print(BANNER.format(version=__version__), Colors.CYAN, Colors.BOLD)
    mode = 'демо (офлайн)' if ctx.demo else 'боевой'
    backend = 'user (MTProto)' if ctx.backend == 'user' else 'bot (Bot API)'
    token = ctx.config.token
    if not ctx.demo and not token and ctx.backend != 'user':
        ui.warn('Токен не задан: login (скрытый ввод), user login '
                'или demo on (офлайн-режим)')
    elif not ctx.demo and ctx.backend != 'user' and token:
        src = ctx.config.token_source
        ui.print(f'Токен загружен ({src}): {mask_token(token)} — '
                 'вход выполнен, login не нужен')
    ui.dim(f'Конфиг: {ctx.config.path} | режим: {mode} | бэкенд: {backend}')
    if ctx.backend == 'user':
        # п185.4: гард п182 — предупреждение конфликта или
        # информационная строка маршрутизации через демона
        _user_guard_notice(ctx, ui)

    readline = _setup_readline(ctx.config)
    # Мини-редактор на msvcrt — только Windows + живая консоль (не pipe).
    use_msvcrt = (readline is None and os.name == 'nt'
                  and sys.stdin.isatty() and sys.stdout.isatty())
    if use_msvcrt:
        _setup_msvcrt_history(ctx)

    while True:
        prompt = 'tg(demo)> ' if ctx.demo else 'tg> '
        try:
            line = (_read_line_msvcrt(prompt, ctx.config) if use_msvcrt
                    else input(prompt))
        except EOFError:
            ui.print('\nПока!')
            break
        except KeyboardInterrupt:
            ui.print('^C  (exit — выход)')
            continue
        if readline is not None:
            # Секретная строка — замаскировать в истории readline
            # (детали — в _mask_readline_history)
            _mask_readline_history(readline, line)
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if not execute(ctx, tokenize(line), ui):
            break

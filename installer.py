#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Установщик tg-cli: install и uninstall (кроссплатформенно, stdlib).

install (решение владельца, п47 PROPOSALS.md):
  1. проверки: Python >= 3.9 (фатально), целостность репозитория
     (main.py, tg_cli/, шаблон), опциональные компоненты — справочно
     (telethon, pyreadline3, PyAV, Piper, faster-whisper — не
     обязательны); keyring (обязательный, п103 уровень 1) — при
     отсутствии установщик ставит зависимости сам (pip install -r
     requirements.txt; решение владельца 2026-12-23);
  2. создание каталога конфига (~/.tg_cli или --config-dir) приватным
     (security.create_private_dir: POSIX 0700, Windows — icacls);
  3. копирование шаблона конфига (config.template.jsonc — под
     контролем версий в репозитории; формат JSONC с комментариями —
     п122) в config.jsonc: шаблон копируется КАК ЕСТЬ (текст) —
     комментарии сохраняются. СУЩЕСТВУЮЩИЙ конфиг никогда
     не перезаписывается;
  4. отчёт о правах каталога конфига и файла;
  5. функциональная проба хранилища секретов (п103 уровень 1,
     запрос владельца 2026-12-23): запись/чтение/удаление тестовой
     записи в keyring — установленного пакета мало, на машине может
     не работать служба хранилища ОС (Windows: Credential Manager;
     Linux: SecretService/KWallet; macOS: Keychain). Сбой — понятная
     ошибка и пути исправления, установка отклоняется;
  6. интерактивная настройка секретов (решение владельца
     2026-12-23): при свежей установке из терминала — описание
     хранения секретов, вопрос режима (bot/user/bot+user), пошаговый
     ввод секретов в keyring (каждый шаг пропускается Enter); без
     терминала или при существующем конфиге — пропуск (команды
     login / user api / secrets set). После ввода секретов —
     первичная аутентификация: вопрос [Y/n] (Enter — да; ключ
     --no-auth — вопрос не задаётся), «да» — существующий
     функционал по режиму (login — проверка токена getMe;
     user login — сессия аккаунта; bot+user — оба). После
     успешного user login — твой ID (из клиента сессии): вопрос,
     внести ли его в конфиг владельцем (owner_id); «нет»/EOF —
     подсказка: где конфиг и как записать ID вручную. В bot-режиме
     ID владельца спрашивают видимым prompt'ом (узнать:
     @userinfobot; Enter — пропуск) — из сессии взять нечего
     (бот-токен знает только бота).
  В режимах с бот-бэкендом (bot/bot+user) после выбора режима —
  предложение харнеса (п132, решение владельца 2026-12-26):
  «Включить харнес? [Y/n]» (Enter — да); «да» — параметры
  endpoint'а: base_url (Enter — дефолт кода: локальный endpoint),
  модель (Enter — плейсхолдер шаблона остаётся: демон при
  enabled=true попросит заполнить), размер контекста админа
  (Enter — дефолт кода); записанное — в секцию harness конфига.
  Демон НЕ запускается автоматически (решение владельца): заполнив
  плейсхолдеры в конфиге (<LLM API URL>, <имя модели>), запусти
  вручную — python main.py agent serve --detach: белый список —
  agent_allow или owner_id в конфиге (п126/п142).
  Токен бота в конфиге не заполняется (п106): его вводят отдельным
  шагом настройки/login (скрытый prompt → keyring).

uninstall:
  1. проверка «демон жив» (client_call status): жив — ОТКАЗ в удалении
     (сначала останови: python main.py agent stop). Консервативно:
     «не жив» только при явном отказе порта (SessionNotRunning);
     любой ответ, auth-отказ или таймаут — на порту что-то есть;
  2. удаление runtime-файлов каталога конфига (config.json*,
      journal.log* с legacy client.log*,
     harness.session* c sidecar'ами SQLite, chat_history.db* c
     sidecar'ами, mcp-config.jsonc* с legacy harness.mcp.json*,
     harness.usage.json*, user.session*,
     history.txt, schedule.json, agentd.offset.json*) и каталогов file_snapshots/, models/
     (голос/TTS);
  3. чистка __pycache__ в репозитории (скрытые каталоги и venv не
     трогаем); каталог репозитория сам не затрагивается — файлы под
     контролем версий и открытые работы остаются (решение владельца);
  4. пустой каталог конфига удаляется.
  Подтверждение — список с размерами и запрос [y/N]; --yes — без запроса;
  --dry-run — только показать план.

Запуск: python installer.py install|uninstall [--config-dir PATH] [--dry-run] [--yes]
"""
import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from tg_cli import __version__, agentd, console, jsonc, security  # noqa: E402  # pylint: disable=wrong-import-position
from tg_cli.commands import CommandError  # noqa: E402  # pylint: disable=wrong-import-position
from tg_cli.config import (DEFAULT_PATH, HARNESS_DEFAULTS, Config,  # pylint: disable=wrong-import-position
                           find_placeholders, harness_config_error)

# п122: шаблон конфига — JSONC (комментарии по ключам)
TEMPLATE_NAME = 'config.template.jsonc'
DEFAULT_CONFIG_DIR = DEFAULT_PATH.parent
MIN_PYTHON = (3, 9)

# Опциональные компоненты: (модуль, назначение) — справочно, не фатально
OPTIONAL_COMPONENTS = (
    ('telethon', 'user-режим (MTProto)'),
    ('pyreadline3', 'история и стрелки в REPL на Windows'),
    ('av', 'кодирование Opus для TTS (PyAV)'),
    ('piper_tts', 'синтез речи (Piper)'),
    ('faster_whisper', 'распознавание голосовых сообщений'),
)

# Runtime-файлы/каталоги в каталоге конфига — удаляются при uninstall
# (ничто из этого не под контролем версий; каталог репозитория не трогаем)
# chat_history.db* — история чатов + sidecar'ы -wal/-shm (фикс
# 2026-12-21: не покрывалась — после uninstall оставалась полная
# история чатов); mcp-config.jsonc* и легаси harness.mcp.json* —
# кэш отложенных тулов MCP (фикс 2026-12-21: не покрывалась — кэш
# оставался на диске; п124 2026-12-26: переименование в
# mcp-config.jsonc, старое имя чистится как легаси);
# runtime.db* — реестр рантайм-данных (п108 клиент; п108.2 —
# демон-писатель: баны/незнакомцы/очередь/расписание); schedule.json,
# client.log*, harness.usage.json*, agentd.offset.json* — легаси
# (перенесено в runtime.db / журнал переименован в journal.log —
# решение владельца 2026-12-25; файлы остаются только на старых
# установках, чистятся при uninstall)
RUNTIME_FILE_GLOBS = ('config.json*', 'logs.jsonl*', 'journal.log*',
                      'client.log*',
                      'harness.session*',
                      'chat_history.db*', 'mcp-config.jsonc*',
                      'harness.mcp.json*',
                      'user.session*', 'history.txt', 'schedule.json',
                      'harness.usage.json*', 'agentd.offset.json*',
                      'runtime.db*')
RUNTIME_DIRS = ('file_snapshots', 'models')

# Чистка __pycache__ в репозитории: в эти каталоги не спускаемся
# (точка версии, виртуальные окружения — чужая зона, не наше)
_PRUNE_WALK = ('venv', 'node_modules')


def _fmt_size(n):  # pylint: disable=inconsistent-return-statements
    """Человекочитаемый размер байтов."""
    if n < 1024:
        return f'{n} Б'
    for unit in ('КБ', 'МБ', 'ГБ'):
        n /= 1024
        if n < 1024 or unit == 'ГБ':
            return f'{n:.1f} {unit}'


def check_python():
    """(ok, detail): Python >= 3.9 (README «Требования»)."""
    ver = '.'.join(map(str, sys.version_info[:3]))
    need = '.'.join(map(str, MIN_PYTHON))
    ok = sys.version_info >= MIN_PYTHON
    return ok, (f'{ver} (нужен {need}+)' if ok
                else f'{ver} — старая версия (нужен {need}+)')


def check_optional_components():
    """Опциональные компоненты: [(модуль, назначение, установлен?)].

    find_spec — без импорта (тяжёлые пакеты не трогаем).
    """
    res = []
    for mod, purpose in OPTIONAL_COMPONENTS:
        try:
            has = importlib.util.find_spec(mod) is not None
        except (ImportError, ValueError):
            has = False
        res.append((mod, purpose, has))
    return res


def check_keyring():
    """keyring — ОБЯЗАТЕЛЬНАЯ зависимость (п103 уровень 1, решение
    владельца 2026-12-23: секреты хранятся только в keyring ОС):
    (установлен?, описание)."""
    try:
        has = importlib.util.find_spec('keyring') is not None
    except (ImportError, ValueError):
        has = False
    return has, ('установлен' if has else
                 'не установлен — обязательная зависимость (п103 '
                 'уровень 1): pip install keyring')


def install_dependencies():
    """Автоустановка обязательных зависимостей: pip install -r
    requirements.txt (единственный источник правды; сейчас — keyring).
    Решение владельца 2026-12-23: установщик ставит зависимости сам —
    сценарий обновления git pull → installer.py install →
    migrate_secrets.py, без отдельного шага pip. Возвращает (ok,
    описание)."""
    req = REPO_DIR / 'requirements.txt'
    cmd = [sys.executable, '-m', 'pip', 'install', '-r', str(req)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False,
                           encoding='utf-8', errors='replace', timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f'pip не запускается: {e}'
    if r.returncode != 0:
        tail = [ln for ln in (r.stderr or r.stdout or '').splitlines()
                if ln.strip()]
        return False, (('pip: ' + tail[-1]) if tail
                       else f'pip: код выхода {r.returncode}')
    return True, 'установлены (pip install -r requirements.txt)'


def _keyring_fix_hint(err):
    """Понятное описание сбоя хранилища секретов + пути исправления
    по ОС (после установки, п103 уровень 1; запрос владельца
    2026-12-23: если keyring не работает из-за отсутствия служб
    системы — понятная ошибка и пути исправления)."""
    plat = sys.platform
    if plat == 'win32':
        os_hint = ('Windows: служба «Учетные данные» (Credential'
                   ' Manager, VaultSvc) должна работать — services.msc;\n'
                   '         панель: control.exe /name'
                   ' Microsoft.CredentialManager')
    elif plat == 'darwin':
        os_hint = ('macOS: Keychain (Keychain Access); если хранилище'
                   ' заблокировано — security unlock-keychain,\n'
                   '         если повреждено — пересоздать login'
                   ' keychain')
    else:
        os_hint = ('Linux: нужен SecretService/KWallet через dbus-сессию'
                   ' (запущенные gnome-keyring-daemon\n'
                   '         или kwalld); на headless-сервере без'
                   ' сессионной шины — файловый бэкенд'
                   ' (keyrings.cryptfile)')
    return (f'хранилище секретов не работает: {err}\n'
            f'         Пути исправления:\n{os_hint}\n'
            '         Диагностика: python -m keyring --list-backends')


def check_keyring_store():
    """Функциональная проба хранилища секретов — ПОСЛЕ установки
    (п103 уровень 1): пакета keyring недостаточно — на машине может
    отсутствовать или не работать служба хранилища ОС. Проба:
    запись/чтение/удаление тестовой записи. Возвращает (ok,
    описание); при сбое — понятная ошибка и пути исправления."""
    from tg_cli.secrets_store import default_store
    store = default_store()
    probe = 'installer_probe'   # поле вне реестра SECRET_FIELDS
    val, err = None, None
    try:
        store.set(probe, 'probe-ok')
        val = store.get(probe)
    except Exception as e:
        err = e
    finally:
        try:
            store.delete(probe)
        except Exception:
            pass   # best-effort: тестовая запись, чистка не критична
    if err is not None:
        return False, _keyring_fix_hint(err)
    if val != 'probe-ok':
        return False, _keyring_fix_hint(
            RuntimeError(f'чтение вернуло {val!r} вместо тестовой записи'))
    return True, 'работает (запись/чтение/удаление тестовой записи)'


def _ask_mode():
    """Режим использования (решение владельца 2026-12-23):
    bot/user/bot+user; Enter — bot. Возвращает 'bot'|'user'|'both'."""
    while True:
        ans = input('  Режим? 1) bot  2) user  3) bot+user'
                    ' (Enter — bot): ').strip().lower()
        if ans in ('', '1', 'bot'):
            return 'bot'
        if ans in ('2', 'user'):
            return 'user'
        if ans in ('3', 'bot+user'):
            return 'both'
        print('    Введи 1, 2 или 3 (Enter — bot)')


def _offer_harness(cfg):
    """Предложение харнеса в режимах с бот-бэкендом (п132, решение
    владельца 2026-12-26): «Включить харнес? [Y/n]» (Enter — да);
    «да» — параметры endpoint'а: base_url (Enter — дефолт кода:
    локальный endpoint, аудит п73 — дефолт не уводит данные чатов на
    внешний endpoint), модель (Enter — плейсхолдер шаблона остаётся:
    демон при enabled=true попросит заполнить — решение владельца),
    размер контекста админа, токенов (Enter — дефолт кода).
    Записанное — в секцию harness конфига (хирургическая запись:
    комментарии JSONC целы, п122). EOF/прерывание — аккуратный
    пропуск (харнес не включён)."""
    print()
    print('  == Харнес (LLM-ассистент демона) ==')
    print('  Харнес — LLM-ассистент внутри демона: ходы в чат, сессии,')
    print('  инструменты. Endpoint — OpenAI-совместимый; ключ'
          " endpoint'а — keyring (secrets set harness.api_key).")
    try:
        while True:
            ans = input('  Включить харнес? [Y/n]: ').strip().lower()
            if ans in ('', 'y', 'yes', 'д', 'да'):
                break
            if ans in ('n', 'no', 'н', 'нет'):
                print('    пропущено: харнес выключен — секцию harness'
                      ' заполни в конфиге при необходимости')
                return
            print('    Введи y или n (Enter — да)')
        url = input(f'  base_url — OpenAI-совместимый endpoint'
                    f' (Enter — {HARNESS_DEFAULTS["base_url"]}): ')
        mdl = input('  model — имя модели (обязательно при enabled=true;'
                    ' Enter — оставить плейсхолдер шаблона): ')
        ctx = input(f'  размер контекста админа, токенов'
                    f' (Enter — '
                    f'{HARNESS_DEFAULTS["context_tokens_admin"]}): ')
        while ctx.strip():
            try:
                if int(ctx.strip()) <= 0:
                    raise ValueError
                break
            except ValueError:
                print('    должно быть целым положительным числом —'
                      ' введи ещё раз')
                ctx = input('  размер контекста админа, токенов: ')
        h = cfg.data.get('harness')
        if not isinstance(h, dict):      # битая секция — новая
            h = {}
            cfg.data['harness'] = h
        h['enabled'] = True
        h['base_url'] = url.strip() or HARNESS_DEFAULTS['base_url']
        if mdl.strip():
            h['model'] = mdl.strip()
        h['context_tokens_admin'] = (
            int(ctx.strip()) if ctx.strip()
            else HARNESS_DEFAULTS['context_tokens_admin'])
        cfg.save()
    except (EOFError, KeyboardInterrupt):
        print()
        print('    ввод недоступен/прерван — харнес не включён;'
              ' секцию harness заполни в конфиге позже')
        return
    print('    Харнес включён — секция harness в конфиге')
    err = harness_config_error(cfg.data.get('harness'))
    if err:
        print(f'    [!!] {err}')
        print('         демон не стартует с этой записью — заполни'
              ' конфиг и перезапусти демона')


def _setup_bot_token(cfg):
    """Шаг «токен бота»: скрытый ввод → keyring (set_token).
    Enter — пропуск. Возвращает True, если сохранён."""
    import getpass

    from tg_cli.api import sanitize_secret
    from tg_cli.secrets_store import SecretError

    val = sanitize_secret(getpass.getpass(
        '  Токен бота (@BotFather, скрытый ввод)'
        ' (Enter — пропустить): '))
    if not val:
        print('    пропущено: токен не задан — потом команда login')
        return False
    try:
        cfg.set_token(val)
    except SecretError as e:
        print(f'    keyring: {e} — токен не сохранён')
        return False
    print('    Токен сохранён в keyring. Проверка: whoami (getMe)')
    return True


def _setup_user_api(cfg):
    """Шаг «api_id/api_hash» (my.telegram.org) → keyring; каждый
    пропускается. Телефон не спрашиваем (его спросит user login)."""
    import getpass

    from tg_cli.api import sanitize_secret
    from tg_cli.secrets_store import SecretError

    api_id = sanitize_secret(input(
        '  api_id (my.telegram.org → API development'
        ' tools; Enter — пропустить): '))
    while api_id and not api_id.isdigit():
        api_id = sanitize_secret(input(
            '  api_id должен быть целым числом — введи ещё'
            ' раз (Enter — пропустить): '))
    api_hash = sanitize_secret(getpass.getpass(
        '  api_hash (скрытый ввод;'
        ' Enter — пропустить): '))
    if not api_id and not api_hash:
        print('    пропущено: потом команда user api (телефон'
              ' спросит user login)')
        return
    try:
        if api_id and api_hash:
            cfg.set_user_api(int(api_id), api_hash)
        elif api_id:
            cfg.set_secret('user_api_id', api_id)
        else:
            cfg.set_secret('user_api_hash', api_hash)
    except SecretError as e:
        print(f'    keyring: {e} — реквизиты не сохранены')
        return
    print('    Реквизиты сохранены в keyring. Телефон спросит'
          ' user login')


def secrets_setup(cfg):
    """Интерактивная настройка секретов (решение владельца
    2026-12-23): 1) описание хранения; 2) режим (bot/user/bot+user);
    3) пошаговый ввод секретов → keyring. Каждый шаг пропускается
    Enter; режим пишется в конфиг (backend, user_login_enabled).
    В режимах с бот-бэкендом после выбора режима — предложение
    харнеса (_offer_harness, п132)."""
    print()
    print('  == Настройка секретов (п103 уровень 1) ==')
    print('  Как хранятся секреты:')
    print('    - только в keyring ОС, сервис "tg-harness":')
    print('      Windows — Credential Manager; macOS — Keychain;')
    print('      Linux — SecretService/KWallet;')
    print('    - конфиг секретов не содержит (полей в схеме нет,'
          ' п106);')
    print('    - ввод скрытый (пароль не эхо); идентификаторы')
    print('      (api_id, телефон) — видимый prompt;')
    print('    - пароль Telegram (2FA) не хранится нигде;')
    print('    - управление: login / user api / secrets list|set|delete.')

    mode = _ask_mode()
    if mode == 'bot':
        note = ('bot — Bot API (демон и CLI под ботом;'
                ' user-клиент демона выключен)')
        cfg.set_backend('bot')
        cfg.data['user_login_enabled'] = False
    elif mode == 'user':
        note = ('user — аккаунт (MTProto): CLI под аккаунтом;'
                ' user-клиент демона включён')
        cfg.set_backend('user')
        cfg.data['user_login_enabled'] = True
    else:
        note = ('bot+user — dual: CLI под ботом;'
                ' user-клиент демона включён')
        cfg.set_backend('bot')
        cfg.data['user_login_enabled'] = True
    cfg.save()
    print(f'  Режим: {note}')

    if mode in ('bot', 'both'):
        _offer_harness(cfg)   # п132: предложение харнеса (бот-бэкенд)
    if mode == 'user':
        print('  Примечание: поллинг демона — Bot API, токен нужен'
              ' (пропуск — без демона, CLI только под аккаунтом)')
    _setup_bot_token(cfg)
    if mode in ('user', 'both'):
        _setup_user_api(cfg)
    print()
    return mode


def _run_cli_command(cfg_path, argv):
    """Выполнить существующую CLI-команду in-process — тот же путь,
    что и запуск команды в терминале (cli.main): Config → Context →
    UI → execute. Ошибки команд обработает execute (CommandError/
    TelegramError/KeyboardInterrupt — печать и продолжение).
    Возвращает Context — вызывающему может понадобиться состояние
    сессии (user login при успехе кладёт подключённый клиент в
    ctx._api)."""
    from tg_cli.commands import Context, execute
    from tg_cli.ui import UI

    cfg = Config(str(cfg_path))
    ui = UI(force_color=False)
    ui.msg_colors = bool(cfg.data.get('msg_colors', True))
    ctx = Context(cfg)
    ctx.ui = ui
    print(f'  > tg-cli {" ".join(argv)}')
    execute(ctx, argv, ui)
    return ctx


def _offer_primary_auth(cfg_path, mode):
    """Первичная аутентификация после ввода секретов (решение
    владельца 2026-12-23): вопрос [Y/n] (Enter — да). «Да» —
    существующий функционал по режиму: login (проверка токена бота
    через getMe; если токена нет — скрытый prompt), user login
    (сессия аккаунта: телефон, код из Telegram, 2FA-пароль).
    bot+user — оба. В bot-режиме после login — ID владельца
    видимым prompt'ом (решение владельца 2026-12-26, п127): из
    сессии взять нечего, бот-токен знает только бота.
    EOF/KeyboardInterrupt обрабатывает вызывающий."""
    print()
    print('  == Первичная аутентификация ==')
    if mode == 'user':
        what = ('user login — вход под аккаунтом (телефон, код из '
                'Telegram, 2FA-пароль при необходимости)')
    elif mode == 'both':
        what = ('login — проверка токена бота (getMe); user login — '
                'вход под аккаунтом (телефон, код, 2FA)')
    else:
        what = 'login — проверка токена бота (getMe)'
    print(f'  Что будет: {what}')
    while True:
        ans = input('  Провести первичную аутентификацию? [Y/n]: ')
        ans = ans.strip().lower()
        if ans in ('', 'y', 'yes', 'д', 'да'):
            break
        if ans in ('n', 'no', 'н', 'нет'):
            print('    пропущено: потом login / user login')
            return
        print('    Введи y или n (Enter — да)')
    if mode == 'user':
        ctx = _run_cli_command(cfg_path, ['user', 'login'])
        _offer_owner_id(cfg_path, ctx)
        return
    _run_cli_command(cfg_path, ['login'])
    if mode == 'both':
        ctx = _run_cli_command(cfg_path, ['user', 'login'])
        _offer_owner_id(cfg_path, ctx)
    elif mode == 'bot':
        # bot-режим: из сессии ID не взять (бот-токен знает только
        # бота) — ID владельца спросим видимым prompt'ом (п127)
        _offer_owner_id_manual(cfg_path)


def _offer_owner_id(cfg_path, ctx):
    """ID владельца после успешного user login (решение владельца
    2026-12-23): ID берём из клиента сессии (ctx._api — его кладёт
    user login; второе подключение не нужно), потом спрашиваем,
    внести ли его в конфиг владельцем (owner_id). «Да» — записываем,
    если поле не задано (задан другой ID — пометка, без изменений);
    «нет»/EOF — подсказка: где конфиг и как записать ID вручную.
    Логин не удался — пометка (ID не получен). Хвост вопроса —
    общий с bot-режимом (_ask_write_owner_id)."""
    api = getattr(ctx, '_api', None)
    me = None
    if api is not None and hasattr(api, 'get_me_quiet'):
        try:
            me = api.get_me_quiet()
        except Exception:
            me = None
        finally:
            try:
                api.close()   # идемпотентно; сессия уже на диске
            except Exception:
                pass
    if not isinstance(me, dict) or not me.get('id'):
        print('  [note] user login не удался — ID владельца не получен:'
              ' добавь его вручную позже (owner_id в конфиге)')
        return
    uid = str(me['id'])
    who = me.get('first_name') or ''
    uname = me.get('username') or ''
    tail = ' '.join(p for p in (who, f'(@{uname})' if uname else '') if p)
    print(f'  Твой ID: {uid}' + (f' ({tail})' if tail else ''))
    _ask_write_owner_id(cfg_path, uid)


def _offer_owner_id_manual(cfg_path):
    """ID владельца в bot-режиме (решение владельца 2026-12-26, п127):
    из сессии взять нечего — бот-токен знает только бота (Telegram не
    раскрывает боту ID его владельца), ID спрашиваем видимым
    prompt'ом (узнать: @userinfobot); Enter — пропуск. Дальше — тот
    же консервативный хвост, что в user-режиме (_ask_write_owner_id).
    Остатки вставки терминала очищаются (sanitize_secret, п125)."""
    from tg_cli.api import sanitize_secret

    try:
        uid = sanitize_secret(input('  Твой числовой ID Telegram'
                                    ' (узнать: @userinfobot;'
                                    ' Enter — пропустить): '))
        while uid and not uid.isdigit():
            print('    ID должен быть числом — введи ещё раз'
                  ' (Enter — пропустить)')
            uid = sanitize_secret(input('  Твой ID: '))
    except (EOFError, KeyboardInterrupt):
        print()
        print('    ввод недоступен/прерван — ID владельца не введён;'
              ' добавь его вручную позже (owner_id в конфиге)')
        return
    if not uid:
        print('    пропущено: owner_id не задан — впиши свой ID в'
              ' конфиг позже ("owner_id": "<ID>"); с заданным'
              ' owner_id демон стартует (белый список — владелец)')
        return
    print(f'  Твой ID: {uid}')
    _ask_write_owner_id(cfg_path, uid)


def _ask_write_owner_id(cfg_path, uid):
    """Хвост вопроса о владельце (общий для user- и bot-режимов):
    «Внести в конфиг владельцем? [Y/n]» — «да» записывает ID в
    owner_id, если поле не задано (задан другой ID — пометка, без
    изменений; дубль — пометка); «нет»/EOF — подсказка: где конфиг и
    как записать ID вручную."""
    def _manual_hint():
        print(f'    Подсказка: конфиг — {cfg_path};')
        print('    открой его в редакторе, найди поле "owner_id",')
        print(f'    впиши свой ID строкой, например: "owner_id":'
              f' "{uid}"; сохрани и перезапусти')
        print('    демона (agent stop → agent serve).')

    try:
        while True:
            ans = input('  Внести в конфиг владельцем? [Y/n]: ').strip().lower()
            if ans in ('', 'y', 'yes', 'д', 'да'):
                break
            if ans in ('n', 'no', 'н', 'нет'):
                _manual_hint()
                return
            print('    Введи y или n (Enter — да)')
    except (EOFError, KeyboardInterrupt):
        print()
        print('    ввод недоступен/прерван — ID в конфиг не внесён;')
        _manual_hint()
        return
    cfg = Config(str(cfg_path))
    cur = cfg.owner_id
    if cur == uid:
        print(f'    ID {uid} уже в owner_id — без изменений')
        return
    if cur:
        # п107: поле одно — чужое значение не трогаем (консервативно)
        print(f'    owner_id уже задан ({cur}) — без изменений;'
              f' поменяй вручную при необходимости ({cfg_path})')
        return
    cfg.data['owner_id'] = uid
    cfg.save()
    print(f'    ID {uid} добавлен в owner_id ({cfg_path})')


def check_repo(repo_dir):
    """Целостность репозитория: список отсутствующих элементов."""
    missing = []
    for name, want_dir in (('main.py', False), ('tg_cli', True),
                           (TEMPLATE_NAME, False)):
        p = repo_dir / name
        if (p.is_dir() if want_dir else p.is_file()):
            continue
        missing.append(name)
    return missing


def load_template(repo_dir):
    """Шаблон конфига из репозитория (JSONC — п122). ValueError/
    OSError — на мусоре."""
    p = repo_dir / TEMPLATE_NAME
    try:
        raw = jsonc.loads(p.read_text(encoding='utf-8-sig'))
    except jsonc.JsoncError as e:
        raise ValueError(f'{TEMPLATE_NAME} — битый JSONC: {e}') from None
    if not isinstance(raw, dict):
        raise ValueError(f'{TEMPLATE_NAME} — не JSON-объект')
    return raw


def _install_keyring_check(dry_run):
    """Проверка keyring: установлен — ok; отсутствует — ставлю
    обязательные зависимости (решение владельца 2026-12-23: сценарий
    обновления без отдельного шага pip). Перенос дословный из
    do_install. Возвращает код возврата (0/1)."""
    ok, detail = check_keyring()
    if ok:
        print(f'  [ok] keyring (хранилище секретов ОС): {detail}')
        return 0
    if dry_run:
        print('  [dry-run] keyring не установлен — реальная установка'
              ' поставила бы зависимости (pip install -r '
              'requirements.txt)')
        return 0
    # Обязательная зависимость отсутствует — установщик ставит
    # сам (решение владельца 2026-12-23: сценарий обновления без
    # отдельного шага pip)
    print('  [!!] keyring не установлен — ставлю обязательные'
          ' зависимости: pip install -r requirements.txt')
    dep_ok, dep_detail = install_dependencies()
    if not dep_ok:
        print(f'  [FAIL] зависимости не установлены: {dep_detail}')
        print('  [FAIL] установка отклонена: keyring — обязательная'
              ' зависимость (п103 уровень 1). Вручную:'
              ' pip install keyring')
        return 1
    ok, detail = check_keyring()
    if not ok:
        print('  [FAIL] установка отклонена: keyring не обнаружен и'
              ' после установки зависимостей. Вручную:'
              ' pip install keyring')
        return 1
    print(f'  [ok] keyring (хранилище секретов ОС): {detail}')
    return 0


def _install_repo_check(repo_dir):
    """Полнота репозитория + опциональные компоненты + валидация
    шаблона (JSONC — п122). Перенос дословный из do_install.
    Возвращает код возврата (0/1)."""
    missing = check_repo(repo_dir)
    if missing:
        print(f'  [FAIL] репозиторий неполон: {", ".join(missing)}')
        return 1
    print(f'  [ok] репозиторий: main.py, tg_cli/, {TEMPLATE_NAME}')
    for mod, purpose, has in check_optional_components():
        mark = 'ok' if has else '!!'
        tail = '' if has else ' (не установлен — опционально)'
        print(f'  [{mark}] {mod} — {purpose}{tail}')
    try:
        load_template(repo_dir)   # валидация шаблона (JSONC — п122)
    except (OSError, ValueError) as e:
        print(f'  [FAIL] шаблон конфига: {e}')
        return 1
    return 0


def _install_create_config(config_dir, repo_dir, dry_run):
    """Конфиг: есть — НЕ перезаписан; dry-run — отчёт; иначе создание
    из шаблона (п122: копируется КАК ЕСТЬ — комментарии JSONC
    сохраняются). Перенос дословный из do_install. Возврат
    (cfg_path, fresh, rc) — rc=1 при неудаче."""
    # п122 (решение Д1): конфиг — config.jsonc (JSONC)
    cfg_path = config_dir / 'config.jsonc'
    fresh = False
    if cfg_path.exists():
        print(f'  [ok] конфиг уже есть: {cfg_path} — НЕ перезаписан')
    elif dry_run:
        print(f'  [dry-run] создан каталог и скопирован шаблон: {cfg_path}')
    else:
        try:
            security.create_private_dir(config_dir)
            tmp = config_dir / (cfg_path.name + '.tmp')
            # п122: шаблон копируется КАК ЕСТЬ (текст) — комментарии
            # JSONC сохраняются (не json.dump разобранного словаря)
            with open(repo_dir / TEMPLATE_NAME, encoding='utf-8-sig',
                      newline='') as src:
                tpl_text = src.read()
            with open(tmp, 'w', encoding='utf-8', newline='') as f:
                f.write(tpl_text)
            security.harden_file(tmp)
            tmp.replace(cfg_path)
            security.harden_file(cfg_path)
        except OSError as e:
            print(f'  [FAIL] не удалось создать конфиг: {e}')
            return cfg_path, False, 1
        print(f'  [ok] конфиг создан из шаблона: {cfg_path}')
        fresh = True
    return cfg_path, fresh, 0


def _install_placeholders(cfg_path):
    """Плейсхолдеры в конфиге (п72): что заполнить перед запуском —
    проверяем свеже скопированный и уже существующий конфиг. Перенос
    дословный из do_install. Возврат списка плейсхолдеров."""
    found = []
    if cfg_path.is_file():
        try:
            # JSONC (п122): json.loads не терпит комментариев
            found = find_placeholders(
                jsonc.loads(cfg_path.read_text(encoding='utf-8-sig')))
        except (OSError, ValueError):
            found = []
        if found:
            print(f'  [!!] плейсхолдеры в конфиге: {", ".join(found)}'
                  ' — заполни перед запуском')
    return found


def _install_store_probe(config_dir, dry_run):
    """Права (best-effort отчёт) + функциональная проба хранилища
    секретов (п103 уровень 1, запрос владельца 2026-12-23): пакета
    keyring мало — на машине может не работать служба хранилища ОС.
    Dry-run — пропуск (без изменений). Перенос дословный из
    do_install. Возвращает код возврата (0/1)."""
    # Права: best-effort отчёт (полноценный аудит — на старте клиента)
    if config_dir.is_dir():
        for prob in security.check_permissions(config_dir):
            print(f'  [!!] права: {prob}')
    if dry_run:
        print('  [dry-run] проба keyring пропущена (без изменений)')
        return 0
    ok, detail = check_keyring_store()
    print(f'  [{"ok" if ok else "FAIL"}] keyring (проба хранилища): '
          f'{detail}')
    if not ok:
        print('  [FAIL] установка не завершена: без рабочего'
              ' хранилища секретов демон не стартует (п103\n'
              '         уровень 1). Конфиг оставлен — после'
              ' исправления keyring запусти install повторно.')
        return 1
    return 0


def _install_secrets_setup(cfg_path, fresh, dry_run, no_auth):
    """Интерактивная настройка секретов (решение владельца
    2026-12-23): при свежей установке из терминала — описание
    хранения, режим (bot/user/bot+user), пошаговый ввод в keyring;
    без терминала или при существующем конфиге — пропуск. Перенос
    дословный из do_install."""
    if dry_run:
        print('  [dry-run] настройка секретов пропущена (без изменений)')
    elif not fresh:
        print('  [note] конфиг уже есть — секреты настроены; измени:'
              ' login / user api / secrets set')
    elif not sys.stdin.isatty():
        print('  [note] нет терминала — настройка секретов пропущена:'
              ' login / user api / secrets set')
    else:
        try:
            mode = secrets_setup(Config(str(cfg_path)))
        except EOFError:
            #stdin может «звонить» терминалом, но ввода не давать (пайп,
            #служба, NUL) — пропускаем настройку без падения
            print('  [note] ввод недоступен — настройка секретов '
                  'пропущена: login / user api / secrets set')
        except KeyboardInterrupt:
            print()
            print('  [note] настройка прервана — секреты потом: login /'
                  ' user api / secrets set')
        else:
            if no_auth:
                print('  [note] --no-auth: первичная аутентификация '
                      'пропущена (потом: login / user login)')
            else:
                try:
                    _offer_primary_auth(cfg_path, mode)
                except EOFError:
                    print('  [note] ввод недоступен — аутентификация '
                          'пропущена: login / user login')
                except KeyboardInterrupt:
                    print()
                    print('  [note] аутентификация прервана: login / '
                          'user login')


def _install_next_steps(cfg_path, found):
    """Подсказки «далее»: плейсхолдеры (п132 — шаг харнеса мог
    заполнить их заново), запуск демона, белый список (п130/п142:
    только конфиг — owner_id достаточно для запуска демона;
    п142: флаги --allow/--open удалены). Перенос дословный из
    do_install."""
    # п132: шаг харнеса мог заполнить плейсхолдеры секции harness —
    # подсказка «далее» следует актуальному состоянию конфига
    if cfg_path.is_file():
        try:
            found = find_placeholders(
                jsonc.loads(cfg_path.read_text(encoding='utf-8-sig')))
        except (OSError, ValueError):
            pass
    print('  далее:')
    if found:
        print('    1. заполни плейсхолдеры в config.jsonc: '
              + ', '.join(found)
              + ' (токен и api_key — командами login / secrets set:'
              ' хранятся в keyring, не в конфиге)')
    else:
        print('    1. токен бота: команда login (скрытый ввод,'
              ' хранится в keyring); harness: секция в config.jsonc'
              ' (base_url, model) при enabled: true, ключ endpoint\'а —'
              ' secrets set harness.api_key')
    # задан (owner_id / agent_allow) — простая команда; не задан —
    # подсказка вписать owner_id
    try:
        cfg = Config(str(cfg_path))
        whitelisted = bool(cfg.owner_id) or bool(cfg.agent_allow)
    except Exception:      # Config терпим к битому файлу — но не падаем
        whitelisted = False
    if whitelisted:
        print('    2. запусти демона: python main.py agent serve --detach')
    else:
        print('    2. запусти демона: python main.py agent serve --detach'
              ' — белый список не задан: впиши owner_id (или'
              ' agent_allow) в config.jsonc')


def do_install(config_dir, repo_dir=REPO_DIR, dry_run=False, no_auth=False):
    """Установка. Возвращает код возврата (0 — успех)."""
    print(f'Установщик tg-cli v{__version__}: install')
    ok, detail = check_python()
    print(f'  [{"ok" if ok else "FAIL"}] Python: {detail}')
    if not ok:
        return 1
    # Шаги — в хелперах (перенос дословный); rc — код возврата шага
    rc = _install_keyring_check(dry_run)
    if rc:
        return rc
    rc = _install_repo_check(repo_dir)
    if rc:
        return rc
    cfg_path, fresh, rc = _install_create_config(config_dir, repo_dir,
                                                 dry_run)
    if rc:
        return rc
    found = _install_placeholders(cfg_path)
    rc = _install_store_probe(config_dir, dry_run)
    if rc:
        return rc
    _install_secrets_setup(cfg_path, fresh, dry_run, no_auth)
    _install_next_steps(cfg_path, found)
    return 0


def daemon_status(config_dir):
    """Жив ли демон: (alive, detail).

    Консервативно (решение владельца: жив — отказ в удалении): «не
    жив» только при явном отказе порта (SessionNotRunning). Любой
    другой исход — ответ демона, auth-отказ, таймаут, мусор — на
    порту что-то есть: считаем живым.
    """
    # п122: config.jsonc (прежнее имя config.json не поддерживается —
    # миграция выполнена, код удалён)
    cfg_path = config_dir / 'config.jsonc'
    try:
        cfg = Config(str(cfg_path))
    except Exception as e:  # Config терпим к битому файлу, но на всякий
        return True, f'конфиг не читается ({e}) — консервативно жив'
    try:
        resp = agentd.client_call(cfg, 'status', timeout=5.0)
        return True, f'демон отвечает (pid {resp.get("pid")})'
    except agentd.SessionNotRunning:
        return False, 'порт отказал — демон не запущен'
    except CommandError as e:
        return True, f'на порту {cfg.agent_port} что-то есть: {e}'
    except Exception as e:
        return True, f'проверка дала неожиданный ответ ({e}) — консервативно жив'


def _dir_size(path):
    """Суммарный размер файлов каталога (рекурсивно)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


def _uninstall_config_targets(config_dir):
    """Runtime-цели каталога конфига (перенос дословный из
    collect_uninstall_targets): runtime-файлы (glob'ы) + каталоги
    file_snapshots/ и models/."""
    targets = []
    if config_dir.is_dir():
        for pat in RUNTIME_FILE_GLOBS:
            for p in sorted(config_dir.glob(pat)):
                if p.is_file():
                    try:
                        size = p.stat().st_size
                    except OSError:
                        size = 0
                    targets.append((p, size, 'file'))
        for name in RUNTIME_DIRS:
            d = config_dir / name
            if d.is_dir():
                targets.append((d, _dir_size(d), 'dir'))
    return targets


def _uninstall_repo_targets(repo_dir):
    """__pycache__-цели репозитория (перенос дословный из
    collect_uninstall_targets): скрытые каталоги и venv не трогаем."""
    targets = []
    if repo_dir.is_dir():
        for root, dirs, _files in os.walk(repo_dir):
            keep = []
            for d in dirs:
                if d.startswith('.') or d in _PRUNE_WALK:
                    continue  # .git, .venv и прочее — не наше
                if d == '__pycache__':
                    p = Path(root) / d
                    targets.append((p, _dir_size(p), 'dir'))
                else:
                    keep.append(d)
            dirs[:] = keep
    return targets


def collect_uninstall_targets(config_dir, repo_dir):
    """Что удалить: [(путь, размер_байт, 'file'|'dir')].

    Каталог конфига: runtime-файлы (glob'ы) + каталоги file_snapshots/
    и models/. Репозиторий: __pycache__ (скрытые каталоги и venv не
    трогаем). Файлы под контролем версий не затрагиваются.
    """
    targets = []
    targets.extend(_uninstall_config_targets(config_dir))
    targets.extend(_uninstall_repo_targets(repo_dir))
    return targets


def _purge_keyring_records():
    """Вычистить секретные записи сервиса tg-harness из keyring
    (п103 уровень 1, решение владельца 2026-12-23: purge при
    uninstall). Best-effort: сбой/отсутствие keyring — отчёт,
    удаление файлов не отменяем."""
    try:
        from tg_cli.secrets_store import SecretError, default_store
        n = default_store().purge()
        print(f'  [ok] keyring: purge секретных записей сервиса '
              f'tg-harness ({n} шт.)')
    except SecretError as e:
        print(f'  [!!] keyring не вычищен: {e}')
    except Exception as e:
        print(f'  [!!] keyring не вычищен: {e}')


def _uninstall_delete(targets):
    """Удаление целей-файлов/каталогов (перенос дословный из
    do_uninstall): каталог — rmtree, файл — unlink. Возвращает список
    строк ошибок (best-effort: ошибки не прерывают обход)."""
    errors = []
    for p, _size, kind in targets:
        try:
            if kind == 'dir':
                shutil.rmtree(p)
            else:
                p.unlink()
        except OSError as e:
            errors.append(f'{p}: {e}')
    return errors


def _uninstall_confirmed():
    """Интерактивное подтверждение удаления (перенос дословный из
    do_uninstall): y/yes/д/да — True; прочее/EOF — False."""
    try:
        ans = input('  удалить? [y/N] ').strip().lower()
    except EOFError:
        ans = ''
    return ans in ('y', 'yes', 'д', 'да')


def do_uninstall(config_dir, repo_dir=REPO_DIR, yes=False, dry_run=False):
    """Удаление. Возвращает код возврата (0 — успех/отмена, 1 — отказ)."""
    print(f'Установщик tg-cli v{__version__}: uninstall')
    if config_dir.is_dir():
        alive, detail = daemon_status(config_dir)
        if alive:
            print(f'  [FAIL] демон, похоже, жив — удаление отказано'
                  f' ({detail})')
            print('         сначала останови: python main.py agent stop')
            return 1
        print(f'  [ok] демон не мешает удалению: {detail}')
    else:
        print(f'  [ok] каталога конфига нет: {config_dir}')
    targets = collect_uninstall_targets(config_dir, repo_dir)
    if not targets:
        print('  удалять нечего — чисто')
        _purge_keyring_records()
        return 0
    total = 0
    print('  к удалению:')
    for p, size, _kind in targets:
        print(f'    - {p}  ({_fmt_size(size)})')
        total += size
    print(f'  всего: {len(targets)} шт., {_fmt_size(total)}')
    # История REPL привязана к ~/.tg_cli жёстко (repl.py): при кастомном
    # каталоге конфига она лежит вне его — только пометка, не удаляем
    hist = security.DEFAULT_HISTORY
    if hist.is_file() and hist.parent != Path(config_dir).resolve():
        print(f'  пометка: история REPL {hist} — вне каталога конфига,'
              ' не удалена')
    if dry_run:
        print('  [dry-run] ничего не удалено')
        return 0
    if not yes and not _uninstall_confirmed():
        print('  отменено — ничего не удалено')
        return 0
    errors = _uninstall_delete(targets)
    for msg in errors:
        print(f'  [FAIL] не удалось удалить: {msg}')
    # п103 уровень 1 (решение владельца 2026-12-23): purge записей
    # keyring при uninstall — даже если удаление файлов дало ошибки
    _purge_keyring_records()
    try:
        if config_dir.is_dir() and not any(config_dir.iterdir()):
            config_dir.rmdir()
            print(f'  [ok] каталог {config_dir} — пуст, удалён')
    except OSError:
        pass
    if errors:
        print('  удаление завершено с ошибками')
        return 1
    print('  удаление завершено')
    return 0


def main(argv=None):
    # Стабильный UTF-8 вывод в консолях Windows (как в cli.main)
    console.force_utf8_streams()
    p = argparse.ArgumentParser(
        prog='installer.py',
        description='Установщик tg-cli: install и uninstall '
                    '(см. README «Установка и удаление»)')
    p.add_argument('--version', action='version',
                   version=f'tg-cli {__version__}')
    sub = p.add_subparsers(dest='cmd')
    sub.required = True
    pi = sub.add_parser('install',
                        help='проверить компоненты и скопировать шаблон')
    pi.add_argument('--config-dir', metavar='PATH', default=None,
                    help=f'каталог конфига (дефолт: {DEFAULT_CONFIG_DIR})')
    pi.add_argument('--dry-run', action='store_true',
                    help='только показать план, без изменений')
    pi.add_argument('--no-auth', action='store_true',
                    help='не спрашивать про первичную аутентификацию '
                         'после ввода секретов (login / user login)')
    pu = sub.add_parser('uninstall',
                        help='удалить runtime-файлы и __pycache__')
    pu.add_argument('--config-dir', metavar='PATH', default=None,
                    help=f'каталог конфига (дефолт: {DEFAULT_CONFIG_DIR})')
    pu.add_argument('--repo-dir', metavar='PATH', default=str(REPO_DIR),
                    help='каталог репозитория (чистка __pycache__; '
                         'дефолт: место расположения установщика)')
    pu.add_argument('--yes', '-y', action='store_true',
                    help='без подтверждения')
    pu.add_argument('--dry-run', action='store_true',
                    help='только показать план, без изменений')
    ns = p.parse_args(argv)
    config_dir = Path(ns.config_dir) if ns.config_dir else DEFAULT_CONFIG_DIR
    if ns.cmd == 'install':
        return do_install(config_dir, dry_run=ns.dry_run,
                          no_auth=ns.no_auth)
    return do_uninstall(config_dir, repo_dir=Path(ns.repo_dir),
                        yes=ns.yes, dry_run=ns.dry_run)


if __name__ == '__main__':
    sys.exit(main())

"""Конфигурация tg-cli: чат по умолчанию, offset поллинга, знакомые чаты.

Файл: ~/.tg_cli/config.json (путь можно переопределить --config).
Секреты (токен, api_id/api_hash/телефон, agent_auth, api_key
харнеса, ключ websearch) хранятся только в keyring (п103 уровень 1,
решение владельца 2026-12-23): чтение — «plaintext (легаси) →
keyring», сеттеры и миграция пишут только keyring; config.json
секретов не содержит. Приоритет токена: переменная окружения
TELEGRAM_BOT_TOKEN > конфиг (легаси-текст → keyring).
"""

import copy
import json
import os
import re
import secrets
from pathlib import Path

from . import security
from .secrets_store import (FIELD_NAMES, SECRET_FIELDS, SecretError,
                            default_store)

DEFAULT_PATH = Path.home() / '.tg_cli' / 'config.json'
ENV_TOKEN = 'TELEGRAM_BOT_TOKEN'

# Дефолты секции harness (HARNESS.md, «Конфиг»): ключи файла конфига
# (секция harness) перекрывают дефолты; отсутствие секции (и файла) —
# НЕ ошибка: действуют дефолты (enabled=false). Числа — стартовые,
# перекрываются конфигом под задачу.
HARNESS_DEFAULTS = {
    'enabled': False,             # харнес выключен: inbox + внешний агент
    'base_url': 'http://localhost/v1',  # OpenAI-совместимый endpoint
                                        # (дефолт локальный — аудит п73:
                                        # дефолт не должен уводить данные
                                        # чатов на внешний endpoint)
    'api_key': None,              # ключ endpoint (опционален: локальный
                                  # endpoint может не требовать ключ)
    'model': None,                # имя модели (обязательно при enabled)
    'context_tokens_user': 16000,  # окно контекста сессий обычных
                                   # пользователей (п98; оценка по
                                   # символам)
    'context_tokens_admin': 32000, # окно контекста сессии админа (п98)
    'compact_keep': 8000,         # хвост после компактификации (токены)
    'compaction_background': True,  # фоновая прекомпактификация
                                  # (opencode V2: саммари пишется
                                  # заранее, на потолке подменяется без
                                  # вызова модели; False — только
                                  # синхронная на потолке)
    'compact_buffer': None,       # буфер компактификации: процент
                                  # («20%») или число токенов; None —
                                  # дефолт 15%/мин 16k (opencode
                                  # calculateCeiling); буфер, от
                                  # которого не остаётся места,
                                  # игнорируется
    'compaction_model': None,     # модель суммаризации: второй клиент
                                  # тем же endpoint; None — модель
                                  # сессии
    'token_cap_per_day': 500000,  # дневной токен-потолок на пользователя
                                  # (админы не ограничены — решение
                                  # владельца 2026-12-18; 0 — не
                                  # ограничен)
    'max_iters': 25,              # максимум итераций инструментов на сообщение
    'temperature': 0.5,           # температура сэмплирования (п57):
                                  # харнес всегда шлёт её; 0–2
                                  # (границы llama.cpp); решение
                                  # владельца 2026-12-19
    'counter_update_interval': 30,  # интервал сохранения счётчиков
                                  # токенов (п92, владелец
                                  # 2026-12-22): минуты; 0 —
                                  # периодические выкл (сохранение
                                  # только при выключении демона)
    'prompts': {'admin': None, 'user': None},  # override системных промптов
                                  # (None — дефолт в коде)
    'agents_md': True,            # инструкции AGENTS.md (2026-12-21,
                                  # вариант А по образцу opencode):
                                  # глобальный файл + обход вверх от
                                  # workdir + доп. источники; False — выкл
    'agents_md_global': None,     # путь глобального AGENTS.md; None —
                                  # дефолт: AGENTS.md рядом с конфигом
                                  # (разрешает agentd)
    'agents_md_extra': [],        # доп. источники инструкций: пути
                                  # (~ раскрывается) и glob-шаблоны
    'workdir': None,              # база относительных путей и корень
                                  # поиска файловых инструментов
                                  # (дефолт — cwd процесса демона);
                                  # доступ — по всей системе
    'shell': None,                # исполняемый файл шелла для инструмента
                                  # shell (дефолт — системный шелл Windows;
                                  # например powershell/bash — override)
    'session_max_mb': 10,         # потолок размера файла сессий
                                  # harness.session (МБ; 0 — не ограничен)
    'session_retention_days': 30, # TTL сессий (дни; 0 — по возрасту
                                  # не удалять)
    'session_path': None,         # путь к файлу сессий (SQLite);
                                  # None — дефолт: harness.session
                                  # рядом с конфигом. Относительные
                                  # пути разрешаются от каталога
                                  # конфига
    'chat_history_limit': 10000,  # персистентная история чата
                                  # (chat_history.db): потолок
                                  # записей НА ЧАТ (самые старые —
                                  # первыми); 0 — без лимита
                                  # (решение владельца 2026-12-19)
    'chat_history_max_mb': 50,    # потолок размера файла истории
                                  # (МБ; 0 — не ограничен): при
                                  # превышении — срезка самых
                                  # старых записей + VACUUM
    'chat_history_path': None,    # путь к файлу истории (SQLite);
                                  # None — дефолт: chat_history.db
                                  # рядом с конфигом. Относительные
                                  # пути разрешаются от каталога
                                  # конфига
    'read_line_limit': 2000,      # потолок длины строки в read (символы;
                                  # как MAX_LINE_LENGTH у opencode —
                                  # одна минифицированная строка не
                                  # должна съедать страницу и токены);
                                  # 0 — строки целиком, без усечения
    'snapshot_max_mb': 1.0,       # потолок размера одного снимка файла
                                  # (МБ; write/edit не снимают больший —
                                  # откат для него недоступен); 0 — не
                                  # снимать (п35)
    'snapshot_keep': 20,          # сколько снимков на файл держать
                                  # (старые вытесжаются)
    'snapshot_total_mb': 100.0,   # потолок общего объёма хранилища
                                  # снимков (МБ; старые вытесняются)
    'snapshot_retention_days': 30,  # TTL снимков (дни; чистка при
                                  # загрузке демона; 0 — не чистить
                                  # по возрасту)
    'edit_diff': True,            # diff в результате edit (PROPOSALS.md
                                  # п33): модель видит, что изменилось,
                                  # без лишнего read; false — только
                                  # «Edited: <путь>»
    'edit_diff_context': 3,       # строк контекста вокруг изменения в
                                  # diff (как git diff; 0 — только
                                  # изменённые строки)
    'schedule_max_jobs': 20,      # потолок активных заданий
                                  # планировщика (п29)
    'schedule_min_interval': 60,  # минимум интервала между сработками,
                                  # сек (п29)
    'schedule_retention_days': 7, # TTL сработавших разовых заданий,
                                  # дни (0 — не чистить по возрасту)
    'restart_drain_timeout': 150.0,  # потолок дренажа харнеса при
                                    # agent restart, сек
                                    # (agentd.RESTART_DRAIN_TIMEOUT —
                                    # зеркало); дочка перезапуска ждёт
                                    # порт на этот потолок + запас;
                                    # меньше дефолтного таймаута shell
                                    # (120) — риск форс-стопа хода
                                    # посреди дефолтной команды.
                                    # п50 ч.2 (решение владельца
                                    # 2026-12-22): эффективный потолок
                                    # на остановке — max(конфиг,
                                    # SHELL_MAX_TIMEOUT 600): «демон
                                    # выбирает больший таймаут»
    'merge_window': 1.5,        # п64: окно объединения сообщений —
                                # сообщения того же чата/автора,
                                # пришедшие в этот интервал, сливаются
                                # в один ход; 0 — выключено (каждое
                                # сообщение — отдельный ход)
    'steer': True,              # steering: сообщение, пришедшее во
                                # время хода LLM, внедряется в текущий
                                # ход на границе шага (opencode);
                                # False — прежнее поведение (сообщение
                                # ждёт конца хода, следующий ход)
    'confirm': True,            # п95: задачи на подтверждение — send
                                # тул подтверждается владельцем в чате
                                # бота (уведомление с кнопками); False
                                # — прежнее поведение (отправка сразу)
    'confirm_timeout': 30,      # п95: потолок ожидания подтверждения
                                # (сек); 0 — ждать вечно; по таймауту
                                # — авто-отмена
    'mirror_user_chats': True,  # зеркало входящих user-чатов в историю
                                # чата (решение владельца 2026-12-20,
                                # отмена 5.1 «не зеркалируются»): сырой
                                # chat_id + маркер account:'user'; False —
                                # прежнее поведение (дренаж выбрасывает)
    # п84 (решение владельца 2026-12-21): ключей auto_report_admin /
    # auto_report_user больше нет — доставка финалов структурна:
    # обычный финал — текст, демон доставляет его сам (п84/п85);
    # send — для контроля (другой чат, цитата, account, квитанция)
    'group_address_only': True,  # п68: в групповых чатах харнес
                                # запускается только на сообщения,
                                # адресованные боту (текст начинается
                                # с имени бота); False — прежнее
                                # поведение (ход на каждое сообщение)
    # Веб-инструменты (п48 PROPOSALS.md): webfetch / websearch
    'websearch_provider': 'tavily',  # провайдер поиска (реестр
                                    # harness_tools._WEBSEARCH_PROVIDERS;
                                    # добавление провайдера — адаптер
                                    # + запись в реестр)
    'websearch_api_key': None,       # ключ поиска (None — keyless-
                                    # режим Tavily: бесплатно с
                                    # рейт-лимитом; ключ — приоритет,
                                    # более высокие лимиты)
    'websearch_max_per_day': 100,    # дневной потолок поисков на
                                    # демон (защита от зациклившегося
                                    # tool-call; 0 — не ограничен;
                                    # счётчик в памяти, сброс при
                                    # рестарте — как TokenBudget)
    'webfetch_max_chars': 20000,     # потолок усечения текста
                                    # страницы webfetch (символы)
    # MCP (HARNESS.md «MCP: план поддержки», фаза 1): конфигурация
    # локальных stdio-серверов; клиент — фаза 2
    'mcp': None,                  # map имя сервера → конфиг
                                  # ({command: [массив строк], env?: {},
                                  #  cwd?: строка, disabled?: false});
                                  # None — серверов нет
    'mcp_call_timeout': 60,       # потолок вызова инструмента MCP (сек;
                                  # 0 — без потолка)
}


def _harness_enabled(h):
    """harness.enabled: bool или строка ('true'/'1'/'yes'/'on' — истина)."""
    v = h.get('enabled', False)
    if isinstance(v, str):
        return v.strip().lower() in ('true', '1', 'yes', 'on')
    return bool(v)


# Плейсхолдеры шаблона config.template.json (п72): значения в угловых
# скобках <...> — заполнить ДО запуска. Проверяются только поля-
# плейсхолдеры шаблона (token, harness.base_url, harness.api_key,
# harness.model): легитимные значения могут содержать <...> внутри.
PLACEHOLDER_RE = re.compile(r'^<[^<>]+>$')
PLACEHOLDER_FIELDS = (
    ('token',),
    ('harness', 'base_url'),
    ('harness', 'api_key'),
    ('harness', 'model'),
)


def is_placeholder(value):
    """Значение — плейсхолдер шаблона: строка вида <...> ('<имя модели>')."""
    return isinstance(value, str) and bool(PLACEHOLDER_RE.match(value.strip()))


def find_placeholders(data):
    """Поиск плейсхолдеров шаблона в конфиге: ['token',
    'harness.base_url'] — точечные пути полей со значением <...>."""
    out = []
    for path in PLACEHOLDER_FIELDS:
        node = data
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        if is_placeholder(node):
            out.append('.'.join(path))
    return out


def token_placeholder_error(token):
    """Токен — плейсхолдер шаблона: понятная причина отказа старта
    (п72); иначе на первом же опросе — непонятный 401 от getMe."""
    if is_placeholder(token):
        return (f'токен бота — плейсхолдер шаблона ({token!r}): '
                f'заполни конфиг (token) или переменную окружения '
                f'{ENV_TOKEN}')
    return None


def _harness_temperature_ok(v):
    """Значение температуры валидно: число (или числовая строка) в
    диапазоне 0–2 (границы llama.cpp; п57). None/bool/мусор — не
    валидно; nan/inf — вне диапазона (сравнения с nan дают False)."""
    if isinstance(v, bool):
        return False
    try:
        t = float(v)
    except (TypeError, ValueError):
        return False
    return 0.0 <= t <= 2.0


def harness_config_error(harness_section):
    """Валидация секции harness (HARNESS.md «Конфиг»): None — ошибок нет;
    строка — причина отказа стартовать.

    Правила: при enabled=true обязательна model — без неё демон
    отказывается стартовать (ошибка сразу на старте, а не на первом
    сообщении). api_key ОПЦИОНАЛЕН: локальный endpoint может не
    требовать ключ (решение владельца, 2026-12-18). Отсутствие
    секции (не dict) — НЕ ошибка: действуют дефолты (enabled=false).
    Вызывается демоном на старте (AgentDaemon); CLI харнес-конфиг не
    валидирует — load() терпит отсутствующий и битый файл.

    Лишние/неизвестные ключи в секции harness — не фатально: демон
    стартует, но предупреждение пишется в client.log (stderr у
    detached-демона может быть пуст — потому не warnings, а логгер).
    """
    if not isinstance(harness_section, dict):
        return None
    if not _harness_enabled(harness_section):
        return None
    # Плейсхолдеры шаблона в harness-полях — отказ старта (п72):
    # незаполненный <...> уронил бы вызов модели в рантайме
    for key in ('base_url', 'api_key', 'model'):
        v = harness_section.get(key)
        if is_placeholder(v):
            return (f'enabled=true, но harness.{key} — плейсхолдер '
                    f'шаблона ({v!r}): заполни конфиг')
    if not (str(harness_section.get('model') or '').strip()):
        return 'enabled=true, но не задана harness.model'

    # Температура сэмплирования (п57): если задана (не None) — число
    # в диапазоне 0–2 (границы llama.cpp); мусор — отказ старта:
    # иначе каждый вызов модели падал бы в рантайме
    if harness_section.get('temperature') is not None:
        t_val = harness_section['temperature']
        if not _harness_temperature_ok(t_val):
            return (f'enabled=true, но harness.temperature — не число '
                    f'в диапазоне 0–2 ({t_val!r})')

    # Неизвестные ключи — предупреждение в журнал, старт не блокируем
    # (старый context_tokens не обрабатывается: как любой неизвестный —
    # решение владельца 2026-12-22)
    unknown = set(harness_section.keys()) - set(HARNESS_DEFAULTS.keys())
    if unknown:
        from .logging_setup import get_logger
        get_logger().warning('harness: неизвестные ключи в конфиге: %s',
                             ', '.join(sorted(unknown)))

    # Структура harness.mcp (MCP-план, фаза 1): mcp — dict; имя
    # сервера непустое; command — непустой массив строк; env — map
    # строк; cwd — строка; disabled — bool. Структурная ошибка —
    # отказ старта: иначе клиент упал бы на первом подключении.
    # Неизвестные ключи сервера — предупреждение в журнал (как
    # ключи harness). Сервер с disabled=true не проверяется (не
    # стартует — ломать старт из-за него нельзя).
    mcp = harness_section.get('mcp')
    if mcp is not None:
        if not isinstance(mcp, dict):
            return ('enabled=true, но harness.mcp не dict '
                    '(map имя сервера → конфиг)')
        for name, srv in mcp.items():
            if not str(name or '').strip():
                return ('enabled=true, но в harness.mcp сервер с '
                        'пустым именем')
            if not isinstance(srv, dict):
                return (f'enabled=true, но harness.mcp.{name} не dict '
                        '(конфиг сервера)')
            if srv.get('disabled') is not None and not isinstance(
                    srv.get('disabled'), bool):
                return (f'enabled=true, но harness.mcp.{name}.disabled '
                        'не bool')
            if srv.get('disabled') is True:
                continue
            cmd = srv.get('command')
            if not (isinstance(cmd, list) and cmd
                    and all(isinstance(c, str) and c.strip()
                            for c in cmd)):
                return (f'enabled=true, но harness.mcp.{name}.command '
                        'не непустой массив строк')
            env = srv.get('env')
            if env is not None and not (
                    isinstance(env, dict)
                    and all(isinstance(k, str) and isinstance(v, str)
                            for k, v in env.items())):
                return (f'enabled=true, но harness.mcp.{name}.env не '
                        'map строк')
            cwd = srv.get('cwd')
            if cwd is not None and not isinstance(cwd, str):
                return (f'enabled=true, но harness.mcp.{name}.cwd не '
                        'строка')
            unknown_srv = set(srv.keys()) - {'command', 'env', 'cwd',
                                             'disabled'}
            if unknown_srv:
                from .logging_setup import get_logger
                get_logger().warning(
                    'harness: неизвестные ключи в mcp-сервере %s: %s',
                    name, ', '.join(sorted(unknown_srv)))
    return None


def mask_token(token):
    """Маскировка токена для безопасного показа (status)."""
    if not token:
        return '(не задан)'
    if len(token) <= 12:
        return token[:3] + '…'
    return token[:6] + '…' + token[-4:]


# Маскировка секретов в логах/истории (п103 уровень 0, пункты в/г;
# решение владельца 2026-12-23): токен-подобные подстроки в превью
# команд/кода (client.log) и строках истории REPL не оставляют
# секретов на диске. Паттерны: бот-токен (цифры:длинная строка),
# api_hash (32 hex), Bearer, вид key=value.
_SECRET_PATTERNS = (
    re.compile(r'\b\d{8,10}:[A-Za-z0-9_-]{30,}'),        # бот-токен
    re.compile(r'\b[0-9a-fA-F]{32}\b'),                  # api_hash
    re.compile(r'\bBearer\s+[A-Za-z0-9._~+/=-]+', re.I),  # Bearer <token>
    re.compile(r'\b(token|api_key|api_hash|auth|key|secret)'
               r'\s*[:=]\s*[^\s,;]+', re.I),             # key=value
)


def _mask_secret_match(m):
    s = m.group(0)
    if s[:6].lower() == 'bearer':
        return 'Bearer [masked]'
    kv = re.match(r'([A-Za-z_]+)\s*[:=]', s)
    if kv:
        return kv.group(1) + '=[masked]'
    return '[masked]'


def mask_secret_line(text):
    """Замаскировать секреты в строке (строка лога / истории REPL).

    Нестрока и пустая строка — как есть. Маскировка необратима по
    замыслу: лог — для наблюдаемости, а не для восстановления
    значений (восстановление — из keyring, п103)."""
    if not isinstance(text, str) or not text:
        return text
    for pat in _SECRET_PATTERNS:
        text = pat.sub(_mask_secret_match, text)
    return text


# ---- секреты: пути полей (п103 уровень 1) ----------------------------------
# Реестр полей — в secrets_store (SECRET_FIELDS); здесь — доступ по
# полям/путям к self.data и чтение «plaintext → keyring».


def _field_path(name):
    """Путь в config.json (tuple) для имени секретного поля;
    неизвестное имя — None."""
    for fname, path, _desc in SECRET_FIELDS:
        if fname == name:
            return tuple(path.split('.'))
    return None


def _get_path(data, path):
    """Значение из вложенного dict по tuple-пути; нет/мусор — None."""
    if path is None:
        return None
    node = data
    for part in path:
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _set_path(data, path, value):
    """Записать значение в вложенный dict по tuple-пути (промежуточные
    узлы создаются; мусор на пути — тихий пропуск, не падение)."""
    if path is None or not isinstance(data, dict):
        return
    node = data
    for part in path[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[path[-1]] = value


class Config:
    def __init__(self, path=None, secrets=None):
        self.path = Path(path) if path else DEFAULT_PATH
        # Хранилище секретов (п103 уровень 1, решение владельца
        # 2026-12-23): keyring по умолчанию (MemoryStore — хук
        # окружения TG_CLI_SECRETS_MEMORY); инъекция Config(secrets=…)
        # — для юнит-тестов и демо
        self._secrets = secrets if secrets is not None else default_store()
        self.data = {
            'token': None,          # токен бота
            'default_chat': None,   # chat_id по умолчанию
            'last_offset': 0,       # offset для getUpdates (watch)
            'chats': {},            # {chat_id: название} — знакомые чаты
            'files': {},            # {file_id: подсказка} — знакомые файлы
            'backend': 'bot',       # 'bot' | 'user' — активный бэкенд
            'user_api_id': None,    # api_id приложения (my.telegram.org)
            'user_api_hash': None,  # api_hash приложения
            'user_phone': None,     # телефон для user-режима
            'user_throttle_min': 3,   # анти-flood: мин. пауза между отправками,
                                      # сек (дефолт 3–10: п73.1 аудит ToS —
                                      # отправка на машинной скорости главный
                                      # вектор ограничений аккаунта)
            'user_throttle_max': 10,  # анти-flood: макс. пауза (0 — выключено)
            'user_login_enabled': False,  # dual-режим демона (USER_ASISTANCE.md
                                          # §9): демон стартует с постоянным
                                          # user-клиентом (Telethon) в
                                          # дополнение к боту
            'msg_colors': True,      # текст сообщений: собеседник зелёный,
                                     # своё красным (команда colors)
            'tts_voice': None,       # голос Piper для синтеза речи (tts setup)
            # Лимиты историй (≤0 — соответствующий лимит выключен):
            'history_max_mb': 100,        # история REPL (chatting), МБ
            'history_max_messages': 10000,  # ... сообщений
            'inbox_max_mb': 100,          # inbox агент-сессии, МБ
            'inbox_max_messages': 10000,  # ... сообщений
            'agent_allow': None,       # белый список агент-сессии: ID
                                       # АВТОРОВ (чат-записи двери не
                                       # открывают — 2026-12-19)
            'agent_port': 8765,        # порт сокета агент-демона
                                       # (TCP 127.0.0.1, loopback)
            'agent_auth': None,        # auth-токен сокета агент-демона
                                       # (генерится при первом запуске
                                       # agent serve и сохраняется)
            'agent_interrupt_words': ['/stop'],  # п88 (владелец
                                # 2026-12-21): русский дубль «/стоп»
                                # удалён — одно имя команды
                                       # слова остановки агент-сессии:
                                       # сообщение админа (новое или правка),
                                       # текст которого начинается с одного
                                       # из них (регистр не важен) — поднимает
                                       # флаг прерывания; пустой список —
                                       # выключено
            'admins': None,            # администраторы: ID пользователей,
                                       # ЧЬИ КОМАНДЫ можно исполнять на
                                       # компьютере (список; остальным —
                                       # только ответ в переписке)
            'hack_ban_threshold': 3,   # попыток промпт-хака до бана:
                                       # бан при ПРЕВЫШЕНИИ порога
                                       # (count > порог); ≤0 — бан выключен
            'ban_log_messages': 10,    # последних сообщений автора писать
                                       # в лог при бане (client.log);
                                       # ≤0 — без сообщений (только события)
            'spam_max_per_min': 60,    # п20: лимит входящих сообщений от
                                       # одного автора в минуту (окно 60 с);
                                       # сверх — отбрасываются со счётчиком
                                       # в agent status (spam_drops);
                                       # админам не применяется (сообщения
                                       # владельца — не спам); ≤0 — выключен
            'log_max_mb': 5,           # общий лог client.log: ротация
                                       # по размеру (МБ на файл)
            'log_backups': 3,          # сколько ротационных файлов держать
            'send_md': True,           # отправка с markdown-разметкой по
                                       # умолчанию (конвертация в HTML);
                                       # false — текст «как есть»
            # Харнес: LLM-ассистент внутри демона (HARNESS.md); нет
            # секции — дефолты (enabled=false); CLI харнес-конфиг не
            # валидирует (валидация — на старте демона)
            'harness': copy.deepcopy(HARNESS_DEFAULTS),
        }
        self.load()

    # ---- чтение/запись ----------------------------------------------------
    def load(self):
        try:
            # utf-8-sig: терпим BOM (файл мог быть сохранён Блокнотом/PowerShell)
            with open(self.path, encoding='utf-8-sig') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self.data.update(
                    {k: v for k, v in loaded.items() if k in self.data})
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError):
            pass  # битый конфиг не должен ронять клиент

    def save(self):
        # каталог конфига создаём сразу приватным; файл (токен!) — 0600
        security.create_private_dir(self.path.parent)
        tmp = self.path.with_name(self.path.name + '.tmp')
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        security.harden_file(tmp)
        tmp.replace(self.path)
        security.harden_file(self.path)

    # ---- токен --------------------------------------------------------------
    # Секреты читаются «plaintext → keyring» (_secret_get): легаси-текст
    # в config.json приоритетнее (детерминированное чтение для старых
    # файлов и фикстур тестов); после миграции/сеттера plaintext пуст —
    # значение живёт только в keyring.
    @property
    def token(self):
        env = os.environ.get(ENV_TOKEN)
        if env:
            return env
        return self._secret_get('token')

    @property
    def token_source(self):
        if os.environ.get(ENV_TOKEN):
            return f'env {ENV_TOKEN}'
        if self._secret_plain('token'):
            return 'config'
        try:
            if self._secrets.has('token') and self._secrets.get('token'):
                return 'keyring'
        except SecretError:
            pass
        return None

    def set_token(self, token):
        """Сохранить токен бота: только keyring (п103 уровень 1) —
        plaintext в config.json не пишется (легаси-копия срезается)."""
        self._secrets.set('token', token)
        _set_path(self.data, ('token',), None)
        self.save()

    def clear_token(self):
        """Удалить токен: из keyring (если есть) и из config.json.

        SecretError (keyring недоступен) — наружу: удаление не
        подтверждено, вызывающий сообщает с подсказкой."""
        if self._secrets.has('token'):
            self._secrets.delete('token')
        _set_path(self.data, ('token',), None)
        self.save()

    # ---- секреты: только keyring (п103 уровень 1) ----------------------------
    def _secret_plain(self, name):
        """Plaintext секрета из config.json по имени поля (легаси):
        значение или None."""
        v = _get_path(self.data, _field_path(name))
        return str(v).strip() if v is not None and str(v).strip() else None

    def _secret_get(self, name):
        """Прочитать секрет: сначала plaintext config.json (легаси/
        фикстуры — детерминированно, состояние keyring'а не важно),
        затем keyring. None — не задан. Ошибка keyring'а чтение не
        роняет (фолбэк на легаси-текст)."""
        v = self._secret_plain(name)
        if v:
            return v
        try:
            if self._secrets.has(name):
                v = self._secrets.get(name)
                if v:
                    return str(v).strip()
        except SecretError:
            pass
        return None

    def set_secret(self, name, value):
        """Записать секрет по имени поля (команда secrets): только
        keyring, plaintext в config.json срезается. SecretError —
        keyring недоступен (вызывающий сообщает с подсказкой)."""
        if name not in FIELD_NAMES:
            raise ValueError(f'неизвестное поле секрета: {name}')
        self._secrets.set(name, value)
        _set_path(self.data, _field_path(name), None)
        self.save()

    def delete_secret(self, name):
        """Удалить секрет (команда secrets): из keyring и plaintext."""
        if name not in FIELD_NAMES:
            raise ValueError(f'неизвестное поле секрета: {name}')
        try:
            if self._secrets.has(name):
                self._secrets.delete(name)
        except SecretError:
            pass    # keyring недоступен — чистим plaintext
        _set_path(self.data, _field_path(name), None)
        self.save()

    def secret_status(self, name):
        """Статус поля секрета: 'config' (легаси-plaintext),
        'placeholder' (плейсхолдер шаблона <...>), 'keyring',
        None — не задан."""
        v = _get_path(self.data, _field_path(name))
        if v is not None and str(v).strip():
            return 'placeholder' if is_placeholder(v) else 'config'
        try:
            if self._secrets.has(name) and self._secrets.get(name):
                return 'keyring'
        except SecretError:
            pass
        return None

    def migrate_secrets(self):
        """Перенести plaintext-секреты из config.json в keyring (п103
        уровень 1, решение владельца 2026-12-23). Однократно и
        идемпотентно: после миграции plaintext'ы пусты; плейсхолдеры
        шаблона (<...>) не мигрируются.

        Возвращает список имён перенесённых полей (для отчёта).
        SecretError (keyring недоступен) — наружу: keyring обязательная
        зависимость, без него секреты хранить нельзя."""
        moved = []
        for name, _path, _desc in SECRET_FIELDS:
            path = _field_path(name)
            v = _get_path(self.data, path)
            if v is None or not str(v).strip() or is_placeholder(v):
                continue
            self._secrets.set(name, str(v).strip())
            _set_path(self.data, path, None)
            moved.append(name)
        if moved:
            self.save()
        return moved

    # ---- бэкенд и user-режим -------------------------------------------------
    @property
    def backend(self):
        return self.data.get('backend') or 'bot'

    def set_backend(self, backend):
        self.data['backend'] = backend
        self.save()

    @property
    def user_api_id(self):
        v = self._secret_get('user_api_id')
        if v is None:
            return None
        try:
            return int(v)
        except ValueError:
            return v

    @property
    def user_api_hash(self):
        return self._secret_get('user_api_hash')

    def set_user_api(self, api_id, api_hash):
        """Сохранить API-реквизиты user-режима: только keyring (п103
        уровень 1 — phone/id по решению владельца тоже в keyring)."""
        self._secrets.set('user_api_id', str(api_id))
        self._secrets.set('user_api_hash', api_hash)
        _set_path(self.data, ('user_api_id',), None)
        _set_path(self.data, ('user_api_hash',), None)
        self.save()

    @property
    def user_phone(self):
        return self._secret_get('user_phone')

    def set_user_phone(self, phone):
        """Сохранить телефон user-режима: только keyring (п103
        уровень 1)."""
        self._secrets.set('user_phone', phone)
        _set_path(self.data, ('user_phone',), None)
        self.save()

    @property
    def throttle(self):
        """(min, max) анти-flood паузы в секундах; max=0 — выключено."""
        return (float(self.data.get('user_throttle_min') or 0),
                float(self.data.get('user_throttle_max') or 0))

    def set_throttle(self, min_sec, max_sec):
        """Анти-flood пауза между отправками (сек; 0 — выключить)."""
        lo = max(0.0, float(min_sec))
        hi = max(lo, float(max_sec))
        self.data['user_throttle_min'] = lo
        self.data['user_throttle_max'] = hi
        self.save()

    @property
    def user_login_enabled(self):
        """Dual-режим демона (USER_ASISTANCE.md §9): поднимать ли
        user-клиент (Telethon) вместе с ботом. Дефолт False."""
        return bool(self.data.get('user_login_enabled'))

    # ---- лимиты историй -------------------------------------------------------
    @staticmethod
    def _limit(data, key, default):
        """Целое значение лимита; мусорное/отрицательное — default."""
        try:
            v = int(data.get(key, default))
        except (TypeError, ValueError):
            return default
        return v if v > 0 else 0

    @property
    def history_max_messages(self):
        """Лимит сообщений истории REPL (chatting); 0 — без лимита."""
        return self._limit(self.data, 'history_max_messages', 10000)

    @property
    def history_max_mb(self):
        """Лимит мегабайт истории REPL (chatting); 0 — без лимита."""
        try:
            v = float(self.data.get('history_max_mb', 100))
        except (TypeError, ValueError):
            return 100.0
        return v if v > 0 else 0.0

    @property
    def inbox_max_messages(self):
        """Лимит сообщений inbox агент-сессии; 0 — без лимита."""
        return self._limit(self.data, 'inbox_max_messages', 10000)

    @property
    def inbox_max_mb(self):
        """Лимит мегабайт inbox агент-сессии; 0 — без лимита."""
        try:
            v = float(self.data.get('inbox_max_mb', 100))
        except (TypeError, ValueError):
            return 100.0
        return v if v > 0 else 0.0

    # ---- белый список агент-сессии -------------------------------------------
    @property
    def agent_allow(self):
        """Белый список агент-сессии: ID АВТОРОВ (строки); чат-записи
        двери не открывают (решение владельца 2026-12-19).
        None — не задан (ключ отсутствует, пуст или не список)."""
        v = self.data.get('agent_allow')
        if not isinstance(v, list):
            return None
        out = []
        for x in v:
            s = str(x).strip()
            if s and s not in out:
                out.append(s)
        return out or None

    def whitelist_add(self, author_id):
        """Добавить ID в белый список (agent_allow) и сохранить конфиг.
        Возвращает (ok, allow) — False, если ID уже в списке (no-op,
        конфиг не переписываем). Нормализация как agent_allow."""
        s = str(author_id).strip()
        if not s:
            raise ValueError('пустой id')
        current = self.data.get('agent_allow')
        if not isinstance(current, list):
            current = []
        if s in [str(x).strip() for x in current]:
            return False, current
        current.append(s)
        self.data['agent_allow'] = current
        self.save()
        return True, current

    def whitelist_del(self, author_id):
        """Удалить ID из белого списка (agent_allow) и сохранить конфиг.
        Возвращает (ok, allow) — False, если ID не в списке."""
        s = str(author_id).strip()
        current = self.data.get('agent_allow')
        if not isinstance(current, list):
            return False, []
        new = [x for x in current if str(x).strip() != s]
        if len(new) == len(current):
            return False, current
        self.data['agent_allow'] = new
        self.save()
        return True, new

    # ---- сокет агент-демона --------------------------------------------------
    @property
    def agent_port(self):
        """Порт сокета агент-демона (TCP 127.0.0.1); мусор — дефолт 8765."""
        try:
            v = int(self.data.get('agent_port', 8765))
        except (TypeError, ValueError):
            return 8765
        return v if 1 <= v <= 65535 else 8765

    @property
    def agent_auth(self):
        """Auth-токен сокета агент-демона (строка; None — не задан):
        keyring (п103 уровень 1), легаси-plaintext."""
        return self._secret_get('agent_auth')

    def ensure_agent_auth(self):
        """Гарантировать auth-токен: нет — сгенерировать и сохранить
        в keyring (п103 уровень 1; plaintext в config.json не
        пишется).

        Вызывается на старте agent serve (родителем до spawn); клиенты
        читают тот же токен из того же хранилища — отдельной точки
        встречи не нужно (решение владельца, 2026-12-17).
        """
        if not self.agent_auth:
            self._secrets.set('agent_auth', secrets.token_hex(16))
            _set_path(self.data, ('agent_auth',), None)
            self.save()
        return self.agent_auth

    # ---- прерывание агент-сессии ---------------------------------------------
    @property
    def agent_interrupt_words(self):
        """Слова остановки агент-сессии: список строк в нижнем регистре.

        Ключа нет — дефолт ['/stop'] (п88: русский дубль «/стоп»
        удалён — владелец 2026-12-21); пустой список — выключено;
        мусор (не список) — дефолт. Нормализация как у admins/agent_allow.
        """
        v = self.data.get('agent_interrupt_words', ['/stop'])
        if not isinstance(v, list):
            return ['/stop']
        out = []
        for x in v:
            s = str(x).strip().lower()
            if s and s not in out:
                out.append(s)
        return out

    # ---- харнес (LLM-ассистент внутри демона, HARNESS.md) -------------------
    @property
    def harness(self):
        """Секция harness (dict). Ключа нет / мусор (не dict) — дефолты
        (HARNESS_DEFAULTS)."""
        v = self.data.get('harness')
        return v if isinstance(v, dict) else HARNESS_DEFAULTS

    @property
    def harness_enabled(self):
        """Харнес включён (bool); дефолт — False."""
        return _harness_enabled(self.harness)

    @property
    def harness_base_url(self):
        """OpenAI-совместимый endpoint (строка; дефолт — localhost:
        аудит п73, дефолт не выводит данные чатов на внешний
        endpoint)."""
        s = str(self.harness.get('base_url') or '').strip()
        return s or HARNESS_DEFAULTS['base_url']

    @property
    def harness_api_key(self):
        """Ключ endpoint (строка; None — не задан): keyring (п103
        уровень 1), легаси-plaintext."""
        return self._secret_get('harness_api_key')

    def set_harness_api_key(self, key):
        """Сохранить API-ключ endpoint'а харнеса: только keyring
        (п103 уровень 1)."""
        self._secrets.set('harness_api_key', key)
        sec = self.data.get('harness')
        if not isinstance(sec, dict):
            sec = {}
            self.data['harness'] = sec
        sec['api_key'] = None
        self.save()

    @property
    def harness_model(self):
        """Имя модели (строка; None — не задана)."""
        s = str(self.harness.get('model') or '').strip()
        return s or None

    def _harness_num(self, key, minimum=0):
        """Целочисленный ключ harness: мусор/ниже minimum — дефолт ключа."""
        try:
            v = int(self.harness.get(key, HARNESS_DEFAULTS[key]))
        except (TypeError, ValueError):
            return HARNESS_DEFAULTS[key]
        return v if v >= minimum else HARNESS_DEFAULTS[key]

    @property
    def harness_context_tokens_user(self):
        """Окно контекста сессий обычных пользователей (токены,
        оценка по символам; п98)."""
        return self._harness_num('context_tokens_user')

    @property
    def harness_context_tokens_admin(self):
        """Окно контекста сессии админа (токены; п98)."""
        return self._harness_num('context_tokens_admin')

    @property
    def harness_compact_keep(self):
        """Хвост после компактификации (токены)."""
        return self._harness_num('compact_keep')

    @property
    def harness_compaction_background(self):
        """Фоновая прекомпактификация (bool; дефолт True — как
        opencode V2)."""
        return bool(self.harness.get('compaction_background', True))

    @property
    def harness_compact_buffer(self):
        """Буфер компактификации: процент («20%») или число токенов
        (None — дефолт 15%/мин 16k; буфер без места игнорируется —
        Harness._buffer_tokens). Значение передаётся как есть."""
        return self.harness.get('compact_buffer')

    @property
    def harness_compaction_model(self):
        """Модель суммаризации: второй клиент тем же endpoint (строка;
        None/пусто — модель сессии)."""
        s = str(self.harness.get('compaction_model') or '').strip()
        return s or None

    @property
    def harness_token_cap_per_day(self):
        """Дневной токен-потолок на пользователя; 0 — не ограничен."""
        return self._harness_num('token_cap_per_day')

    @property
    def harness_max_iters(self):
        """Максимум итераций инструментов на сообщение (защита от
        зациклившегося tool-call); мусор/меньше 1 — дефолт."""
        return self._harness_num('max_iters', minimum=1)

    @property
    def harness_temperature(self):
        """Температура сэмплирования (п57): число 0–2 (границы
        llama.cpp). Не задана/None — дефолт 0.5 (решение владельца
        2026-12-19: харнес всегда шлёт температуру, серверный дефолт
        к нему не применяется). Мусор/вне диапазона — дефолт; жёсткий
        отказ старта при enabled — harness_config_error."""
        v = self.harness.get('temperature')
        if not _harness_temperature_ok(v):
            return HARNESS_DEFAULTS['temperature']
        return float(v)

    @property
    def harness_counter_update_interval(self):
        """Интервал сохранения счётчиков токенов (п92, владелец
        2026-12-22): минуты (дробные допустимы). 0 — периодическое
        сохранение выключено (только при выключении демона).
        Мусор/отрицательное/bool — дефолт 30."""
        v = self.harness.get('counter_update_interval')
        if isinstance(v, bool):
            return float(HARNESS_DEFAULTS['counter_update_interval'])
        try:
            f = float(v)
        except (TypeError, ValueError):
            return float(HARNESS_DEFAULTS['counter_update_interval'])
        if f != f or f in (float('inf'), float('-inf')) or f < 0:
            return float(HARNESS_DEFAULTS['counter_update_interval'])
        return f

    @property
    def harness_prompts(self):
        """Override системных промптов: {'admin': ..., 'user': ...};
        None для роли — дефолт в коде."""
        v = self.harness.get('prompts')
        p = v if isinstance(v, dict) else {}
        out = {}
        for role in ('admin', 'user'):
            s = str(p.get(role) or '').strip()
            out[role] = s or None
        return out

    @property
    def harness_workdir(self):
        """База относительных путей и корень поиска файловых
        инструментов (строка; дефолт — cwd процесса демона). Ограничение
        доступа снято (решение владельца 2026-12-18): доступны любые
        пути по всей системе."""
        s = str(self.harness.get('workdir') or '').strip()
        return s or os.getcwd()

    @property
    def harness_agents_md(self):
        """Инструкции AGENTS.md (bool; дефолт True — включено, как
        discovery у opencode; False — выключено: промпт без файлов
        инструкций)."""
        return bool(self.harness.get('agents_md', True))

    @property
    def harness_agents_md_global(self):
        """Путь глобального AGENTS.md (строка; None — дефолт:
        AGENTS.md рядом с конфигом; дефолт разрешает agentd)."""
        s = str(self.harness.get('agents_md_global') or '').strip()
        return s or None

    @property
    def harness_agents_md_extra(self):
        """Доп. источники инструкций: список строк (пути с ~
        раскрытием и glob-шаблоны); мусор (не список) — пусто."""
        v = self.harness.get('agents_md_extra')
        if not isinstance(v, list):
            return []
        return [str(x).strip() for x in v if str(x or '').strip()]

    @property
    def harness_shell(self):
        """Исполняемый файл шелла для инструмента shell (строка; None —
        системный шелл Windows). Override для нестандартных шеллов
        (powershell, bash/git bash)."""
        s = str(self.harness.get('shell') or '').strip()
        return s or None

    def _harness_float(self, key, minimum=0):
        """Числовой ключ harness (float): мусор/ниже minimum — дефолт
        ключа (стиль _harness_num)."""
        try:
            v = float(self.harness.get(key, HARNESS_DEFAULTS[key]))
        except (TypeError, ValueError):
            return float(HARNESS_DEFAULTS[key])
        return v if v >= minimum else float(HARNESS_DEFAULTS[key])

    @property
    def harness_read_line_limit(self):
        """Потолок длины строки в инструменте read (символы; 0 — без
        усечения); мусор/ниже 0 — дефолт."""
        return self._harness_num('read_line_limit')

    @property
    def harness_merge_window(self):
        """Окно объединения сообщений п64 (сек); 0 — выключено;
        мусор/ниже 0 — дефолт."""
        return self._harness_float('merge_window')

    @property
    def harness_steer(self):
        """Steering (bool; дефолт True — сообщение во время хода
        внедряется в текущий ход на границе шага, как opencode;
        False — прежнее поведение: сообщение ждёт конца хода)."""
        return bool(self.harness.get('steer', True))

    @property
    def harness_confirm(self):
        """Задачи на подтверждение (bool; дефолт True — п95: send-тул
        подтверждается владельцем в чате бота; False — прежнее
        поведение: отправка сразу)."""
        return bool(self.harness.get('confirm', True))

    @property
    def harness_confirm_timeout(self):
        """Потолок ожидания подтверждения (сек; дефолт 30; 0 — ждать
        вечно; мусор/отрицательное — дефолт)."""
        return self._harness_float('confirm_timeout')

    @property
    def harness_mirror_user_chats(self):
        """Зеркало входящих user-чатов в историю (bool; дефолт True —
        решение владельца 2026-12-20, отмена 5.1 «не зеркалируются»:
        входящие личек аккаунта пишутся в chat_history с маркером
        account:'user'; False — дренаж выбрасывает апдейты как раньше)."""
        return bool(self.harness.get('mirror_user_chats', True))

    @property
    def harness_group_address_only(self):
        """Адресация в группах п68 (bool; дефолт True — ход только на
        сообщения, начинающиеся с имени бота; False — прежнее
        поведение: ход на каждое сообщение группы)."""
        return bool(self.harness.get('group_address_only', True))

    @property
    def harness_edit_diff(self):
        """Diff в результате edit (bool; дефолт True)."""
        return bool(self.harness.get('edit_diff', True))

    @property
    def harness_edit_diff_context(self):
        """Строк контекста вокруг изменения в diff (0 — только
        изменённые); мусор/ниже 0 — дефолт."""
        return self._harness_num('edit_diff_context')

    @property
    def harness_session_max_mb(self):
        """Потолок размера файла сессий harness.session (МБ);
        0 — не ограничен; мусор/ниже 0 — дефолт."""
        return self._harness_float('session_max_mb')

    @property
    def harness_session_retention_days(self):
        """TTL сессий harness.session (дни); 0 — по возрасту не
        удалять; мусор/ниже 0 — дефолт."""
        return self._harness_float('session_retention_days')

    @property
    def harness_session_path(self):
        """Путь к файлу сессий (строка; None — дефолт: harness.session
        рядом с конфигом). Относительный путь разрешается от каталога
        конфига (файл сессий по умолчанию живёт рядом с конфигом)."""
        s = str(self.harness.get('session_path') or '').strip()
        if not s:
            return None
        p = Path(s)
        if not p.is_absolute():
            p = Path(self.path).parent / p
        return str(p)

    @property
    def harness_chat_history_limit(self):
        """Лимит записей истории чата НА ЧАТ (chat_history_limit);
        самые старые — первыми; 0 — без лимита; мусор/ниже 0 —
        дефолт."""
        return self._harness_num('chat_history_limit')

    @property
    def harness_chat_history_max_mb(self):
        """Потолок размера файла истории chat_history.db (МБ);
        0 — не ограничен; мусор/ниже 0 — дефолт."""
        return self._harness_float('chat_history_max_mb')

    @property
    def harness_chat_history_path(self):
        """Путь к файлу истории чата (строка; None — дефолт:
        chat_history.db рядом с конфигом). Относительный путь
        разрешается от каталога конфига."""
        s = str(self.harness.get('chat_history_path') or '').strip()
        if not s:
            return None
        p = Path(s)
        if not p.is_absolute():
            p = Path(self.path).parent / p
        return str(p)

    @property
    def harness_restart_drain_timeout(self):
        """Потолок дренажа харнеса при agent restart (сек): сколько
        демон ждёт опустещения worker/очереди перед форс-стопом; дочка
        перезапуска ждёт порт на этот потолок плюс запас (п46 —
        координация потолков). Мусор/ниже 0 — дефолт; 0 — форс-стоп
        сразу (дренаж отключён)."""
        return self._harness_float('restart_drain_timeout')

    @property
    def harness_websearch_provider(self):
        """Провайдер websearch (строка; дефолт tavily; регистр —
        нижний). Плейсхолдер/мусор — дефолт."""
        s = str(self.harness.get('websearch_provider') or '').strip().lower()
        return s or HARNESS_DEFAULTS['websearch_provider']

    @property
    def harness_websearch_api_key(self):
        """Ключ websearch (строка; None — keyless-режим): keyring
        (п103 уровень 1), легаси-plaintext."""
        return self._secret_get('websearch_api_key')

    def set_websearch_api_key(self, key):
        """Сохранить ключ websearch: только keyring (п103 уровень 1)."""
        self._secrets.set('websearch_api_key', key)
        sec = self.data.get('harness')
        if not isinstance(sec, dict):
            sec = {}
            self.data['harness'] = sec
        sec['websearch_api_key'] = None
        self.save()

    @property
    def harness_websearch_max_per_day(self):
        """Дневной потолок websearch (поисков на демон; 0 — не
        ограничен); мусор/ниже 0 — дефолт."""
        return self._harness_num('websearch_max_per_day')

    @property
    def harness_webfetch_max_chars(self):
        """Потолок усечения текста страницы webfetch (символы);
        мусор/ниже 0 — дефолт."""
        return self._harness_num('webfetch_max_chars')

    @property
    def harness_mcp(self):
        """MCP-серверы (HARNESS.md «MCP: план поддержки»): map имя
        сервера → конфиг; мусор (не dict) — пустой map. Структура
        каждого сервера проверяется harness_config_error на старте
        демона."""
        v = self.harness.get('mcp')
        return v if isinstance(v, dict) else {}

    @property
    def harness_mcp_call_timeout(self):
        """Потолок вызова инструмента MCP (сек); 0 — без потолка;
        мусор/ниже 0 — дефолт."""
        return self._harness_num('mcp_call_timeout')

    # ---- список администраторов ---------------------------------------------
    @property
    def admins(self):
        """ID администраторов (строки); None — не задан (ключ отсутствует,
        пуст или не список). Формат как у agent_allow: числа/строки —
        нормализуются в строки, дубликаты убираются."""
        v = self.data.get('admins')
        if not isinstance(v, list):
            return None
        out = []
        for x in v:
            s = str(x).strip()
            if s and s not in out:
                out.append(s)
        return out or None

    # ---- порог бана за промпт-хаки -------------------------------------------
    @property
    def hack_ban_threshold(self):
        """Лимит попыток промпт-хака: бан при ПРЕВЫШЕНИИ (count > порог).
        None — бан выключен (≤0 в конфиге или мусор)."""
        try:
            v = int(self.data.get('hack_ban_threshold', 3))
        except (TypeError, ValueError):
            return 3
        return v if v > 0 else None

    @property
    def ban_log_messages(self):
        """Сколько последних сообщений автора писать в лог при бане
        (client.log); 0 — без сообщений (только события)."""
        try:
            v = int(self.data.get('ban_log_messages', 10))
        except (TypeError, ValueError):
            return 10
        return v if v > 0 else 0

    @property
    def spam_max_per_min(self):
        """Лимит входящих сообщений от одного автора в минуту (п20);
        None — лимит выключен (≤0 в конфиге или мусор)."""
        try:
            v = int(self.data.get('spam_max_per_min', 60))
        except (TypeError, ValueError):
            return 60
        return v if v > 0 else None

    @property
    def log_max_mb(self):
        """Размер одного файла лога client.log в МБ (по умолчанию 5)."""
        try:
            v = float(self.data.get('log_max_mb', 5))
        except (TypeError, ValueError):
            return 5.0
        return v if v > 0 else 5.0

    @property
    def log_backups(self):
        """Сколько ротационных файлов лога держать (по умолчанию 3)."""
        try:
            v = int(self.data.get('log_backups', 3))
        except (TypeError, ValueError):
            return 3
        return v if v >= 0 else 3

    @property
    def send_md(self):
        """Отправка с markdown по умолчанию (конвертация в HTML).
        None/мусор — дефолт True; строки 'false'/'0'/'no'/'off' — False."""
        v = self.data.get('send_md', True)
        if v is None:
            return True
        if isinstance(v, str):
            return v.strip().lower() not in ('false', '0', 'no', 'off', '')
        return bool(v)

    # ---- прочее ---------------------------------------------------------------
    @property
    def default_chat(self):
        return self.data.get('default_chat')

    def set_default_chat(self, chat_id):
        self.data['default_chat'] = chat_id
        self.save()

    @property
    def last_offset(self):
        try:
            return int(self.data.get('last_offset') or 0)
        except (TypeError, ValueError):
            return 0

    def remember_chat(self, chat_id, title):
        """Запомнить чат из обновления. Возвращает True, если были изменения."""
        chats = self.data.setdefault('chats', {})
        key = str(chat_id)
        if chats.get(key) != title:
            chats[key] = title
            return True
        return False

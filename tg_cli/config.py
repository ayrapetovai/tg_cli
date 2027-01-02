"""Конфигурация tg-cli: статические настройки клиента и демона.

Принцип владельца (п108, 2026-12-24): конфиг — только статические
данные; рантайм-реестры (знакомые файлы/чаты, offset поллинга) живут
в SQLite runtime.db рядом с конфигом (модуль runtime_store).

Файл: ~/.tg_cli/config.jsonc — формат JSONC (JSON + комментарии //
и /* */, п122, решение владельца 2026-12-26): комментарии сохраняются
при программных изменениях (хирургическая запись, модуль jsonc),
новое поле дополняется автокомментарием «добавлено <дата>»; путь
можно переопределить --config. Прежнее имя config.json больше не
читается: однократная миграция (Д1) выполнена на машине владельца
2026-12-26, код миграции удалён (прецедент п108: перенос завершён —
обратной совместимости нет).
Секреты (токен, api_id/api_hash/телефон, agent_auth, api_key
харнеса, ключ websearch) хранятся ТОЛЬКО в keyring (п103 уровень 1 +
п106, решение владельца 2026-12-24): в схеме конфига секретных
полей нет, чтение — только keyring (сервис 'tg-harness'); легаси-
поля старых конфигов игнорируются. Env-переменная токена
(TELEGRAM_BOT_TOKEN) удалена (п106): токен — только keyring.
"""

import copy
import json
import re
import secrets
from pathlib import Path

from . import jsonc, runtime_store, security
from .secrets_store import FIELD_NAMES, SecretError, default_store

# HARNESS_DEFAULTS и harness-хелперы/мантии вынесены в
# config_mixins.py (п152, C0302 — размер модуля);
# ре-экспорт здесь: пути импорта внешних пользователей
# (тесты, Config) не меняются.
from .config_mixins import (HARNESS_DEFAULTS,
                            ConfigHarnessBehaviorMixin,
                            ConfigHarnessCoreMixin,
                            ConfigHarnessDataMixin,
                            _harness_enabled,
                            _harness_reasoning_effort,
                            _harness_temperature_ok)

# п122 (решение владельца 2026-12-26): конфиг — JSONC (комментарии);
# прежнее имя config.json не поддерживается (миграция выполнена
# 2026-12-26, код удалён — см. docstring)
DEFAULT_PATH = Path.home() / '.tg_cli' / 'config.jsonc'


def _harness_param(cfg, key, default, cast):
    """Числовой параметр harness-секции: cfg может быть не Config
    (duck-typing make_store/make_scheduler); нет секции/не dict/мусор —
    default."""
    harness = cfg.harness if hasattr(cfg, 'harness') else {}
    value = harness.get(key, default) if isinstance(harness, dict) else default
    try:
        return cast(value)
    except (TypeError, ValueError):
        return default


def harness_int(cfg, key, default):
    """Целый параметр harness-секции (отсутствие/мусор — default)."""
    return _harness_param(cfg, key, default, int)


def harness_float(cfg, key, default):
    """Дробный параметр harness-секции (отсутствие/мусор — default)."""
    return _harness_param(cfg, key, default, float)


# Плейсхолдеры шаблона config.template.json (п72): значения в угловых
# скобках <...> — заполнить ДО запуска. Проверяются только поля-
# плейсхолдеры шаблона (harness.base_url, harness.model — п106:
# секретные поля из схемы удалены): легитимные значения могут
# содержать <...> внутри.
PLACEHOLDER_RE = re.compile(r'^<[^<>]+>$')
PLACEHOLDER_FIELDS = (
    ('harness', 'base_url'),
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


def token_error(token):
    """Токен не задан или плейсхолдер — понятная причина отказа старта
    (п72 → п106); иначе на первом же опросе — непонятный 401 от getMe.
    Токен живёт только в keyring (п106): плейсхолдер в keyring —
    тоже причина отказа."""
    if not token:
        return ('токен бота не задан: выполни login или настройку '
                'установщика (токен хранится в keyring ОС)')
    if is_placeholder(token):
        return (f'токен бота — плейсхолдер ({token!r}): выполни login '
                '(токен хранится в keyring ОС)')
    return None


def _harness_mcp_error(mcp):
    """Валидация структуры harness.mcp (перенос дословный из
    harness_config_error): mcp — dict; имя сервера непустое; disabled —
    bool; сервер с disabled=true не проверяется (command/env/cwd —
    делегировано _harness_mcp_server_fields_error). Строка — причина
    отказа старта; None — ошибок нет."""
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
        err = _harness_mcp_server_fields_error(name, srv)
        if err:
            return err
    return None


def _harness_mcp_server_fields_error(name, srv):
    """Поля command/env/cwd одного mcp-сервера (перенос дословный из
    harness_config_error): command — непустой массив строк; env — map
    строк; cwd — строка. Неизвестные ключи сервера — предупреждение в
    журнал (старт не блокируем). Строка — причина отказа старта;
    None — ошибок нет."""
    cmd = srv.get('command')
    if not (isinstance(cmd, list) and cmd
            and all(isinstance(item, str) and item.strip()
                    for item in cmd)):
        return (f'enabled=true, но harness.mcp.{name}.command '
                'не непустой массив строк')
    env = srv.get('env')
    if env is not None and not (
            isinstance(env, dict)
            and all(isinstance(k, str) and isinstance(value, str)
                    for k, value in env.items())):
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


def _harness_field_errors(harness_section):
    """Валидация плейсхолдеров и обязательных harness-полей
    (плейсхолдер/model/temperature/reasoning_effort). Перенос
    дословный из harness_config_error (п153 R0911)."""
    # Плейсхолдеры шаблона в harness-полях — отказ старта (п72):
    # незаполненный <...> уронил бы вызов модели в рантайме
    for key in ('base_url', 'model'):
        value = harness_section.get(key)
        if is_placeholder(value):
            return (f'enabled=true, но harness.{key} — плейсхолдер '
                    f'шаблона ({value!r}): заполни конфиг')
    if not str(harness_section.get('model') or '').strip():
        return 'enabled=true, но не задана harness.model'

    # Температура сэмплирования (п57): если задана (не None) — число
    # в диапазоне 0–2 (границы llama.cpp); мусор — отказ старта:
    # иначе каждый вызов модели падал бы в рантайме
    if harness_section.get('temperature') is not None:
        t_val = harness_section['temperature']
        if not _harness_temperature_ok(t_val):
            return (f'enabled=true, но harness.temperature — не число '
                    f'в диапазоне 0–2 ({t_val!r})')

    # Уровень усилия размышлений (п111; п112 — max/xhigh): если задан
    # (не None) — одно из low/medium/high/max/xhigh; мусор — отказ
    # старта (иначе провайдер отверг бы вызов в рантайме)
    re_val = harness_section.get('reasoning_effort')
    if re_val is not None and _harness_reasoning_effort(re_val) is None:
        return (f'enabled=true, но harness.reasoning_effort — не '
                f'low/medium/high/max/xhigh ({re_val!r})')
    return None


def harness_config_error(harness_section):
    """Валидация секции harness (HARNESS.md «Конфиг»): None — ошибок нет;
    строка — причина отказа стартовать.

    Правила: при enabled=true обязательна model — без неё демон
    отказывается стартовать (ошибка сразу на старте, а не на первом
    сообщении). Ключ endpoint'а (api_key) — в keyring (п106): в
    секции harness поля нет, опционален по замыслу. Отсутствие
    секции (не dict) — НЕ ошибка: действуют дефолты (enabled=false).
    Вызывается демоном на старте (AgentDaemon); CLI харнес-конфиг не
    валидирует — load() терпит отсутствующий и битый файл.

    Лишние/неизвестные ключи в секции harness — не фатально: демон
    стартует, но предупреждение пишется в logs.jsonl (stderr у
    detached-демона может быть пуст — потому не warnings, а логгер).
    """
    if not isinstance(harness_section, dict):
        return None
    if not _harness_enabled(harness_section):
        return None
    err = _harness_field_errors(harness_section)
    if err:
        return err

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
        err = _harness_mcp_error(mcp)
        if err:
            return err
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
# команд/кода (logs.jsonl) и строках истории REPL не оставляют
# секретов на диске. Паттерны: бот-токен (цифры:длинная строка),
# api_hash (32 hex), Bearer, вид key=value.
_SECRET_PATTERNS = (
    re.compile(r'\b\d{8,10}:[A-Za-z0-9_-]{30,}'),        # бот-токен
    re.compile(r'\b[0-9a-fA-F]{32}\b'),                  # api_hash
    re.compile(r'\bBearer\s+[A-Za-z0-9._~+/=-]+', re.I),  # Bearer <token>
    re.compile(r'\b(token|api_key|api_hash|auth|key|secret)'
               r'\s*[:=]\s*[^\s,;]+', re.I),             # key=value
)


def _mask_secret_match(match):
    matched = match.group(0)
    if matched[:6].lower() == 'bearer':
        return 'Bearer [masked]'
    kv = re.match(r'([A-Za-z_]+)\s*[:=]', matched)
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


# ---- секреты (п103 уровень 1, п106) ------------------------------------------
# Реестр полей — в secrets_store (SECRET_FIELDS); доступ — только
# keyring (Config._secret_get); plaintext в конфиге не читается:
# полей в схеме нет, легаси-значения игнорируются.


class ConfigCoreMixin:
    """Файл конфигурации (чтение/запись), токен бота, секреты (keyring).

    Перенос из Config (R0904 — п150)."""

    # ---- чтение/запись ----------------------------------------------------
    def load(self):
        """load: чтение JSONC-конфига (нет/битый — дефолты, клиент не падает)."""
        try:
            # utf-8-sig: терпим BOM (файл мог быть сохранён Блокнотом/
            # PowerShell); newline='': CRLF/LF сохраняются как есть
            # (п122: хирургическая запись работает со спанами исходного
            # текста). Формат — JSONC (комментарии // и /* */, п122)
            with open(self.path, encoding='utf-8-sig', newline='') as file:
                loaded = jsonc.loads(file.read())
            if isinstance(loaded, dict):
                # фильтр схемы: неизвестные ключи (в т.ч. легаси
                # рантайм-данных files/chats/last_offset) — игнорируются
                self.data.update(
                    {k: value for k, value in loaded.items() if k in self.data})
        except FileNotFoundError:
            pass
        except (jsonc.JsoncError, OSError):
            pass  # битый конфиг не должен ронять клиент

    def save(self):
        # п122 (решение Д3 владельца 2026-12-26): хирургическая запись
        # с сохранением комментариев (JSONC): неизменённые участки
        # текста не трогаются, новое поле — с автокомментарием.
        # Файл отсутствует/не разобран (или точечная правка недоступна —
        # несколько полей в строке) — полная перезапись json.dump.
        # Без изменений файл не трогается.
        """save: хирургическая запись JSONC с сохранением комментариев (п122)."""
        security.create_private_dir(self.path.parent)
        raw = None
        new_text = None
        if self.path.is_file():
            try:
                with open(self.path, encoding='utf-8-sig',
                          newline='') as file:
                    raw = file.read()
                new_text, _added, _removed = jsonc.sync_text(raw,
                                                             self.data)
            except (OSError, ValueError):
                new_text = None
        if raw is not None and new_text is not None and new_text == raw:
            return    # нет изменений — файл не трогаем
        tmp = self.path.with_name(self.path.name + '.tmp')
        with open(tmp, 'w', encoding='utf-8', newline='') as file:
            if new_text is not None:
                file.write(new_text)
            else:
                json.dump(self.data, file, ensure_ascii=False, indent=2)
        security.harden_file(tmp)
        tmp.replace(self.path)
        security.harden_file(self.path)

    # ---- токен --------------------------------------------------------------
    # Секреты читаются только из keyring (_secret_get, п106): в схеме
    # конфига секретных полей нет, легаси-plaintext старых конфигов
    # игнорируется.
    @property
    def token(self):
        """token: токен бота из keyring."""
        return self._secret_get('token')

    @property
    def token_source(self):
        """token_source: источник токена ('keyring' или None — для status)."""
        try:
            if self._secrets.has('token') and self._secrets.get('token'):
                return 'keyring'
        except SecretError:
            pass
        return None

    def set_token(self, token):
        """Сохранить токен бота: только keyring (п103 уровень 1, п106 —
        в конфиге секретных полей нет)."""
        self._secrets.set('token', token)

    def clear_token(self):
        """Удалить токен из keyring (если есть).

        SecretError (keyring недоступен) — наружу: удаление не
        подтверждено, вызывающий сообщает с подсказкой."""
        if self._secrets.has('token'):
            self._secrets.delete('token')

    def set_secret(self, name, value):
        """Записать секрет по имени поля (команда secrets): только
        keyring. SecretError — keyring недоступен (вызывающий
        сообщает с подсказкой)."""
        if name not in FIELD_NAMES:
            raise ValueError(f'неизвестное поле секрета: {name}')
        self._secrets.set(name, value)

    def delete_secret(self, name):
        """Удалить секрет из keyring (команда secrets)."""
        if name not in FIELD_NAMES:
            raise ValueError(f'неизвестное поле секрета: {name}')
        if self._secrets.has(name):
            self._secrets.delete(name)

    def secret_status(self, name):
        """Статус поля секрета: 'keyring' — задан, None — не задан
        (п106: plaintext в конфиге больше не читается)."""
        try:
            if self._secrets.has(name) and self._secrets.get(name):
                return 'keyring'
        except SecretError:
            pass
        return None


class ConfigUserModeMixin:
    """Бэкенд, user-режим (API-реквизиты, телефон), лимиты, анти-flood.

    Перенос из Config (R0904 — п150)."""

    # ---- бэкенд и user-режим -------------------------------------------------
    @property
    def backend(self):
        """backend: бэкенд ('bot'|'user'; дефолт — bot)."""
        return self.data.get('backend') or 'bot'

    def set_backend(self, backend):
        """set_backend: сменить бэкенд ('bot'|'user')."""
        self.data['backend'] = backend
        self.save()

    @property
    def user_api_id(self):
        """user_api_id: api_id user-режима (keyring, int)."""
        value = self._secret_get('user_api_id')
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return value

    @property
    def user_api_hash(self):
        """user_api_hash: api_hash user-режима (keyring)."""
        return self._secret_get('user_api_hash')

    def set_user_api(self, api_id, api_hash):
        """Сохранить API-реквизиты user-режима: только keyring (п103
        уровень 1 — phone/id по решению владельца тоже в keyring;
        п106 — в конфиге полей нет)."""
        self._secrets.set('user_api_id', str(api_id))
        self._secrets.set('user_api_hash', api_hash)

    @property
    def user_phone(self):
        """user_phone: телефон user-режима (keyring)."""
        return self._secret_get('user_phone')

    def set_user_phone(self, phone):
        """Сохранить телефон user-режима: только keyring (п103
        уровень 1, п106)."""
        self._secrets.set('user_phone', phone)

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

    @property
    def history_max_messages(self):
        """Лимит сообщений истории REPL (chatting); 0 — без лимита."""
        return self._limit(self.data, 'history_max_messages', 10000)

    @property
    def history_max_mb(self):
        """Лимит мегабайт истории REPL (chatting); 0 — без лимита."""
        try:
            value = float(self.data.get('history_max_mb', 100))
        except (TypeError, ValueError):
            return 100.0
        return value if value > 0 else 0.0

    @property
    def inbox_max_messages(self):
        """Лимит сообщений inbox агент-сессии; 0 — без лимита."""
        return self._limit(self.data, 'inbox_max_messages', 10000)

    @property
    def inbox_max_mb(self):
        """Лимит мегабайт inbox агент-сессии; 0 — без лимита."""
        try:
            value = float(self.data.get('inbox_max_mb', 100))
        except (TypeError, ValueError):
            return 100.0
        return value if value > 0 else 0.0


class ConfigAgentMixin:
    """Агент-демон: белый список, сокет, владелец, порог бана, логи, реестр рантайма.

    Перенос из Config (R0904 — п150)."""

    # ---- белый список агент-сессии -------------------------------------------
    @property
    def agent_allow(self):
        """Белый список агент-сессии: ID АВТОРОВ (строки); чат-записи
        двери не открывают (решение владельца 2026-12-19).
        None — не задан (ключ отсутствует, пуст или не список)."""
        value = self.data.get('agent_allow')
        if not isinstance(value, list):
            return None
        out = []
        for x in value:
            id_str = str(x).strip()
            if id_str and id_str not in out:
                out.append(id_str)
        return out or None

    def whitelist_add(self, author_id):
        """Добавить ID в белый список (agent_allow) и сохранить конфиг.
        Возвращает (ok, allow) — False, если ID уже в списке (no-op,
        конфиг не переписываем). Нормализация как agent_allow."""
        id_str = str(author_id).strip()
        if not id_str:
            raise ValueError('пустой id')
        current = self.data.get('agent_allow')
        if not isinstance(current, list):
            current = []
        if id_str in [str(x).strip() for x in current]:
            return False, current
        current.append(id_str)
        self.data['agent_allow'] = current
        self.save()
        return True, current

    def whitelist_del(self, author_id):
        """Удалить ID из белого списка (agent_allow) и сохранить конфиг.
        Возвращает (ok, allow) — False, если ID не в списке."""
        id_str = str(author_id).strip()
        current = self.data.get('agent_allow')
        if not isinstance(current, list):
            return False, []
        new = [x for x in current if str(x).strip() != id_str]
        if len(new) == len(current):
            return False, current
        self.data['agent_allow'] = new
        self.save()
        return True, new

    # ---- сокет агент-демона --------------------------------------------------
    @property
    def agent_port(self):
        """Порт сокета агент-демона (TCP 127.0.0.1); мусор — дефолт 8765."""
        value = self._num(self.data, 'agent_port', 8765)
        return value if 1 <= value <= 65535 else 8765

    @property
    def agent_auth(self):
        """Auth-токен сокета агент-демона (строка; None — не задан):
        keyring (п103 уровень 1, п106 — в конфиге поля нет)."""
        return self._secret_get('agent_auth')

    def ensure_agent_auth(self):
        """Гарантировать auth-токен: нет — сгенерировать и сохранить
        в keyring (п103 уровень 1, п106 — plaintext в конфиге не
        пишется, поля в схеме нет).

        Вызывается на старте agent serve (родителем до spawn); клиенты
        читают тот же токен из того же хранилища — отдельной точки
        встречи не нужно (решение владельца, 2026-12-17).
        """
        if not self.agent_auth:
            self._secrets.set('agent_auth', secrets.token_hex(16))
        return self.agent_auth

    # ---- ID владельца (п107: одно значение; п109: owner_id) -------------------
    @property
    def owner_id(self):
        """ID владельца (строка); None — не задан (ключа нет, пустой
        или не строка). Обратной совместимости нет (п107/п109):
        легаси-список admins и прежнее имя admin_user_id старых
        конфигов игнорируются."""
        value = self.data.get('owner_id')
        if not isinstance(value, str):
            return None
        return value.strip() or None

    # ---- порог бана за промпт-хаки -------------------------------------------
    @property
    def hack_ban_threshold(self):
        """Лимит попыток промпт-хака: бан при ПРЕВЫШЕНИИ (count > порог).
        None — бан выключен (≤0 в конфиге или мусор)."""
        value = self._num(self.data, 'hack_ban_threshold', 3)
        return value if value > 0 else None

    @property
    def ban_log_messages(self):
        """Сколько последних сообщений автора писать в лог при бане
        (logs.jsonl); 0 — без сообщений (только события)."""
        value = self._num(self.data, 'ban_log_messages', 10)
        return value if value > 0 else 0

    @property
    def spam_max_per_min(self):
        """Лимит входящих сообщений от одного автора в минуту (п20);
        None — лимит выключен (≤0 в конфиге или мусор)."""
        value = self._num(self.data, 'spam_max_per_min', 60)
        return value if value > 0 else None

    @property
    def log_max_mb(self):
        """Размер одного файла лога logs.jsonl в МБ (по умолчанию 5)."""
        value = self._num(self.data, 'log_max_mb', 5.0, float)
        return value if value > 0 else 5.0

    @property
    def log_backups(self):
        """Сколько ротационных файлов лога держать (по умолчанию 3)."""
        value = self._num(self.data, 'log_backups', 3)
        return value if value >= 0 else 3

    @property
    def send_md(self):
        """Отправка с markdown по умолчанию (конвертация в HTML).
        None/мусор — дефолт True; строки 'false'/'0'/'no'/'off' — False."""
        value = self.data.get('send_md', True)
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().lower() not in ('false', '0', 'no', 'off', '')
        return bool(value)

    # ---- прочее ---------------------------------------------------------------
    @property
    def runtime(self):
        """Реестр рантайм-данных (п108, решение владельца 2026-12-24):
        SQLite runtime.db рядом с конфигом — знакомые файлы/чаты и
        offset поллинга (конфиг — только статические настройки).
        Ленивое создание."""
        if self._runtime is None:
            self._runtime = runtime_store.RuntimeErrorStore(
                self.path.parent / 'runtime.db',
                retention_days=self.data.get('files_retention_days'))
        return self._runtime

    @property
    def last_offset(self):
        """Offset поллинга getUpdates (watch) — реестр (п108)."""
        return self.runtime.get_last_offset()

    def set_last_offset(self, value):
        """Сохранить offset поллинга (реестр — п108)."""
        self.runtime.set_last_offset(value)

    def remember_chat(self, chat_id, title, username=None):
        """Запомнить чат из обновления (реестр — п108).
        Возвращает True, если были изменения."""
        return self.runtime.remember_chat(chat_id, title, username)


class Config(ConfigCoreMixin,
             ConfigUserModeMixin,
             ConfigAgentMixin,
             ConfigHarnessCoreMixin,
             ConfigHarnessBehaviorMixin,
             ConfigHarnessDataMixin):
    """Конфигурация tg-cli: файл настроек и доступ к секретам."""

    def __init__(self, path=None, secrets=None):  # pylint: disable=redefined-outer-name
        self.path = Path(path) if path else DEFAULT_PATH
        # Хранилище секретов (п103 уровень 1, решение владельца
        # 2026-12-23): keyring по умолчанию (MemoryStore — хук
        # окружения TG_CLI_SECRETS_MEMORY); инъекция Config(secrets=…)
        # — для юнит-тестов и демо
        self._secrets = secrets if secrets is not None else default_store()
        # Секретных полей в схеме нет (п106): токен, user_api_id,
        # user_api_hash, user_phone, agent_auth, harness.api_key,
        # harness.websearch_api_key — только keyring. Легаси-ключи
        # старых конфигов load() игнорирует (фильтр по self.data).
        self.data = {
            'files_retention_days': 30,  # TTL реестра файлов, дни (п108,
                                         # владелец 2026-12-25: «по
                                         # времени, как у Telegram»;
                                         # ≤0 — без чистки)
            'backend': 'bot',       # 'bot' | 'user' — активный бэкенд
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
            # Распознавание речи (читает voice.py; п137 — ключи в схеме,
            # иначе load() отбрасывает их из файла как «неизвестные»):
            # модель — имя faster-whisper (None — small); язык — явный
            # (None — ru, пустая строка — авто-определение)
            'voice_model': None,
            'voice_language': None,
            # Устройство разбора голоса (п212): GPU/GPUX/CPU/CPUX,
            # регистр не важен (X — номер устройства); устройства нет
            # в системе — запуск на доступном; не задан — CPU
            'voice_regognition_device': None,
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
                                       # auth-токен — в keyring (п106:
                                       # генерится при первом запуске
                                       # agent serve)
            'owner_id': None,           # владелец (п107 — одно значение;
                                        # п109 — имя owner_id): ID
                                        # пользователя (строка), ЧЬИ
                                        # КОМАНДЫ можно исполнять на
                                        # компьютере; None — не задан;
                                        # остальным — только ответ в
                                        # переписке. Легаси-список admins
                                        # и прежнее имя admin_user_id
                                        # игнорируются
            'hack_ban_threshold': 3,   # попыток промпт-хака до бана:
                                       # бан при ПРЕВЫШЕНИИ порога
                                       # (count > порог); ≤0 — бан выключен
            'ban_log_messages': 10,    # последних сообщений автора писать
                                       # в лог при бане (logs.jsonl);
                                       # ≤0 — без сообщений (только события)
            'spam_max_per_min': 60,    # п20: лимит входящих сообщений от
                                       # одного автора в минуту (окно 60 с);
                                       # сверх — отбрасываются со счётчиком
                                       # в agent status (spam_drops);
                                       # админам не применяется (сообщения
                                       # владельца — не спам); ≤0 — выключен
            'log_max_mb': 5,           # общий лог logs.jsonl: ротация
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
        # п108: рантайм-данные — в реестре (runtime.db), не в конфиге;
        # легаси-ключи (files/chats/last_offset) в схеме нет —
        # игнорируются (код миграции удалён по решению владельца
        # 2026-12-25: перенос на живой машине завершён)
        self._runtime = None
        self.load()

    # ---- секреты: только keyring (п103 уровень 1, п106) ---------------------
    def _secret_get(self, name):
        """Прочитать секрет из keyring. None — не задан. Ошибка
        keyring'а чтение не роняет."""
        try:
            if self._secrets.has(name):
                value = self._secrets.get(name)
                if value:
                    return str(value).strip()
        except SecretError:
            pass
        return None

    @staticmethod
    def _num(data, key, default, cast=int):
        """Числовое значение ключа: мусор — default (cast — int/
        float; п203, батч A — общий бойтлейп числовых свойств
        ConfigAgentMixin, стиль _limit/_harness_num)."""
        try:
            return cast(data.get(key, default))
        except (TypeError, ValueError):
            return default

    # ---- лимиты историй -------------------------------------------------------
    @staticmethod
    def _limit(data, key, default):
        """Целое значение лимита; мусорное/отрицательное — default."""
        try:
            value = int(data.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else 0

    def _harness_num(self, key, minimum=0):
        """Целочисленный ключ harness: мусор/ниже minimum — дефолт ключа."""
        try:
            value = int(self.harness.get(key, HARNESS_DEFAULTS[key]))
        except (TypeError, ValueError):
            return HARNESS_DEFAULTS[key]
        return value if value >= minimum else HARNESS_DEFAULTS[key]

    def _harness_float(self, key, minimum=0):
        """Числовой ключ harness (float): мусор/ниже minimum — дефолт
        ключа (стиль _harness_num)."""
        try:
            value = float(self.harness.get(key, HARNESS_DEFAULTS[key]))
        except (TypeError, ValueError):
            return float(HARNESS_DEFAULTS[key])
        return value if value >= minimum else float(HARNESS_DEFAULTS[key])

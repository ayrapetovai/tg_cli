"""Дефолты harness и harness-мантии конфига tg-cli.

HARNESS_DEFAULTS, harness-хелперы (_harness_enabled,
_harness_temperature_ok, _harness_reasoning_effort) и 3
harness-мантии перенесены дословно из config.py (п152,
C0302 — размер модуля). config.py ре-экспортирует их —
пути импорта внешних пользователей не меняются.
"""
import os
from pathlib import Path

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
    'reasoning_effort': None,     # уровень усилия размышлений (п111;
                                  # п112 — max/xhigh): low/medium/
                                  # high/max/xhigh для провайдера;
                                  # None — не передавать; только ходы
                                  # админа (решение владельца
                                  # 2026-12-24)
    'verbosity': 'dialog',        # режим промежуточного вывода хода
                                  # (п118, решение владельца
                                  # 2026-12-25): dialog — только
                                  # ответ; verbose — сводка
                                  # активностей дописывается в
                                  # ответ хода; verbatim —
                                  # зарезервирован (размышления +
                                  # счётчики — не реализован,
                                  # работает как dialog)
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
    # send — для контроля (другой чат, цитата, квитанция)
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
    # Ключ websearch — в keyring (п106): в секции harness поля нет
    'websearch_max_per_day': 100,    # дневной потолок поисков на
                                    # демон (защита от зациклившегося
                                    # tool-call; 0 — не ограничен;
                                    # счётчик в памяти, сброс при
                                    # рестарте — как TokenBudget)
    'webfetch_max_chars': 20000,     # потолок усечения текста
                                    # страницы webfetch (символы)
    'webfetch_allow_private': False,  # п51 (решение владельца
                                    # 2026-12-26): SSRF-фильтр
                                    # webfetch — loopback/приватные/
                                    # link-local-адреса блокируются;
                                    # True — фильтр выключен (локальные
                                    # эндпоинты)
    'queue_max': 10,               # п52 (решение владельца
                                    # 2026-12-26): потолок очереди
                                    # харнеса (записей); переполнение —
                                    # отбрасывание нового сообщения со
                                    # счётчиком и уведомлением в чат;
                                    # 0 — не ограничен
    # MCP (HARNESS.md «MCP: план поддержки», фаза 1): конфигурация
    # локальных stdio-серверов; клиент — фаза 2
    'mcp': None,                  # map имя сервера → конфиг
                                  # ({command: [массив строк], env?: {},
                                  #  cwd?: строка, disabled?: false});
                                  # None — серверов нет
    'mcp_call_timeout': 60,       # потолок вызова инструмента MCP (сек;
                                  # 0 — без потолка)
}


def _harness_enabled(harness):
    """harness.enabled: bool или строка ('true'/'1'/'yes'/'on' — истина)."""
    value = harness.get('enabled', False)
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes', 'on')
    return bool(value)


def _harness_temperature_ok(value):
    """Значение температуры валидно: число (или числовая строка) в
    диапазоне 0–2 (границы llama.cpp; п57). None/bool/мусор — не
    валидно; nan/inf — вне диапазона (сравнения с nan дают False)."""
    if isinstance(value, bool):
        return False
    try:
        temp = float(value)
    except (TypeError, ValueError):
        return False
    return 0.0 <= temp <= 2.0


def _harness_reasoning_effort(value):
    """harness.reasoning_effort → нормализованное значение (п111;
    п112 — max/xhigh): None — не задано/мусор (провайдеру не
    передаём); иначе одно из low/medium/high/max/xhigh (строка,
    регистр и пробелы не важны)."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if value in ('low', 'medium', 'high', 'max', 'xhigh') else None


class ConfigHarnessCoreMixin:
    """Харнес: endpoint, модель, контекст, компактификация, генерация.

    Перенос из Config (R0904 — п150)."""

    # ---- харнес (LLM-ассистент внутри демона, HARNESS.md) -------------------
    @property
    def harness(self):
        """Секция harness (dict). Ключа нет / мусор (не dict) — дефолты
        (HARNESS_DEFAULTS)."""
        value = self.data.get('harness')
        return value if isinstance(value, dict) else HARNESS_DEFAULTS

    @property
    def harness_enabled(self):
        """Харнес включён (bool); дефолт — False."""
        return _harness_enabled(self.harness)

    @property
    def harness_base_url(self):
        """OpenAI-совместимый endpoint (строка; дефолт — localhost:
        аудит п73, дефолт не выводит данные чатов на внешний
        endpoint)."""
        value = str(self.harness.get('base_url') or '').strip()
        return value or HARNESS_DEFAULTS['base_url']

    @property
    def harness_api_key(self):
        """Ключ endpoint (строка; None — не задан): keyring (п103
        уровень 1, п106 — в конфиге поля нет)."""
        return self._secret_get('harness_api_key')

    def set_harness_api_key(self, key):
        """Сохранить API-ключ endpoint'а харнеса: только keyring
        (п103 уровень 1, п106)."""
        self._secrets.set('harness_api_key', key)

    @property
    def harness_model(self):
        """Имя модели (строка; None — не задана)."""
        value = str(self.harness.get('model') or '').strip()
        return value or None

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
        value = str(self.harness.get('compaction_model') or '').strip()
        return value or None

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
        value = self.harness.get('temperature')
        if not _harness_temperature_ok(value):
            return HARNESS_DEFAULTS['temperature']
        return float(value)

    @property
    def harness_reasoning_effort(self):
        """Уровень усилия размышлений провайдеру (п111, владелец
        2026-12-24; п112 — max/xhigh): low/medium/high/max/xhigh или
        None (не задано/мусор — не передаём). Шлётся ТОЛЬКО ходами
        админа (параметр только для админа — решение 2026-12-24);
        жёсткий отказ старта при enabled — harness_config_error."""
        return _harness_reasoning_effort(
            self.harness.get('reasoning_effort'))


class ConfigHarnessBehaviorMixin:
    """Поведение хода харнеса: промпты, AGENTS.md, инструменты, подтверждения, зеркалирование.

    Перенос из Config (R0904 — п150)."""

    @property
    def harness_verbosity(self):
        """Режим промежуточного вывода хода (п118, решение владельца
        2026-12-25): dialog (дефолт — только ответ) / verbose (сводка
        активностей дописывается демоном в ответ хода; только ходы
        админа — user-роли всегда dialog, параметр на них не действует)
        / verbatim (зарезервирован: размышления + счётчики тулзов —
        не реализован, поведение как dialog). Мусор/пусто — dialog."""
        value = self.harness.get('verbosity')
        if not isinstance(value, str):
            return HARNESS_DEFAULTS['verbosity']
        value = value.strip().lower()
        return value if value in ('dialog', 'verbose', 'verbatim') \
            else HARNESS_DEFAULTS['verbosity']

    @property
    def harness_counter_update_interval(self):
        """Интервал сохранения счётчиков токенов (п92, владелец
        2026-12-22): минуты (дробные допустимы). 0 — периодическое
        сохранение выключено (только при выключении демона).
        Мусор/отрицательное/bool — дефолт 30."""
        value = self.harness.get('counter_update_interval')
        if isinstance(value, bool):
            return float(HARNESS_DEFAULTS['counter_update_interval'])
        try:
            interval = float(value)
        except (TypeError, ValueError):
            return float(HARNESS_DEFAULTS['counter_update_interval'])
        if interval != interval or interval in (float('inf'), float('-inf')) or interval < 0:  # pylint: disable=comparison-with-itself
            return float(HARNESS_DEFAULTS['counter_update_interval'])
        return interval

    @property
    def harness_prompts(self):
        """Override системных промптов: {'admin': ..., 'user': ...};
        None для роли — дефолт в коде."""
        value = self.harness.get('prompts')
        prompts = value if isinstance(value, dict) else {}
        out = {}
        for role in ('admin', 'user'):
            prompt = str(prompts.get(role) or '').strip()
            out[role] = prompt or None
        return out

    @property
    def harness_workdir(self):
        """База относительных путей и корень поиска файловых
        инструментов (строка; дефолт — cwd процесса демона). Ограничение
        доступа снято (решение владельца 2026-12-18): доступны любые
        пути по всей системе."""
        value = str(self.harness.get('workdir') or '').strip()
        return value or os.getcwd()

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
        value = str(self.harness.get('agents_md_global') or '').strip()
        return value or None

    @property
    def harness_agents_md_extra(self):
        """Доп. источники инструкций: список строк (пути с ~
        раскрытием и glob-шаблоны); мусор (не список) — пусто."""
        value = self.harness.get('agents_md_extra')
        if not isinstance(value, list):
            return []
        return [str(x).strip() for x in value if str(x or '').strip()]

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
    def harness_queue_max(self):
        """Потолок очереди харнеса (записей; п52, решение владельца
        2026-12-26: дефолт 10, 0 — не ограничен; мусор/отрицательное —
        дефолт). Переполнение — отбрасывание НОВОГО сообщения (порядок
        чата важен) со счётчиком harness_dropped (agent status),
        аудитом в журнале и уведомлением в чат происхождения."""
        return self._harness_num('queue_max')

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


class ConfigHarnessDataMixin:
    """Данные и инструменты харнеса: сессии, история чата, websearch/webfetch, MCP.

    Перенос из Config (R0904 — п150)."""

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
        value = str(self.harness.get('session_path') or '').strip()
        if not value:
            return None
        path = Path(value)
        if not path.is_absolute():
            path = Path(self.path).parent / path
        return str(path)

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
        value = str(self.harness.get('chat_history_path') or '').strip()
        if not value:
            return None
        path = Path(value)
        if not path.is_absolute():
            path = Path(self.path).parent / path
        return str(path)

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
        value = str(self.harness.get('websearch_provider') or '').strip().lower()
        return value or HARNESS_DEFAULTS['websearch_provider']

    @property
    def harness_websearch_api_key(self):
        """Ключ websearch (строка; None — keyless-режим): keyring
        (п103 уровень 1, п106 — в конфиге поля нет)."""
        return self._secret_get('websearch_api_key')

    def set_websearch_api_key(self, key):
        """Сохранить ключ websearch: только keyring (п103 уровень 1,
        п106)."""
        self._secrets.set('websearch_api_key', key)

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
    def harness_webfetch_allow_private(self):
        """Обход SSRF-фильтра webfetch (bool; дефолт False —
        loopback/приватные/link-local-адреса блокируются, п51,
        решение владельца 2026-12-26; True — фильтр выключен для
        локальных эндпоинтов)."""
        return bool(self.harness.get('webfetch_allow_private', False))

    @property
    def harness_mcp(self):
        """MCP-серверы (HARNESS.md «MCP: план поддержки»): map имя
        сервера → конфиг; мусор (не dict) — пустой map. Структура
        каждого сервера проверяется harness_config_error на старте
        демона."""
        value = self.harness.get('mcp')
        return value if isinstance(value, dict) else {}

    @property
    def harness_mcp_call_timeout(self):
        """Потолок вызова инструмента MCP (сек); 0 — без потолка;
        мусор/ниже 0 — дефолт."""
        return self._harness_num('mcp_call_timeout')

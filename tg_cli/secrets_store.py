# -*- coding: utf-8 -*-
"""Хранилище секретов: keyring как обязательная зависимость (п103
уровень 1, решения владельца 2026-12-23).

Все секреты (токен бота, api_id/api_hash/телефон user-режима,
auth-токен сокета агент-демона, api_key endpoint'а харнеса, ключ
websearch) хранятся ТОЛЬКО в keyring ОС — сервис 'tg-harness'
(Windows: Credential Manager; Linux: SecretService/KWallet;
macOS: Keychain). Конфиг секретов не содержит: легаси-текст
старых конфигов игнорируется (решение владельца 2026-12-23: демон
на старте не мигрирует и конфиг не пишет). Пароль Telegram (2FA)
не хранится нигде (решение владельца): вводится скрытым prompt'ом
только на время входа.

MemoryStore — тестовый хук (окружение TG_CLI_SECRETS_MEMORY) и
демо: словарь в памяти, на диск ничего не пишет. KeyringStore —
ленивый импорт пакета keyring (обязательная зависимость:
pip install keyring; installer проверяет её до установки).

Хранилище кешируется на процесс (default_store): все Config одного
процесса видят одно и то же хранилище (инъекции тестов).
"""

import os

# Имя сервиса keyring — фиксированное (решение владельца 2026-12-23:
# без хвоста от каталога конфига; все конфиги одного пользователя
# разделяют записи сервиса)
SERVICE = 'tg-harness'

# Тестовый хук: непустое значение → MemoryStore вместо keyring.
# run_all.py его ставит: регрессия герметична — тесты не трогают
# настоящий keyring ОС (ни чтение реальных секретов, ни запись).
MEMORY_ENV = 'TG_CLI_SECRETS_MEMORY'

# Реестр секретных полей: (имя в keyring, прежний путь в config.json
# (точечный, для CLI/отчётов), описание). Идентификаторы (телефон,
# api_id) — тоже в keyring (решение владельца 2026-12-23). Пароль
# Telegram (2FA) отсутствует намеренно — не хранится нигде.
SECRET_FIELDS = (
    ('token', 'token', 'токен бота'),
    ('user_api_id', 'user_api_id', 'api_id user-режима'),
    ('user_api_hash', 'user_api_hash', 'api_hash user-режима'),
    ('user_phone', 'user_phone', 'телефон user-режима'),
    ('agent_auth', 'agent_auth', 'auth-токен сокета агент-демона'),
    ('harness_api_key', 'harness.api_key', 'API-ключ endpoint\'а харнеса'),
    ('websearch_api_key', 'harness.websearch_api_key', 'ключ websearch'),
)

FIELD_NAMES = tuple(field[0] for field in SECRET_FIELDS)

# Поля, вводимые видимым prompt'ом (идентификаторы, не пароли):
# набор вслепую неудобон, значения не секреты уровня пароля.
# Остальные — только скрытый ввод (getpass), решение владельца.
VISIBLE_FIELDS = ('user_api_id', 'user_phone')


class SecretError(RuntimeError):
    """Keyring недоступен/сбой: текст сообщения — с подсказкой
    исправления (pip install keyring и т.п.)."""


class MemoryStore:
    """Секреты в памяти (тесты/демо): на диск ничего не пишет.

    Глобально кешируется default_store'ом на процесс; инъекция в
    Config(secrets=...) — для юнит-тестов без окружения.
    """

    def __init__(self):
        self._data = {}

    def has(self, name):
        """has: секрет задан (в памяти)."""
        return name in self._data

    def get(self, name):
        """get: значение секрета из памяти (None — нет)."""
        return self._data.get(name)

    def set(self, name, value):
        """set: записать секрет в память."""
        self._data[name] = str(value)

    def delete(self, name):
        """delete: удалить секрет из памяти."""
        self._data.pop(name, None)

    def purge(self):
        """Удалить все записи (uninstall): сколько удалено."""
        count = len(self._data)
        self._data.clear()
        return count


class KeyringStore:
    """Секреты в keyring ОС (сервис SERVICE).

    Импорт пакета keyring — ленивый (первое обращение): без пакета
    чтение возвращает «не задан» (п106: фолбэка на plaintext нет),
    а запись/миграция падают с понятной подсказкой.
    """

    def __init__(self, service=SERVICE):
        self.service = service
        self._keyring = None

    def _mod(self):
        if self._keyring is None:
            try:
                import keyring
            except ImportError:
                raise SecretError(
                    'keyring не установлен: секреты хранятся только в '
                    'keyring ОС (обязательная зависимость, п103 '
                    'уровень 1). Установка: pip install keyring') from None
            self._keyring = keyring
        return self._keyring

    def _fail(self, name, e):
        return SecretError(
            f'keyring ({self.service}/{name}): {e}. Проверь доступность '
            'хранилища секретов ОС (pip install keyring при отсутствии)')

    def has(self, name):
        """has: секрет задан в keyring (сбой хранилища — SecretError)."""
        try:
            return self._mod().get_password(self.service, name) is not None
        except SecretError:
            raise
        except Exception as e:
            raise self._fail(name, e) from None

    def get(self, name):
        """get: значение секрета из keyring (None — не задан)."""
        try:
            return self._mod().get_password(self.service, name)
        except SecretError:
            raise
        except Exception as e:
            raise self._fail(name, e) from None

    def set(self, name, value):
        """set: записать секрет в keyring (сервис tg-harness)."""
        try:
            self._mod().set_password(self.service, name, str(value))
        except SecretError:
            raise
        except Exception as e:
            raise self._fail(name, e) from None

    def delete(self, name):
        """delete: удалить секрет из keyring."""
        try:
            self._mod().delete_password(self.service, name)
        except SecretError:
            raise
        except Exception as e:
            raise self._fail(name, e) from None

    def purge(self):
        """Удалить все записи сервиса (uninstall, решение владельца
        2026-12-23): best-effort по реестру полей — keyring не умеет
        перечислять записи сервиса, незнакомые поля (будущие версии)
        остаются. Возвращает число удалённых записей."""
        mod = self._mod()   # SecretError, если пакета нет — на отчёт
        count = 0
        for name in FIELD_NAMES:
            try:
                mod.delete_password(self.service, name)
                count += 1
            except Exception:
                pass        # записи нет — норма
        return count


# Кеш на процесс: все Config одного процесса видят одно хранилище
_store = None


def default_store():
    """Хранилище по умолчанию: MemoryStore (хук окружения) или
    KeyringStore (=keyring ОС, обязательная зависимость)."""
    global _store  # pylint: disable=global-statement (кеш на процесс)
    if _store is None:
        if os.environ.get(MEMORY_ENV):
            _store = MemoryStore()
        else:
            _store = KeyringStore()
    return _store

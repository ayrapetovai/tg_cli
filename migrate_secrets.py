#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Однократная миграция plaintext-секретов из config.json в keyring
(п103 уровень 1; решение владельца 2026-12-23: миграция — разовая
админ-операция, не рантайм-логика демона — демон только читает
секреты и config.json на старте не пишет).

Запуск — один раз после pull версии ниже 1.48.209: plaintext-секреты
переносятся в keyring ОС (сервис 'tg-harness'), config.json
перезаписывается чистым. Плейсхолдеры шаблона (<...>) не мигрируются.
Миграция идемпотентна: повторный запуск — мигрировать нечего.

Использование: python migrate_secrets.py [--config PATH]
  --config PATH — файл конфига (дефолт: ~/.tg_cli/config.json).

keyring — обязательная зависимость: без пакета — понятная ошибка
(pip install keyring), миграция не выполняется.
"""
import argparse
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from tg_cli.config import DEFAULT_PATH, Config, is_placeholder  # noqa: E402
from tg_cli.secrets_store import (SECRET_FIELDS, SecretError,  # noqa: E402
                                  default_store)


def _get(data, dotted):
    """Значение по точечному пути в данных конфига (None — нет)."""
    cur = data
    for part in dotted.split('.'):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _blank(data, dotted):
    """Обнулить значение по точечному пути (None)."""
    parts = dotted.split('.')
    cur = data
    for part in parts[:-1]:
        if not isinstance(cur, dict):
            return
        cur = cur.get(part)
    if isinstance(cur, dict):
        cur[parts[-1]] = None


def migrate(config_path, store=None):
    """Перенести plaintext-секреты в keyring. Возвращает список имён
    перенесённых полей (для отчёта). SecretError — keyring недоступен;
    OSError — чтение/запись конфига."""
    cfg = Config(str(config_path))
    if store is None:
        store = default_store()
    moved = []
    for name, dotted, _desc in SECRET_FIELDS:
        v = _get(cfg.data, dotted)
        if v is None or not str(v).strip() or is_placeholder(v):
            continue
        store.set(name, str(v).strip())
        _blank(cfg.data, dotted)
        moved.append(name)
    if moved:
        cfg.save()
    return moved


def main(argv=None):
    # Стабильный UTF-8 вывод в консолях Windows (как в installer.py)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    p = argparse.ArgumentParser(
        prog='migrate_secrets.py',
        description='Однократная миграция plaintext-секретов из '
                    'config.json в keyring (п103 уровень 1)')
    p.add_argument('--config', metavar='PATH', default=None,
                   help=f'файл конфига (дефолт: {DEFAULT_PATH})')
    ns = p.parse_args(argv)
    path = Path(ns.config) if ns.config else DEFAULT_PATH
    if not path.is_file():
        print(f'конфиг не найден: {path}'
              + ('' if ns.config else ' — мигрировать нечего'))
        return 1 if ns.config else 0
    try:
        moved = migrate(path)
    except SecretError as e:
        print(f'миграция не выполнена: {e}')
        return 1
    except OSError as e:
        print(f'миграция не выполнена (конфиг): {e}')
        return 1
    if moved:
        print(f'В keyring перенесено: {", ".join(moved)}')
        print('открытые тексты срезаны из config.json')
    else:
        print('мигрировать нечего — plaintext-секретов в config.json нет')
    return 0


if __name__ == '__main__':
    sys.exit(main())
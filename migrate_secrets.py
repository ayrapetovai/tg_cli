#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Очистка config.json от секретных полей (п106; решение владельца
2026-12-24: секреты — только keyring, в схеме конфига секретных
полей нет).

Нетрывиальные значения (токен, api_id/api_hash/телефон, agent_auth,
api_key/websearch_api_key) переносятся в keyring ОС (сервис
'tg-harness') — страховка старых установок; затем ВСЕ секретные поля
УДАЛЯЮТ из config.json (не обнуление в null). Плейсхолдеры шаблона
(<...>) не мигрируются — только удаляются. Migration идемпотентна:
повторный запуск — чистить нечего.

Запуск — один раз после pull версии ниже 1.48.216.

Использование: python migrate_secrets.py [--config PATH]
  --config PATH — файл конфига (дефолт: ~/.tg_cli/config.json).

keyring — обязательная зависимость: без пакета — понятная ошибка
(pip install keyring); если переносить нечего (поля пустые/
плейсхолдеры), очистка выполняется и без keyring.
"""
import argparse
import json
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from tg_cli import security  # noqa: E402
from tg_cli.config import DEFAULT_PATH, is_placeholder  # noqa: E402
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


def _drop(data, dotted):
    """Удалить ключ по точечному пути (True — ключ удалён)."""
    parts = dotted.split('.')
    cur = data
    for part in parts[:-1]:
        if not isinstance(cur, dict):
            return False
        cur = cur.get(part)
    if isinstance(cur, dict) and parts[-1] in cur:
        del cur[parts[-1]]
        return True
    return False


def migrate(config_path, store=None):
    """Очистить config.json от секретных полей: нетрывиальные значения
    — в keyring, поля — удалены из файла. Возвращает (moved, dropped):
    имена перенесённых полей и удалённых ключей (точечные пути).
    SecretError — keyring недоступен (конфиг не тронут);
    OSError/ValueError — чтение конфига."""
    try:
        with open(config_path, encoding='utf-8-sig') as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise ValueError(f'битый JSON: {e}') from None
    if not isinstance(data, dict):
        raise ValueError('конфиг — не dict')
    if store is None:
        store = default_store()
    moved = []
    dropped = []
    for name, dotted, _desc in SECRET_FIELDS:
        v = _get(data, dotted)
        if v is None or not str(v).strip():
            # пустое/отсутствующее значение — поле всё равно удаляем
            if _drop(data, dotted):
                dropped.append(dotted)
            continue
        if is_placeholder(v):
            # плейсхолдер шаблона — не мигрируем, только удаляем
            if _drop(data, dotted):
                dropped.append(dotted)
            continue
        store.set(name, str(v).strip())
        if _drop(data, dotted):
            dropped.append(dotted)
        moved.append(name)
    if dropped:
        tmp = Path(config_path).with_name(Path(config_path).name + '.tmp')
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        security.harden_file(tmp)
        tmp.replace(config_path)
        security.harden_file(config_path)
    return moved, dropped


def main(argv=None):
    # Стабильный UTF-8 вывод в консолях Windows (как в installer.py)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    p = argparse.ArgumentParser(
        prog='migrate_secrets.py',
        description='Очистка config.json от секретных полей: значения '
                    '— в keyring, поля — удалены из файла (п106)')
    p.add_argument('--config', metavar='PATH', default=None,
                   help=f'файл конфига (дефолт: {DEFAULT_PATH})')
    ns = p.parse_args(argv)
    path = Path(ns.config) if ns.config else DEFAULT_PATH
    if not path.is_file():
        print(f'конфиг не найден: {path}'
              + ('' if ns.config else ' — чистить нечего'))
        return 1 if ns.config else 0
    try:
        moved, dropped = migrate(path)
    except SecretError as e:
        print(f'очистка не выполнена: {e}')
        return 1
    except (OSError, ValueError) as e:
        print(f'очистка не выполнена (конфиг): {e}')
        return 1
    if moved:
        print(f'В keyring перенесено: {", ".join(moved)}')
    if dropped:
        print(f'Из config.json удалены поля: {", ".join(dropped)}')
    if not moved and not dropped:
        print('config.json чист — секретных полей нет')
    return 0


if __name__ == '__main__':
    sys.exit(main())

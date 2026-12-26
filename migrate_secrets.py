#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Очистка конфига от секретных полей (п106; решение владельца
2026-12-24: секреты — только keyring, в схеме конфига секретных
полей нет).

Нетрывиальные значения (токен, api_id/api_hash/телефон, agent_auth,
api_key/websearch_api_key) переносятся в keyring ОС (сервис
'tg-harness') — страховка старых установок; затем ВСЕ секретные поля
УДАЛЯЮТ из файла конфига (не обнуление в null; п122: формат JSONC —
удаление хирургическое, комментарии сохранённых полей не трогаются).
Плейсхолдеры шаблона (<...>) не мигрируются — только удаляются.
Migration идемпотентна: повторный запуск — чистить нечего.

Запуск — один раз после pull версии ниже 1.48.216.

Использование: python migrate_secrets.py [--config PATH]
  --config PATH — файл конфига (дефолт: ~/.tg_cli/config.jsonc —
  п122; старый config.json тоже принимается явным путём).

keyring — обязательная зависимость: без пакета — понятная ошибка
(pip install keyring); если переносить нечего (поля пустые/
плейсхолдеры), очистка выполняется и без keyring.
"""
import argparse
import copy
import json
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from tg_cli import jsonc, security  # noqa: E402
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


def migrate(config_path, store=None):
    """Очистить конфиг от секретных полей: нетрывиальные значения —
    в keyring, поля — удалены из файла (п122: формат JSONC — удаление
    хирургическое, поле удаляется вместе со своими комментариями,
    комментарии сохранённых полей не трогаются; несколько полей в
    одной строке — точечная правка недоступна, fallback полная
    перезапись json.dump). Возвращает (moved, dropped): имена
    перенесённых полей и удалённых ключей (точечные пути).
    SecretError — keyring недоступен (конфиг не тронут);
    OSError/ValueError — чтение конфига."""
    with open(config_path, encoding='utf-8-sig', newline='') as f:
        raw = f.read()
    try:
        doc = jsonc.Document.parse(raw)
    except jsonc.JsoncError as e:
        raise ValueError(f'битый JSONC: {e}') from None
    data = doc.data
    if store is None:
        store = default_store()
    # план: все секретные поля (перенос + удаление)
    plan = [(name, dotted, _get(data, dotted))
            for name, dotted, _desc in SECRET_FIELDS]
    moved = []
    for name, _dotted, v in plan:
        if v is None or not str(v).strip():
            continue    # пустое — только удаление
        if is_placeholder(v):
            continue    # плейсхолдер шаблона — не мигрируем
        store.set(name, str(v).strip())
        moved.append(name)
    dropped = []
    snapshot = copy.deepcopy(data)
    surgical = True
    for _name, dotted, _v in plan:
        try:
            removed = doc.delete(dotted.split('.'))
        except jsonc.JsoncError:
            surgical = False
            break
        if removed:
            dropped.append(dotted)
    if not surgical:
        # несколько полей в одной строке: точечная правка недоступна —
        # полная перезапись (корректность важнее комментариев, п122)
        cur = snapshot
        for _name, dotted, _v in plan:
            parts = dotted.split('.')
            node = cur
            for part in parts[:-1]:
                if not isinstance(node, dict):
                    node = None
                    break
                node = node.get(part)
            if isinstance(node, dict) and parts[-1] in node:
                del node[parts[-1]]
                if dotted not in dropped:
                    dropped.append(dotted)
        _write(config_path,
               json.dumps(cur, ensure_ascii=False, indent=2))
    elif dropped:
        _write(config_path, doc.dumps())
    return moved, dropped


def _write(config_path, text):
    """Атомарная запись текста конфига (tmp → replace, права 0600)."""
    tmp = Path(config_path).with_name(Path(config_path).name + '.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='') as f:
        f.write(text)
    security.harden_file(tmp)
    tmp.replace(config_path)
    security.harden_file(config_path)


def main(argv=None):
    # Стабильный UTF-8 вывод в консолях Windows (как в installer.py)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    p = argparse.ArgumentParser(
        prog='migrate_secrets.py',
        description='Очистка конфига от секретных полей: значения '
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
        print(f'Из конфига удалены поля: {", ".join(dropped)}')
    if not moved and not dropped:
        print('Конфиг чист — секретных полей нет')
    return 0


if __name__ == '__main__':
    sys.exit(main())

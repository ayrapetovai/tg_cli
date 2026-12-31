# -*- coding: utf-8 -*-
"""Резервная копия и восстановление данных демона (п24, решение
владельца 2026-12-26: backup + restore сразу, состав согласован).

Состав архива — персистентное состояние рядом с конфигом:
config.json, runtime.db, harness.session, chat_history.db,
logs.jsonl (+ ротации logs.jsonl.N), mcp-config.jsonc,
file_snapshots/. Исключены: models/ (модели whisper — большие,
перекачиваются voice setup) и user.session (MTProto-авторизация —
чувствительный); секретов на диске нет по построению (п106: keyring)
— на новой машине вводятся заново.

Архив хранит файлы ПО РОЛЯМ (имена относительно каталога данных),
а не по абсолютным путям: harness.session/chat_history.db могут
иметь свой путь (конфиг), но в архиве носят дефолтные имена —
архив переносим между машинами/конфигами, при восстановлении
ложится в путь, который разрешает ТЕКУЩИЙ конфиг.

SQLite-файлы (runtime.db, harness.session, chat_history.db)
копируются через backup API (sqlite3): консистентный снапшот даже
при работающем демоне (останавливать демон для backup НЕ нужно).
Прочее — обычное копирование; file_snapshots — best effort (чистка
снимков может гнаться с копией: пропавший файл пропускается).

Восстановление: гейт «демон остановлен» — на стороне CLI-обработчика
(модуль про сокеты ничего не знает): перезапись живого состояния
опасна (демон позже пишет своё поверх). Существующие файлы/каталог
file_snapshots перед перезаписью ОТВОДЯТСЯ в .bak (честный путь
отката). Пути архива валидируются (zip-slip): абсолютный путь или
компонент '..' — восстановление отклоняется ЦЕЛИКОМ; незнакомые
записи игнорируются (в квитанции).
"""

import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from . import security
from .commands import CommandError

# Ротации журнала: logs.jsonl.N (N — цифры;RotatingFileHandler)
_ROT_RE = re.compile(r'^logs\.jsonl\.(\d+)$')

# SQLite-файлы: копия через backup API (консистентный снапшот)
_SQLITE_NAMES = frozenset({'runtime.db', 'harness.session',
                           'chat_history.db'})

_SNAP_DIR = 'file_snapshots'

# Имена-роли в архиве (скалярные файлы; ротации — по маске,
# file_snapshots — по префиксу); 'harness.mcp.json' — легаси-роль
# кэша отложенных тулов (до п124, 2026-12-26): восстанавливается
# в mcp-config.jsonc (прецедент роли config.json, п122)
_KNOWN_NAMES = frozenset({'config.json', 'runtime.db', 'harness.session',
                          'chat_history.db', 'logs.jsonl',
                          'mcp-config.jsonc', 'harness.mcp.json'})

_NOTE = ('секреты (keyring) в архив не входят — на новой машине '
         'вводятся заново (токен и пр.); models/ и user.session '
         'исключены; архив содержит персональные данные (история '
         'чатов, сессии, журнал) — храни соответственно')


def _data_dir(cfg):
    """Каталог данных демона: рядом с файлом конфига."""
    return Path(cfg.path).parent


def _scalar_files(cfg):
    """(имя-роль в архиве, путь на диске) для скалярных файлов.

    harness.session/chat_history.db — из конфига (свой путь возможен,
    относительный разрешается от каталога конфига), остальное —
    рядом с конфигом."""
    d = _data_dir(cfg)
    try:
        hs = cfg.harness_session_path
    except Exception:
        hs = None
    try:
        ch = cfg.harness_chat_history_path
    except Exception:
        ch = None
    return [
        ('config.json', Path(cfg.path)),
        ('runtime.db', d / 'runtime.db'),
        ('harness.session', Path(hs) if hs else d / 'harness.session'),
        ('chat_history.db', Path(ch) if ch else d / 'chat_history.db'),
        ('logs.jsonl', d / 'logs.jsonl'),
        ('mcp-config.jsonc', d / 'mcp-config.jsonc'),
    ]


def _log_rotations(d):
    """Ротации logs.jsonl.N, присутствующие на диске (N — цифры)."""
    out = []
    try:
        for path in sorted(d.iterdir()):
            if path.is_file() and _ROT_RE.match(path.name):
                out.append((path.name, path))
    except OSError:
        pass
    return out


def _sqlite_copy(src, tmp_dir):
    """Консистентная копия SQLite через backup API: источник может
    быть открыт демоном — read-only подключение + backup безопасен
    (блокировки ждут до 5 с; битый файл/долгая блокировка —
    sqlite3.Error на вызывающем)."""
    dst = Path(tmp_dir) / (src.name + '.copy')
    src_conn = sqlite3.connect(src.resolve().as_uri() + '?mode=ro',
                               uri=True, timeout=5.0)
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    return dst


def _scalar_backup_files(cfg, td):
    """Скалярные файлы демона в архив (перенос из backup_data):
    SQLite-роли — побайтовая копия в td (битый файл — в skipped),
    прочие — как есть. Возврат (files, skipped)."""
    files = []
    skipped = []
    for arc, path in _scalar_files(cfg):
        if not path.is_file():
            continue
        # Роль в архиве решает, а не basename: кастомный путь
        # harness.session — всё равно SQLite-роль
        if arc in _SQLITE_NAMES:
            try:
                files.append((arc, _sqlite_copy(path, Path(td))))
            except (sqlite3.Error, OSError) as e:
                skipped.append({'file': arc, 'reason': str(e)})
        else:
            files.append((arc, path))
    return files, skipped


def _snapshot_backup_files(d):
    """Файлы каталога снимков в архив (перенос из backup_data): путь
    в архиве — относительный; вне снимков (ValueError) — пропуск."""
    files = []
    snap = d / _SNAP_DIR
    if not snap.is_dir():
        return files
    for path in sorted(snap.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(snap).as_posix()
        try:
            files.append((f'{_SNAP_DIR}/{rel}', path))
        except ValueError:      # теоретически: вне snap
            continue
    return files


def backup_data(cfg, dest):
    """Собрать архив данных демона: dest — путь к ФАЙЛУ (.zip).

    Отсутствующие файлы — не ошибка (демон мог ещё не работать):
    в архив просто не попадают; skipped — только про ошибки
    копирования (битый SQLite и т.п.). Запись атомарная: временный
    файл в том же каталоге → replace (существующий архив заменяется).
    Квитанция: {ok, path, bytes, files, [skipped], note}."""
    dest = Path(dest)
    if dest.is_dir():
        raise CommandError(f'путь резервной копии должен быть файлом, '
                           f'не каталогом: {dest}')
    d = _data_dir(cfg)
    if not d.is_dir():
        raise CommandError(f'каталог данных не найден: {d}')
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise CommandError(f'не удалось создать каталог {dest.parent}: {e}') \
            from None
    tmp = dest.parent / f'{dest.name}.tmp{os.getpid()}'
    files = []       # (имя-роль в архиве, путь-источник)
    skipped = []     # {file, reason} — ошибки копирования
    with tempfile.TemporaryDirectory() as td:
        try:
            s_files, s_skipped = _scalar_backup_files(cfg, td)
            files.extend(s_files)
            skipped.extend(s_skipped)
            files.extend(_log_rotations(d))
            files.extend(_snapshot_backup_files(d))
            with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as zf:
                for arc, path in files:
                    try:
                        zf.write(path, arc)
                    except OSError as e:
                        # best effort: файл пропал между обходом и
                        # записью (чистка снимков) — пропускаем
                        skipped.append({'file': arc, 'reason': str(e)})
        except OSError as e:
            tmp.unlink(missing_ok=True)
            raise CommandError(f'не удалось записать архив {dest}: {e}') \
                from None
    try:
        os.replace(tmp, dest)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise CommandError(f'не удалось заменить архив {dest}: {e}') from None
    receipt = {'ok': True, 'path': str(dest),
               'bytes': dest.stat().st_size,
               'files': sorted(arc for arc, _ in files),
               'note': _NOTE}
    if skipped:
        receipt['skipped'] = skipped
    return receipt


def _bad_entry(name):
    """Недопустимый путь записи архива (zip-slip): абсолютный
    (unix '/', windows диск) или компонент '..'."""
    if name.startswith('/') or name.startswith('\\'):
        return True
    if re.match(r'^[A-Za-z]:', name):
        return True
    return any(part == '..' for part in name.replace('\\', '/').split('/'))


def _is_known(name):
    """Имя-роль архива известно (иначе — игнор при восстановлении)."""
    return (name in _KNOWN_NAMES or bool(_ROT_RE.match(name))
            or name.startswith(_SNAP_DIR + '/'))


def _target_path(cfg, d, name):
    """Путь на диске для имени-роли архива (file_snapshots/ —
    отдельно, каталогом)."""
    if name == 'config.json':
        return Path(cfg.path)
    if name == 'runtime.db':
        return d / 'runtime.db'
    if name in ('harness.session', 'chat_history.db'):
        # Путь из конфига владельца (если задан) или каталог демона;
        # битый ключ конфига — фолбэк в каталог (роль восстанавливается
        # в любом случае)
        attr = ('harness_session_path' if name == 'harness.session'
                else 'harness_chat_history_path')
        try:
            path = getattr(cfg, attr)
        except Exception:
            path = None
        return Path(path) if path else d / name
    if name == 'logs.jsonl' or _ROT_RE.match(name):
        return d / name
    if name in ('mcp-config.jsonc', 'harness.mcp.json'):
        # п124 (2026-12-26): переименование — и новая, и легаси-роль
        # архива восстанавливаются в mcp-config.jsonc
        return d / 'mcp-config.jsonc'
    return None


def _aside_file(target, replaced):
    """Существующий файл — в отвод (.bak; прежний .bak удаляется)."""
    if not target.exists():
        return
    bak = target.with_name(target.name + '.bak')
    if bak.exists() or bak.is_symlink():
        bak.unlink()
    target.rename(bak)
    replaced.append(str(target))


def _aside_dir(target, replaced):
    """Существующий каталог — в отвод (.bak; прежний .bak удаляется)."""
    if not target.is_dir():
        return
    bak = target.with_name(target.name + '.bak')
    if bak.is_dir():
        shutil.rmtree(bak, ignore_errors=True)
    elif bak.exists():
        bak.unlink()
    target.rename(bak)
    replaced.append(str(target))


def _restore_split(infos):
    """Классификация записей архива: ignored + файлы/снимки
    (known → file_entries/snap_entries). Перенос дословный из
    restore_data (п156 R0914)."""
    known = [(i, i.filename.replace('\\', '/'))
             for i in infos if _is_known(i.filename.replace('\\', '/'))]
    return {
        'ignored': [i.filename for i in infos
                    if not _is_known(i.filename.replace('\\', '/'))],
        'file_entries': [(i, name) for i, name in known
                         if not name.startswith(_SNAP_DIR + '/')],
        'snap_entries': [(i, name) for i, name in known
                         if name.startswith(_SNAP_DIR + '/')],
    }


def _restore_snaps(zf, snap_entries, d, replaced, restored):
    """Запись снимков file_snapshots: каталог в отвод (.bak), затем
    записи (rel проверен валидацией zip-slip). Перенос дословный из
    restore_data (п156 R0914)."""
    if not snap_entries:
        return
    snap_dir = d / _SNAP_DIR
    _aside_dir(snap_dir, replaced)
    for info, name in snap_entries:
        rel = name[len(_SNAP_DIR) + 1:]
        target = snap_dir / rel    # rel проверен: без '..'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(zf.read(info))
        security.harden_file(target)
        restored.append(name)


def _restore_receipt(src, restored, ignored, replaced):
    """Квитанция восстановления: пометка о секретах/конфиге +
    optional replaced/ignored. Перенос дословный из restore_data
    (п156 R0914)."""
    note = ('секреты в архив не входят (keyring) — введи заново; '
            'перезапусти демон (agent serve --detach), чтобы состояние '
            'подхватилось')
    if 'config.json' not in restored:
        note += '; config.json в архиве не было — текущий конфиг не тронут'
    receipt = {'ok': True, 'path': str(src), 'restored': restored,
               'note': note}
    if replaced:
        receipt['replaced'] = replaced
    if ignored:
        receipt['ignored'] = ignored
    return receipt


def restore_data(cfg, src):
    """Восстановить данные демона из архива: src — путь к zip.

    Гейт «демон остановлен» — на стороне CLI (модуль про сокеты не
    знает). Существующие файлы/каталог file_snapshots отводятся в
    .bak перед перезаписью (replaced в квитанции). Пути архива
    валидируются (zip-slip) ЦЕЛИКОМ до записи; незнакомые записи
    игнорируются (ignored). Квитанция: {ok, path, restored,
    [replaced], [ignored], note}."""
    src = Path(src)
    if not src.is_file():
        raise CommandError(f'архив не найден: {src}')
    if not zipfile.is_zipfile(src):
        raise CommandError(f'архив не распознан (не zip): {src}')
    with zipfile.ZipFile(src) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        # Валидация — до любой записи: всё или ничего
        for i in infos:
            if _bad_entry(i.filename):
                raise CommandError(
                    f'архив содержит недопустимый путь: {i.filename} — '
                    'восстановление отклонено')
        # классификация записей — _restore_split (перенос дословный)
        entries = _restore_split(infos)
        d = _data_dir(cfg)
        security.create_private_dir(d)
        restored = []
        replaced = []
        try:
            for info, name in entries['file_entries']:
                target = _target_path(cfg, d, name)
                if target is None:      # теоретически: роль не разобрана
                    entries['ignored'].append(name)
                    continue
                _aside_file(target, replaced)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
                security.harden_file(target)   # best effort
                restored.append(name)
            _restore_snaps(zf, entries['snap_entries'], d, replaced,
                           restored)
        except OSError as e:
            raise CommandError(
                f'восстановление прервано: {e} — проверь состояние '
                'каталога данных (прежние версии отведены в .bak)') \
                from None
    return _restore_receipt(src, restored, entries['ignored'], replaced)

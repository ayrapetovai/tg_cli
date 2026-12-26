# -*- coding: utf-8 -*-
"""Снимки файловых изменений (PROPOSALS.md п35): страховка отката
write/edit для файлов ВНЕ git-репозитория (confinement снят — пути по
всей системе; git-откат в репозитории груб: съедает чужие
незакоммиченные правки).

Модель (как у opencode snapshots): перед каждой записью write/edit
прежняя версия файла копируется в хранилище рядом с файлом сессий
(<каталог конфига>/file_snapshots/):

  file_snapshots/
    <key>.json          — индекс: путь → список снимков
                          (id, имя-исходника, время, размер);
    <snapshot_id>.bin   — байты прежней версии (создание нового
                          файла — маркер: ключа в индексе нет).

Хранение и лимиты (конфиг harness.*, дефолты):
  * snapshot_max_mb    — потолок одного снимка (0 — не снимать);
                         больший файл не снимается (честно:
                         «не зафиксировано» в строке результата);
  * snapshot_keep      — сколько снимков на файл держать (старые
                         вытесняются);
  * snapshot_total_mb  — потолок общего объёма хранилища (вытеснение
                         старых по времени);
  * snapshot_retention_days — TTL: чистка просроченных при загрузке.

Снимки на диске переживают рестарт демона (в отличие от истории
сессий в ОЗУ); индексы чистятся при загрузке (демон вызывает
cleanup на старте).

Гонки: ключ — абсолютный realpath; две сессии, правящие один файл,
шлют в один ключ (последний снимок — последний writer); для v1
достаточно, задокументировано.
"""
import hashlib
import json
import os
import time
import uuid
from pathlib import Path

# Потолки по умолчанию (конфиг harness.snapshot_* перекрывает)
DEFAULT_MAX_MB = 1.0        # один снимок
DEFAULT_KEEP = 20           # снимков на файл
DEFAULT_TOTAL_MB = 100.0    # всё хранилище
DEFAULT_RETENTION_DAYS = 30  # TTL (0 — не чистить по возрасту)

# Суффикс бинарника снимка
_BIN_SUFFIX = '.bin'


class SnapshotStore:
    """Хранилище снимков: индекс + бинарные копии рядом с конфигом.

    root — каталог хранилища (создаётся при первой записи). Все
    операцииbest-effort: сбой диска не должен ронять запись файла —
    ошибки глотаются с возвратом None/False (снимок — страховка,
    а не часть записи)."""

    def __init__(self, root, max_mb=DEFAULT_MAX_MB,
                 keep=DEFAULT_KEEP, total_mb=DEFAULT_TOTAL_MB,
                 retention_days=DEFAULT_RETENTION_DAYS):
        self.root = Path(root)
        # max_mb=0 — снимки выключены (self.max_bytes = None — явный
        # признак «не снимать»: snapshot() при None всегда отказывает)
        self.max_bytes = None if not max_mb else int(max_mb * 1024 * 1024)
        self.keep = max(1, int(keep))
        self.total_bytes = int(total_mb * 1024 * 1024) if total_mb else 0
        self.retention_days = retention_days
        self._index = {}        # key(path) → [{'id','name','time','size'}]
        self._loaded = False

    # ---- загрузка/сохранение индекса --------------------------------

    @property
    def _index_path(self):
        return self.root / 'index.json'

    def _load(self):
        """Индекс из файла (битый/отсутствующий — пустой: страховка
        не важнее записи; чужие сессии не трогаем)."""
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = json.loads(self._index_path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                self._index = raw
        except (OSError, ValueError):
            self._index = {}

    def _save(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self._index_path.with_suffix('.tmp')
            tmp.write_text(json.dumps(self._index, ensure_ascii=False),
                           encoding='utf-8')
            os.replace(tmp, self._index_path)
        except OSError:
            pass    # индекс — производная; потеря перенесима

    # ---- ключи и пути -------------------------------------------------

    @staticmethod
    def key(abs_path):
        """Ключ файла — абсолютный realpath (lowercase для Windows)."""
        return os.path.normcase(os.path.realpath(str(abs_path)))

    def _snap_path(self, snap_id):
        return self.root / (snap_id + _BIN_SUFFIX)

    # ---- съём и откат ---------------------------------------------------

    def snapshot(self, abs_path):
        """Зафиксировать прежнюю версию файла перед записью.

        Возвращает id снимка (строка) или None: файл не существует
        (создание — маркер в индексе не нужен), файл больше
        snapshot_max_mb (не снимаем), сбой диска. При создании
        нового файла (его ещё нет) — тоже None: откат = удаление,
        отдельного артефакта не нужно."""
        self._load()
        p = Path(abs_path)
        if not p.is_file():
            return None
        try:
            size = p.stat().st_size
        except OSError:
            return None
        if self.max_bytes is None or size > self.max_bytes:
            return None    # выключено (0) либо файл больше потолка
        snap_id = uuid.uuid4().hex
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(p, 'rb') as src, open(self._snap_path(snap_id),
                                            'wb') as dst:
                dst.write(src.read())
        except OSError:
            return None
        key = self.key(abs_path)
        entry = {'id': snap_id, 'name': os.path.basename(str(p)),
                 'time': time.time(), 'size': size}
        entries = self._index.setdefault(key, [])
        entries.append(entry)
        # Вытеснение по keep на файл
        if len(entries) > self.keep:
            for old in entries[:-self.keep]:
                self._remove_bin(old['id'])
            entries[:] = entries[-self.keep:]
        self._enforce_total()
        self._save()
        return snap_id

    def _remove_bin(self, snap_id):
        try:
            self._snap_path(snap_id).unlink(missing_ok=True)
        except OSError:
            pass

    def _enforce_total(self):
        """Потолок общего объёма: старые снимки (по времени) под
        вытеснение, пока сумма не влезет."""
        if not self.total_bytes:
            return
        all_snaps = []
        for entries in self._index.values():
            for e in entries:
                all_snaps.append((e.get('time', 0), e.get('size', 0),
                                  e['id']))
        total = sum(s for _, s, _ in all_snaps)
        if total <= self.total_bytes:
            return
        all_snaps.sort()          # старые первыми
        for _, size, snap_id in all_snaps:
            if total <= self.total_bytes:
                break
            self._remove_bin(snap_id)
            total -= size

    def list_snapshots(self, abs_path):
        """Снимки файла (новые в конце): [{'id','name','time','size'}]
        — копия списка."""
        self._load()
        return list(self._index.get(self.key(abs_path), []))

    def revert(self, abs_path, snap_id=None):
        """Откатить файл к снимку (по умолчанию — последний).

        Возвращает (ok, сообщение). ok=False — снимков нет /
        бинарник потерялся / сбой диска. Файл пишется байт-в-байт:
        переводы строк и кодировка исходника сохраняются дословно
        (write/edit пишут текст, но откат — это восстановление
        прежнего состояния)."""
        self._load()
        key = self.key(abs_path)
        entries = self._index.get(key, [])
        if not entries:
            return False, 'снимков нет: файл не менялся через write/edit'
        if snap_id:
            picked = [e for e in entries if e['id'] == str(snap_id)]
            if not picked:
                return False, f'снимок {snap_id} не найден'
            entry = picked[0]
        else:
            entry = entries[-1]
        src = self._snap_path(entry['id'])
        try:
            data = src.read_bytes()
            with open(abs_path, 'wb') as dst:
                dst.write(data)
        except OSError as e:
            return False, f'не удалось восстановить файл: {e}'
        # Снимок отыгран — убираем из индекса (файл вернулся к
        # прежнему состоянию; повторный откат к тому же не нужен)
        entries.remove(entry)
        if not entries:
            self._index.pop(key, None)
        self._remove_bin(entry['id'])
        self._save()
        return True, (f'откат к снимку {entry["id"]} '
                      f'({entry["name"]}, {entry["size"]} байт)')

    # ---- чистка ---------------------------------------------------------

    def cleanup(self):
        """Удалить снимки старше retention_days и записи файлов, у
        которых не осталось бинарников. Вызывается демоном на старте
        (снимки переживают рестарт — чистка по TTL)."""
        self._load()
        if self.retention_days and self.retention_days > 0:
            cutoff = time.time() - self.retention_days * 86400
            for key in list(self._index.keys()):
                entries = self._index[key]
                fresh = [e for e in entries if e.get('time', 0) >= cutoff]
                for old in entries:
                    if old not in fresh:
                        self._remove_bin(old['id'])
                if fresh:
                    self._index[key] = fresh
                else:
                    self._index.pop(key, None)
        # Сироты: запись без бинарника (потеряны при сбое)
        for key in list(self._index.keys()):
            alive = [e for e in self._index[key]
                     if self._snap_path(e['id']).exists()]
            if alive:
                self._index[key] = alive
            else:
                self._index.pop(key, None)
        self._save()

    def total_size(self):
        """Суммарный размер бинарников (для status/диагностики)."""
        self._load()
        total = 0
        for entries in self._index.values():
            for e in entries:
                total += e.get('size', 0)
        return total

    def stats(self):
        """Публичная сводка хранилища (хвост п55.6, решение владельца
        2026-12-26 — тулзы не трогают приватный _index): число файлов,
        снимков, байт."""
        self._load()
        return {'files': len(self._index),
                'snapshots': sum(len(v) for v in self._index.values()),
                'bytes': self.total_size()}


def make_store(cfg):
    """SnapshotStore из конфига (harness.snapshot_*; отсутствие
    секции/мусор — дефолты модуля)."""
    h = cfg.harness if hasattr(cfg, 'harness') else {}

    def _f(key, default):
        v = h.get(key, default) if isinstance(h, dict) else default
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    def _i(key, default):
        v = h.get(key, default) if isinstance(h, dict) else default
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    return SnapshotStore(
        Path(str(cfg.path)).parent / 'file_snapshots',
        max_mb=_f('snapshot_max_mb', DEFAULT_MAX_MB),
        keep=_i('snapshot_keep', DEFAULT_KEEP),
        total_mb=_f('snapshot_total_mb', DEFAULT_TOTAL_MB),
        retention_days=_i('snapshot_retention_days',
                          DEFAULT_RETENTION_DAYS))

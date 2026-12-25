# -*- coding: utf-8 -*-
"""Сессии харнеса: Session + SessionStore (SQLite-персистентность).

Дословный перенос из harness.py (п82.2, 2026-12-25). Реэкспорт из
harness.py сохранён: имена работают как прежде (harness.SessionStore
и остальные).

История хранится в SQLite (~/.tg_cli/harness.session) и переживает
рестарт демона (дополнение 4 HARNESS.md); TTL по давности и потолок
размера файла с чисткой старых сессий + VACUUM; ошибки
персистентности — warning в журнал, сессия живёт в ОЗУ.
"""

import json
import os
import sqlite3
import time

from . import security
from .logging_setup import get_logger

_log = get_logger()

# Белый список ролей при загрузке персистентной истории: битая запись
# (не dict, чужая роль) — сессия пропускается, демон не падает
_HISTORY_ROLES = frozenset({'admin', 'user', 'assistant', 'tool', 'system'})

# Частота чистки в процессе работы: не чаще раза в 24 часа; на старте
# и при превышении потолка файла — немедленно
_CLEANUP_INTERVAL = 24 * 3600

# Запас на накладные расходы файла (схема SQLite, заголовки строк,
# ключи чатов): после VACUUM размер ~ суммарный payload истории +
# ~200 байт на строку + схема
_CLEANUP_OVERHEAD = 32 * 1024
_CLEANUP_ROW_OVERHEAD = 200


class Session:
    """Диалог одного чата: история сообщений. У хранилища с путём —
    персистентна (переживает рестарт демона); без пути — только ОЗУ.
    Системный промпт в истории не хранится — собирается на каждый
    вызов (роль может измениться)."""

    def __init__(self):
        self.history = []   # [{'role', 'content'}, ...]
        # Роль последнего хода ('admin'/'user'): context_usage для agent
        # status собирает промпт/тулзы как ход этой роли. Персистится
        # (SQLite, колонка role, фикс 2026-12-25): переживает рестарт
        # демона; записи до миграции — 'user' до первого хода.
        self.role = 'user'
        # Рабочая директория (п56.2): меняется инструментом cd в
        # пределах сессии (сессии изолированы); None — дефолт из
        # конфига (harness.workdir). Не персистится: при рестарте
        # демона возвращается к конфигу.
        self.workdir = None


class SessionStore:
    """chat_id → сессия. С путём — персистентность в SQLite
    (~/.tg_cli/harness.session): история переживает рестарт демона
    (дополнение 4 HARNESS.md); ops админа (sessions, session_history)
    читают отсюда — восстановленные сессии видны сразу.

    max_bytes — потолок размера файла в БАЙТАХ (0 — не ограничен):
    при превышении удаляются самые старые сессии по updated_at.
    retention_days — TTL в днях (0 — по возрасту не удалять).
    Чистка: при загрузке (стартап) и в процессе не чаще раза в
    24 часа; при превышении потолка — немедленно; после удалений —
    VACUUM (SQLite не сжимает файл после DELETE). Ошибки
    персистентности/чистки — warning в journal.log: сессия продолжает
    жить в ОЗУ (демон не умирает ради сохранения)."""

    def __init__(self, path=None, max_bytes=0, retention_days=0):
        self._sessions = {}
        self._path = str(path) if path else None
        self._max_bytes = float(max_bytes or 0)
        self._retention_days = float(retention_days or 0)
        self._last_cleanup = 0.0
        if self._path:
            self._load()
            self._maybe_cleanup(force=True)   # стартап: чистим сразу

    def get(self, chat_id):
        s = self._sessions.get(chat_id)
        if s is None:
            s = Session()
            self._sessions[chat_id] = s
        return s

    def chats(self):
        """{chat_id: сессия} — копия для обзоров админа."""
        return dict(self._sessions)

    # ---- персистентность (SQLite) -------------------------------------------

    def _connect(self):
        """Соединение + схема; свежий файл — сразу с приватными
        правами (как конфиг: best effort)."""
        fresh = not os.path.exists(self._path)
        conn = sqlite3.connect(self._path)
        conn.execute(
            'CREATE TABLE IF NOT EXISTS sessions ('
            'chat_id TEXT PRIMARY KEY, '
            'history TEXT NOT NULL, '
            'updated_at REAL NOT NULL, '
            "role TEXT NOT NULL DEFAULT 'user')")
        # Миграция роли (фикс 2026-12-25): в старых файлах колонки
        # нет — ALTER TABLE ADD COLUMN (SQLite: мгновенно, без
        # перестроения таблицы); строки до миграции получают DEFAULT
        # 'user' (как и раньше — роль не персистилась), с первого
        # хода роль сохраняется
        cols = {r[1] for r in conn.execute('PRAGMA table_info(sessions)')}
        if 'role' not in cols:
            conn.execute(
                "ALTER TABLE sessions ADD COLUMN role TEXT NOT NULL "
                "DEFAULT 'user'")
        if fresh:
            try:
                security.create_private_dir(os.path.dirname(self._path))
                security.harden_file(self._path)
            except OSError:
                pass        # защита best effort: сохранение не роняем
        return conn

    def _load(self):
        """Загрузка сессий при инициализации: битая строка — пропуск +
        warning, остальные загружаются."""
        if not os.path.exists(self._path):
            return
        try:
            conn = self._connect()
            try:
                rows = conn.execute(
                    'SELECT chat_id, history, role FROM sessions'
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('harness: сессии не загружены (%s): %s',
                         self._path, e)
            return
        loaded = 0
        for chat_id, raw, role in rows:
            try:
                data = json.loads(raw)
                if not isinstance(data, list):
                    raise ValueError('история не список')
                for m in data:
                    if (not isinstance(m, dict)
                            or str(m.get('role')) not in _HISTORY_ROLES):
                        raise ValueError('битое сообщение в истории')
            except (ValueError, TypeError) as e:
                _log.warning('harness: сессия %s повреждена — пропуск: %s',
                             chat_id, e)
                continue
            s = Session()
            s.history = data
            # Роль последнего хода (фикс 2026-12-25): переживает
            # рестарт; битое/прежнее значение — дефолт 'user'
            if role in ('admin', 'user'):
                s.role = role
            self._sessions[chat_id] = s
            loaded += 1
        if loaded:
            _log.info('harness: загружено сессий: %d (%s)', loaded,
                      self._path)

    def persist(self, chat_id, session):
        """Сохранение истории одного чата (upsert). Без пути — ничего
        (режим ОЗУ). Любая ошибка — warning: цикл живёт."""
        if not self._path:
            return
        raw = json.dumps(session.history, ensure_ascii=False)
        try:
            conn = self._connect()
            try:
                conn.execute(
                    'INSERT INTO sessions '
                    '(chat_id, history, updated_at, role) '
                    'VALUES (?, ?, ?, ?) '
                    'ON CONFLICT(chat_id) DO UPDATE SET '
                    'history = excluded.history, '
                    'updated_at = excluded.updated_at, '
                    'role = excluded.role',
                    (str(chat_id), raw, time.time(),
                     session.role if session.role in ('admin', 'user')
                     else 'user'))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('harness: сессия %s не сохранена: %s', chat_id, e)
            return
        self._maybe_cleanup()

    def delete(self, chat_id):
        """Удалить сессию чата: из ОЗУ и строку из файла (команда /wipe,
        решение владельца 2026-12-18). Возврат: число удалённых
        сообщений истории (0 — сессии не было или она пуста). Ошибка
        персистентности — warning: сессия уже стёрта из ОЗУ (цикл
        живёт); файл почистит ближайшая чистка."""
        s = self._sessions.pop(chat_id, None)
        n = len(s.history) if s is not None else 0
        if not self._path or not os.path.exists(self._path):
            return n
        try:
            conn = self._connect()
            try:
                conn.execute('DELETE FROM sessions WHERE chat_id = ?',
                             (str(chat_id),))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('harness: сессия %s не удалена из файла: %s',
                         chat_id, e)
        return n

    def delete_chat(self, chat_id):
        """Удалить ВСЕ сессии чата (/wipe): точный ключ (личный
        чат; групповая сессия до изоляции п101) + все ключи
        авторов «chat_id:...» (п101: в группе сессия на автора —
        /wipe админа стирает их все). Возврат: суммарное число
        удалённых сообщений истории. Ошибка персистентности —
        warning: сессии уже стёрты из ОЗУ (цикл жив); файл
        почистит ближайшая чистка."""
        prefix = f'{chat_id}:'
        keys = [k for k in self._sessions
                if k == chat_id or str(k).startswith(prefix)]
        n = 0
        for k in keys:
            s = self._sessions.pop(k, None)
            if s is not None:
                n += len(s.history)
        if not self._path or not os.path.exists(self._path):
            return n
        try:
            conn = self._connect()
            try:
                conn.execute('DELETE FROM sessions WHERE chat_id = ? '
                             'OR chat_id LIKE ?',
                             (str(chat_id), prefix + '%'))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('harness: сессии чата %s не удалены из файла: %s',
                         chat_id, e)
        return n

    # ---- чистка старых записей и потолок файла ------------------------------

    def _maybe_cleanup(self, force=False):
        """Триггер чистки: стартап (force) либо не чаще раза в
        _CLEANUP_INTERVAL; при превышении потолка файла — немедленно."""
        if not self._path or not os.path.exists(self._path):
            self._last_cleanup = time.time()
            return
        now = time.time()
        over = False
        if self._max_bytes > 0:
            try:
                over = os.path.getsize(self._path) > self._max_bytes
            except OSError:
                over = False
        if (not force and not over
                and now - self._last_cleanup < _CLEANUP_INTERVAL):
            return
        self._cleanup()
        self._last_cleanup = time.time()

    def _cleanup(self):
        """TTL + срезка под потолок (самые старые первыми) + VACUUM;
        удалённые сессии убираются и из ОЗУ."""
        deleted = []
        try:
            conn = self._connect()
            try:
                if self._retention_days > 0:
                    cutoff = time.time() - self._retention_days * 86400
                    rows = conn.execute(
                        'SELECT chat_id FROM sessions '
                        'WHERE updated_at < ?', (cutoff,)).fetchall()
                    deleted.extend(r[0] for r in rows)
                    if rows:
                        conn.executemany(
                            'DELETE FROM sessions WHERE chat_id = ?',
                            [(r[0],) for r in rows])
                if self._max_bytes > 0:
                    deleted.extend(self._trim_to_limit(conn))
                if deleted:
                    conn.commit()       # VACUUM вне транзакции
                    conn.execute('VACUUM')
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('harness: чистка сессий не удалась: %s', e)
            return
        for cid in deleted:
            self._sessions.pop(cid, None)
        if deleted:
            _log.info('harness: удалено старых сессий: %d (%s)',
                      len(deleted), self._path)

    def _trim_to_limit(self, conn):
        """Срезка под потолок файла: пока суммарный payload истории не
        укладывается в лимит минус накладные расходы — удаляются
        самые старые сессии по updated_at. Возврат: удалённые chat_id.
        Файл сжимается VACUUM'ом в _cleanup (DELETE размер не уменьшает)."""
        try:
            if os.path.getsize(self._path) <= self._max_bytes:
                return []
        except OSError:
            return []
        rows = conn.execute(
            'SELECT chat_id, length(CAST(history AS BLOB)) '
            'FROM sessions ORDER BY updated_at ASC').fetchall()
        if not rows:
            return []
        budget = (self._max_bytes - _CLEANUP_OVERHEAD
                  - _CLEANUP_ROW_OVERHEAD * len(rows))
        total = sum(r[1] for r in rows)
        deleted = []
        for cid, row_size in rows:      # от самой старой
            if total <= budget:
                break
            total -= row_size
            deleted.append(cid)
            conn.execute('DELETE FROM sessions WHERE chat_id = ?', (cid,))
        return deleted

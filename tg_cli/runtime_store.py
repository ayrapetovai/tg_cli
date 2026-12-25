# -*- coding: utf-8 -*-
"""Реестр рантайм-данных клиента (п108, решение владельца
2026-12-24/25): SQLite runtime.db рядом с конфигом (прецедент:
chat_history.db).

Принцип владельца (2026-12-24): конфиг — только статические настройки;
рантайм-данные живут здесь:
  * files — знакомые файлы ({file_id: подсказка}, Tab-дополнение
    команды file); file_unique_id — перманентный идентификатор файла:
    если Telegram перевыпустит file_id того же файла, запись
    реестра получает новый file_id (совпадение по file_unique_id);
    TTL — files_retention_days (дефолт 30; владелец 2026-12-25:
    «по времени, как у Telegram»; ≤0 — без чистки);
  * chats — знакомые чаты ({chat_id: название}, updates/watch/
    chatting); без TTL (реестр ограничен числом чатов);
  * meta — last_offset (offset поллинга getUpdates в watch).

Реестр пишет только клиент (REPL/CLI-команды) — демон его не трогает,
гонок между процессами нет. Чистка: при создании (force) и в процессе
не чаще раза в 24 часа (прецедент: chat_history); после удалений —
VACUUM (SQLite не сжимает файл после DELETE). Ошибки — warning:
клиент не умирает ради реестра.
"""
import logging
import os
import sqlite3
import time

from . import security

_log = logging.getLogger('tg_cli.runtime')

# Чистка в процессе не чаще этого интервала (прецедент: chat_history)
_CLEANUP_INTERVAL = 86400.0
# Дефолтный TTL реестра файлов, ДНИ (п108, владелец 2026-12-25:
# «по времени, как у Telegram»; потолок ключом files_retention_days)
DEFAULT_RETENTION_DAYS = 30


class RuntimeErrorStore:
    """files/chats/last_offset: SQLite рядом с конфигом.

    path=None — no-op (страховка: реестр не обязателен для жизни
    клиента). Ошибки БД — warning в лог, операции не падают наружу.
    """

    def __init__(self, path=None, retention_days=None):
        self._path = str(path) if path else None
        if retention_days is None:
            retention_days = DEFAULT_RETENTION_DAYS
        try:
            self._retention = float(retention_days)
        except (TypeError, ValueError):
            self._retention = float(DEFAULT_RETENTION_DAYS)
        self._last_cleanup = 0.0
        if self._path:
            self._maybe_cleanup(force=True)   # стартап: чистим сразу

    # ---- файлы ----------------------------------------------------------------

    def remember_file(self, file_id, file_unique_id=None, hint=''):
        """Запомнить файл (file_id + подсказка).

        file_unique_id — перманентный идентификатор (п108): записи
        того же uid с другим file_id — устаревшие (Telegram
        перевыпускал), заменяются новой; повторное запоминание того же
        file_id обновляет подсказку и ts (TTL). Ошибка — warning.
        """
        if not self._path or not file_id:
            return
        file_id = str(file_id)
        uid = str(file_unique_id).strip() if file_unique_id else None
        try:
            conn = self._connect()
            try:
                if uid:
                    conn.execute(
                        'DELETE FROM files WHERE file_unique_id = ? '
                        'AND file_id != ?', (uid, file_id))
                conn.execute(
                    'INSERT OR REPLACE INTO files '
                    '(file_id, file_unique_id, hint, ts) '
                    'VALUES (?, ?, ?, ?)',
                    (file_id, uid, str(hint or ''), time.time()))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: файл не сохранён (%s): %s', file_id, e)
            return
        self._maybe_cleanup()

    def get_files(self):
        """{file_id: подсказка} в порядке реестра (старые первыми —
        rowid; next(reversed(...)) — последний знакомый файл).
        Ошибка — {}."""
        out = {}
        if not self._path:
            return out
        try:
            conn = self._connect()
            try:
                for fid, hint in conn.execute(
                        'SELECT file_id, hint FROM files ORDER BY rowid'):
                    out[fid] = hint
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: файлы не прочитаны: %s', e)
        return out

    # ---- чаты -----------------------------------------------------------------

    def remember_chat(self, chat_id, title):
        """Запомнить чат ({chat_id: название}). Возвращает True, если
        были изменения."""
        if not self._path or chat_id is None:
            return False
        key = str(chat_id)
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    'SELECT title FROM chats WHERE chat_id = ?',
                    (key,)).fetchone()
                if row is not None and row[0] == title:
                    return False
                conn.execute(
                    'INSERT OR REPLACE INTO chats (chat_id, title) '
                    'VALUES (?, ?)', (key, str(title or '')))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: чат не сохранён (%s): %s', key, e)
            return False
        return True

    def get_chats(self):
        """{chat_id: название} в порядке реестра. Ошибка — {}."""
        out = {}
        if not self._path:
            return out
        try:
            conn = self._connect()
            try:
                for cid, title in conn.execute(
                        'SELECT chat_id, title FROM chats ORDER BY rowid'):
                    out[cid] = title
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: чаты не прочитаны: %s', e)
        return out

    # ---- last_offset -----------------------------------------------------------

    def get_last_offset(self):
        """Offset поллинга getUpdates (watch). 0 — не задан/мусор."""
        if not self._path or not os.path.exists(self._path):
            return 0
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'last_offset'"
                ).fetchone()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return 0
        if not row:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return 0

    def set_last_offset(self, value):
        """Сохранить offset поллинга (реестр — п108). Мусор — warning."""
        if not self._path:
            return
        try:
            value = int(value)
        except (TypeError, ValueError):
            _log.warning('runtime: last_offset не сохранён — мусор: %r',
                         value)
            return
        try:
            conn = self._connect()
            try:
                conn.execute(
                    'INSERT OR REPLACE INTO meta (key, value) '
                    "VALUES ('last_offset', ?)", (str(value),))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: last_offset не сохранён: %s', e)

    # ---- миграция легаси-ключей конфига ----------------------------------------

    def migrate(self, legacy):
        """Ленивая одноразовая миграция легаси-ключей конфига (п108,
        прецедент п106): files/chats/last_offset из старого config.json
        в реестр. Мусор — пропускается (клиент не умирает)."""
        if not self._path or not isinstance(legacy, dict):
            return
        files = legacy.get('files')
        if isinstance(files, dict):
            for fid, hint in files.items():
                self.remember_file(fid, None, str(hint or ''))
        chats = legacy.get('chats')
        if isinstance(chats, dict):
            for cid, title in chats.items():
                self.remember_chat(cid, title)
        if legacy.get('last_offset') is not None:
            try:
                self.set_last_offset(int(legacy['last_offset']))
            except (TypeError, ValueError):
                pass

    # ---- схема ------------------------------------------------------------------

    def _connect(self):
        """Соединение + схема + индексы; свежий файл — сразу с
        приватными правами (как конфиг: best effort)."""
        fresh = not os.path.exists(self._path)
        conn = sqlite3.connect(self._path)
        conn.execute(
            'CREATE TABLE IF NOT EXISTS files ('
            'file_id TEXT PRIMARY KEY, '
            'file_unique_id TEXT, '
            'hint TEXT NOT NULL DEFAULT \'\', '
            'ts REAL NOT NULL DEFAULT 0)')
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_files_uid '
            'ON files (file_unique_id)')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS chats ('
            'chat_id TEXT PRIMARY KEY, '
            'title TEXT NOT NULL DEFAULT \'\')')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS meta ('
            'key TEXT PRIMARY KEY, '
            'value TEXT NOT NULL DEFAULT \'\')')
        if fresh:
            try:
                security.create_private_dir(os.path.dirname(self._path))
                security.harden_file(self._path)
            except OSError:
                pass        # защита best effort: запись не роняем
        return conn

    # ---- чистка TTL ---------------------------------------------------------------

    def _maybe_cleanup(self, force=False):
        """Триггер чистки: стартап (force) либо не чаще раза в
        _CLEANUP_INTERVAL (прецедент: chat_history)."""
        if not self._path or not os.path.exists(self._path):
            self._last_cleanup = time.time()
            return
        now = time.time()
        if (not force
                and now - self._last_cleanup < _CLEANUP_INTERVAL):
            return
        self._cleanup()
        self._last_cleanup = now

    def _cleanup(self):
        """TTL реестра файлов (files_retention_days, п108) + VACUUM.
        Чаты и last_offset не протухают (реестр чатов ограничен числом
        чатов; offset — одно значение). ≤0 — чистка выключена."""
        if self._retention <= 0:
            return
        cutoff = time.time() - self._retention * 86400.0
        deleted = 0
        try:
            conn = self._connect()
            try:
                cur = conn.execute('DELETE FROM files WHERE ts < ?',
                                   (cutoff,))
                deleted = cur.rowcount
                if deleted:
                    conn.commit()       # VACUUM вне транзакции
                    conn.execute('VACUUM')
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: чистка не удалась: %s', e)
            return
        if deleted:
            _log.info('runtime: удалено старых файлов: %d (%s)',
                      deleted, self._path)

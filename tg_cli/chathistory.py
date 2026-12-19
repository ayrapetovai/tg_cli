# -*- coding: utf-8 -*-
"""Персистентная история чата (HARNESS.md «Персистентная история
чата», решение владельца 2026-12-19).

SQLite-хранилище нормализованных записей всех сообщений, прошедших
фильтры демона (белый список, баны): постоянный аудит переписки.
Переживает рестарт демона и /wipe (решение 1: /wipe стирает только
сессию harness.session, история остаётся). С inbox (ОЗУ, горячее
окно внешнего агента с cursor/непрочитанными) историю не путать:
пишет демон (_process_updates), читает LLM (инструмент chat_history,
фаза 2).

Решения владельца (2026-12-19):
- лимит per-chat (chat_history_limit; самые старые — первыми) +
  глобальная чистка (потолок chat_history_max_mb + VACUUM —
  паттерн SessionStore);
- запись — нормализованная запись inbox (чат, автор, текст,
  транскрипт голосовых, пересылки, admin-маркер); байты медиа НЕ
  пишутся (только file_id/имена);
- удаление сообщения из Telegram — только метка (deleted_at),
  физически не удаляем (решение 5). Хук метки — op_delete (фаза 2);
  в bot-режиме Bot API событий об удалениях чужих сообщений не даёт
  (сверено с чейнджлогом core.telegram.org) — метка покрывает
  удаления самого бота.

Ошибки персистентности/чистки — warning в client.log: демон жив
(паттерн SessionStore)."""

import json
import os
import sqlite3
import time

from . import security
from .logging_setup import get_logger

_log = get_logger()

_CLEANUP_INTERVAL = 24 * 3600     # чистка не чаще раза в сутки
_CLEANUP_OVERHEAD = 32 * 1024     # накладные расходы SQLite на файл
_CLEANUP_ROW_OVERHEAD = 200       # байт на строку (служебные данные)


class ChatHistoryStore:
    """История сообщений чатов: SQLite chat_history.db рядом с
    конфигом (путь разрешается от каталога конфига — прецедент
    harness.session).

    per_chat_limit — потолок записей НА ЧАТ (самые старые — первыми);
    0 — без лимита. max_bytes — потолок размера файла в БАЙТАХ (0 —
    не ограничен): при превышении удаляются самые старые записи.
    Чистка: при инициализации (стартап) и в процессе не чаще раза в
    24 часа; при превышении потолка — немедленно; после удалений —
    VACUUM (SQLite не сжимает файл после DELETE). Ошибки — warning:
    демон не умирает ради истории."""

    def __init__(self, path=None, per_chat_limit=0, max_bytes=0):
        self._path = str(path) if path else None
        self._limit = int(per_chat_limit or 0)
        self._max_bytes = float(max_bytes or 0)
        self._last_cleanup = 0.0
        if self._path:
            self._maybe_cleanup(force=True)   # стартап: чистим сразу

    # ---- запись ---------------------------------------------------------------

    def record(self, d):
        """Запись одного сообщения (нормализованный словарь inbox:
        chat_id, message_id, автор, текст, транскрипт голосовых,
        пересылки, admin-маркер; байты медиа не попадают — только
        file_id/имена). После вставки — срезка per-chat (самые
        старые первыми) и возможная чистка. Ошибка — warning:
        конвейер жив."""
        if not self._path or not isinstance(d, dict):
            return
        chat_id = d.get('chat_id')
        if chat_id is None:
            return
        chat_id = str(chat_id)
        try:
            date = float(d.get('date') or 0)
        except (TypeError, ValueError):
            date = 0.0
        author_id = d.get('author_id')
        raw = json.dumps(d, ensure_ascii=False)
        try:
            conn = self._connect()
            try:
                conn.execute(
                    'INSERT INTO chat_history '
                    '(chat_id, message_id, author_id, author, date, '
                    'record) VALUES (?, ?, ?, ?, ?, ?)',
                    (chat_id, d.get('message_id'),
                     str(author_id) if author_id is not None else None,
                     d.get('author'), date, raw))
                if self._limit > 0:
                    # Срезка per-chat: сверх лимита — самые старые
                    # (id ASC; AUTOINCREMENT — порядок arrivals)
                    conn.execute(
                        'DELETE FROM chat_history WHERE chat_id = ? '
                        'AND id NOT IN (SELECT id FROM chat_history '
                        'WHERE chat_id = ? ORDER BY id DESC LIMIT ?)',
                        (chat_id, chat_id, self._limit))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('chat_history: запись не сохранена '
                         '(chat=%s): %s', chat_id, e)
            return
        self._maybe_cleanup()

    # ---- схема -----------------------------------------------------------------

    def _connect(self):
        """Соединение + схема + индексы; свежий файл — сразу с
        приватными правами (как конфиг: best effort). deleted_at —
        метка удаления (фаза 2: хук op_delete); физическое удаление
        записей не выполняется (решение владельца 2026-12-19)."""
        fresh = not os.path.exists(self._path)
        conn = sqlite3.connect(self._path)
        conn.execute(
            'CREATE TABLE IF NOT EXISTS chat_history ('
            'id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'chat_id TEXT NOT NULL, '
            'message_id INTEGER, '
            'author_id TEXT, '
            'author TEXT, '
            'date REAL NOT NULL DEFAULT 0, '
            'record TEXT NOT NULL, '
            'deleted_at REAL)')
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_ch_chat '
            'ON chat_history (chat_id, id)')
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_ch_mid '
            'ON chat_history (chat_id, message_id)')
        if fresh:
            try:
                security.create_private_dir(os.path.dirname(self._path))
                security.harden_file(self._path)
            except OSError:
                pass        # защита best effort: запись не роняем
        return conn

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
        """Срезка под потолок (самые старые записи первыми) + VACUUM."""
        deleted = 0
        try:
            conn = self._connect()
            try:
                if self._max_bytes > 0:
                    deleted = self._trim_to_limit(conn)
                if deleted:
                    conn.commit()       # VACUUM вне транзакции
                    conn.execute('VACUUM')
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('chat_history: чистка не удалась: %s', e)
            return
        if deleted:
            _log.info('chat_history: удалено старых записей: %d (%s)',
                      deleted, self._path)

    def _trim_to_limit(self, conn):
        """Срезка под потолок файла: пока суммарный объём записей не
        укладывается в лимит минус накладные расходы — удаляются
        самые старые (id ASC). Возврат: число удалённых записей.
        Файл сжимается VACUUM'ом в _cleanup (DELETE размер не
        уменьшает)."""
        try:
            if os.path.getsize(self._path) <= self._max_bytes:
                return 0
        except OSError:
            return 0
        rows = conn.execute(
            'SELECT id, length(CAST(record AS BLOB)) '
            'FROM chat_history ORDER BY id ASC').fetchall()
        if not rows:
            return 0
        budget = (self._max_bytes - _CLEANUP_OVERHEAD
                  - _CLEANUP_ROW_OVERHEAD * len(rows))
        total = sum(r[1] for r in rows)
        deleted = 0
        for rid, row_size in rows:      # от самой старой
            if total <= budget:
                break
            total -= row_size
            conn.execute('DELETE FROM chat_history WHERE id = ?', (rid,))
            deleted += 1
        return deleted

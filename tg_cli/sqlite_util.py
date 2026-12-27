# -*- coding: utf-8 -*-
"""Общие механизмы SQLite-хранилищ рядом с конфигом (chat_history.db,
harness.session, runtime.db): троттлинг чистки (CleanupMixin) и
транзакция чистки (run_cleanup + commit_vacuum).

Прецедент — chat_history (п108.2): чистка не чаще раза в интервал;
при превышении потолка файла (_max_bytes) — немедленно; на старте
(force=True) — немедленно. Ошибки SQLite/OS — warning в журнал:
демон/клиент не умирает ради чистки."""

import os
import sqlite3
import time

# Частота чистки в процессе работы: не чаще раза в 24 часа
# (прецедент: chat_history._CLEANUP_INTERVAL; runtime.db — то же значение)
_CLEANUP_INTERVAL = 24 * 3600


class CleanupMixin:
    """Троттлинг чистки хранилища (прецедент: chat_history).

    Хранилище определяет _path, _last_cleanup и _cleanup(); потолок
    файла — _max_bytes (0 — без потолка; дефолт миксина). Вызовы:
    стартап (force=True в __init__) и после записей.
    """

    _max_bytes = 0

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


def run_cleanup(log, label, connect, purge):
    """Транзакция чистки: connect() — соединение; purge(conn) — удаления
    (возврат: что удалено — число или список); коммит+VACUUM — внутри
    purge (commit_vacuum). Ошибка SQLite/OS — warning (label с %s),
    возврат None (чистка не выполнилась; цикл жив)."""
    try:
        conn = connect()
        try:
            return purge(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as e:
        log.warning(label, e)
        return None


def commit_vacuum(conn, deleted):
    """Коммит после изменений + VACUUM (SQLite не сжимает файл после
    DELETE; VACUUM — вне транзакции). Нечего удалять — только коммит."""
    if deleted:
        conn.commit()       # VACUUM вне транзакции
        conn.execute('VACUUM')
    conn.commit()

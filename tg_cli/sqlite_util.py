# -*- coding: utf-8 -*-
"""Общие механизмы SQLite-хранилищ рядом с конфигом (chat_history.db,
harness.session, runtime.db): контекст-менеджер соединения (sql_conn,
п203), троттлинг чистки (CleanupMixin), транзакция чистки
(run_cleanup + commit_vacuum) и срезка под потолок файла (trim_plan —
общий алгоритм _trim_to_limit, п195).

Прецедент — chat_history (п108.2): чистка не чаще раза в интервал;
при превышении потолка файла (_max_bytes) — немедленно; на старте
(force=True) — немедленно. Ошибки SQLite/OS — warning в журнал:
демон/клиент не умирает ради чистки."""

from contextlib import contextmanager

import os
import sqlite3
import time

# Частота чистки в процессе работы: не чаще раза в 24 часа
# (прецедент: chat_history._CLEANUP_INTERVAL; runtime.db — то же значение)
_CLEANUP_INTERVAL = 24 * 3600

# Запас на накладные расходы файла (схема SQLite, заголовки строк,
# ключи): после VACUUM размер ~ суммарный payload + ~200 байт на
# строку + схема (прецедент: chat_history / harness.session; п195 —
# консолидация дубля _trim_to_limit)
_CLEANUP_OVERHEAD = 32 * 1024
_CLEANUP_ROW_OVERHEAD = 200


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


@contextmanager
def sql_conn(connect):
    """Контекст-менеджер соединения: connect() — соединение, close —
    гарантированно в finally. Тело вызывающего кода сохраняется
    дословно (отступы не перенумеровываются): бойтлейп
    «conn = connect() / try: / finally: / conn.close()» сжимается в
    одну строку «with sql_conn(connect) as conn:» (п203, батч A).
    Ранние return в теле работают: close — в finally менеджера."""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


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


def trim_plan(rows, max_bytes):
    """Сколько самых старых строк удалить, чтобы суммарный payload
    уложился в потолок файла минус накладные расходы (_CLEANUP_*).
    rows — [(ключ, размер_байт), ...], отсортирован от старых к новым
    (ORDER BY ... ASC в вызывающем коде). Возврат: число строк к
    удалению (префикс rows). Алгоритм срезки chat_history/
    harness_session — п195 консолидировал дубль _trim_to_limit."""
    budget = (max_bytes - _CLEANUP_OVERHEAD
              - _CLEANUP_ROW_OVERHEAD * len(rows))
    total = sum(row[1] for row in rows)
    count = 0
    for _, row_size in rows:      # от самой старой
        if total <= budget:
            break
        total -= row_size
        count += 1
    return count

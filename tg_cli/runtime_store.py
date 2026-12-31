# -*- coding: utf-8 -*-
"""Реестр рантайм-данных (п108, решение владельца 2026-12-24/25;
п108.2 — демон-писатель, решение владельца 2026-12-25): SQLite
runtime.db рядом с конфигом (прецедент: chat_history.db).

Принцип владельца (2026-12-24): конфиг — только статические настройки;
рантайм-данные живут здесь:
  * files — знакомые файлы ({file_id: подсказка}, Tab-дополнение
    команды file); file_unique_id — перманентный идентификатор файла:
    если Telegram перевыпустит file_id того же файла, запись
    реестра получает новый file_id (совпадение по file_unique_id);
    TTL — files_retention_days (дефолт 30; владелец 2026-12-25:
    «по времени, как у Telegram»; ≤0 — без чистки);
  * chats — знакомые чаты ({chat_id: название + username — п208},
    updates/watch/chatting); без TTL (реестр ограничен числом чатов);
  * meta — last_offset (offset поллинга getUpdates в watch), offset
    апдейтов демона (ключ agentd_offset — п53 ч.2 → реестр,
    решение владельца 2026-12-25: файл agentd.offset.json
    упразднён) и счётчики токенов Harness (ключ harness_usage —
    п92 → реестр, решение владельца 2026-12-25: файл
    harness.usage.json упразднён);
  * bans — баны и счётчики хак-попыток демона (п108.2): забаненный
    автор переживает рестарт;
  * strangers — незнакомцы и временные разрешения демона (п108.2):
    автор, имя, first_seen, флаг «разрешён писать»;
  * send_queue — очередь отложенной отправки send_later демона
    (п108.2): обещанная отправка переживает рестарт;
  * schedule — задания планировщика (п108.2; легаси schedule.json
    перенесён — код миграции удалён);
  * repl_history — история команд REPL (решение владельца
    2026-12-25): history.txt упразднён, история живёт в реестре.

Писатели (п108.2): клиент (REPL/CLI-команды) — files/chats и
repl_history (полная синхронизация при выходе REPL); демон —
bans/strangers/send_queue (единственный писатель, полная
синхронизация таблицы), счётчики токенов Harness (meta
harness_usage — периодически + при выключении) и offset апдейтов
(meta agentd_offset — граница батча + выключение); CLI И демон —
schedule (per-job upsert — взаимной перезаписи нет). Гонки между
процессами переваривает SQLite
(локи + busy_timeout). Чистка: при создании (force) и в процессе не
чаще раза в 24 часа (прецедент: chat_history); после удалений —
VACUUM (SQLite не сжимает файл после DELETE). Ошибки — warning:
клиент и демон не умирают ради реестра.
"""
import json
import logging
import os
import sqlite3
import time

from . import security
from .sqlite_util import CleanupMixin, commit_vacuum, run_cleanup, sql_conn

_log = logging.getLogger('tg_cli.runtime')

# Дефолтный TTL реестра файлов, ДНИ (п108, владелец 2026-12-25:
# «по времени, как у Telegram»; потолок ключом files_retention_days)
DEFAULT_RETENTION_DAYS = 30


class JobsMixin:
    """Задания расписания планировщика (п54).

    Перенос из RuntimeErrorStore (R0904 — п150)."""

    def job_put(self, job_id, job):
        """Upsert задания расписания (JSON). True — сохранено. Ошибка
        — warning, False."""
        if not self._path or not job_id:
            return False
        try:
            with sql_conn(self._connect) as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO schedule (job_id, job) '
                    'VALUES (?, ?)',
                    (str(job_id), json.dumps(job, ensure_ascii=False)))
                conn.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            _log.warning('runtime: задание расписания не сохранено '
                         '(%s): %s', job_id, e)
            return False
        return True

    def job_del(self, job_id):
        """Удалить задание расписания. True — удалено (или не было)."""
        if not self._path or not job_id:
            return False
        try:
            with sql_conn(self._connect) as conn:
                conn.execute('DELETE FROM schedule WHERE job_id = ?',
                             (str(job_id),))
                conn.commit()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: задание расписания не удалено '
                         '(%s): %s', job_id, e)
            return False
        return True

    def jobs_all(self):
        """{job_id: задание} — все задания расписания. Ошибка — {}.
        Файла нет — пусто (чтение не создаёт файл, прецедент:
        last_offset)."""
        out = {}
        if not self._path or not os.path.exists(self._path):
            return out
        try:
            with sql_conn(self._connect) as conn:
                for jid, raw in conn.execute(
                        'SELECT job_id, job FROM schedule ORDER BY rowid'):
                    try:
                        job = json.loads(raw)
                    except ValueError:
                        continue    # битая запись — пропускаем
                    if isinstance(job, dict):
                        out[str(jid)] = job
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: расписание не прочитано: %s', e)
            return {}
        return out


class ReplHistoryMixin:
    """История команд REPL (п108.2).

    Перенос из RuntimeErrorStore (R0904 — п150)."""

    def history_all(self):
        """Список команд истории REPL (старые первыми, seq). Ошибка —
        []. Файла нет — пусто (чтение не создаёт файл, прецедент:
        last_offset)."""
        if not self._path or not os.path.exists(self._path):
            return []
        try:
            with sql_conn(self._connect) as conn:
                return [cmd for (cmd,) in conn.execute(
                    'SELECT cmd FROM repl_history ORDER BY seq')]
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: история REPL не прочитана: %s', e)
            return []

    def history_sync(self, commands):
        """Полная синхронизация таблицы repl_history (REPL — писатель:
        при выходе пишет весь список; строки маскируются на стороне
        вызывающего — п103 уровень 0, п. г). Ошибка — warning."""
        if not self._path:
            return
        try:
            with sql_conn(self._connect) as conn:
                conn.execute('DELETE FROM repl_history')
                for cmd in commands or ():
                    conn.execute('INSERT INTO repl_history (cmd) '
                                 'VALUES (?)', (str(cmd),))
                conn.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            _log.warning('runtime: история REPL не сохранена: %s', e)


class RuntimeErrorStore(CleanupMixin, JobsMixin,
                        ReplHistoryMixin):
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

    # ---- бойтлейпы таблиц (п204, батч A.2) ------------------------------------

    def _registry_rows(self, sql, label):
        """{key: value} из таблицы реестра (общий бойтлейп get_files/
        get_chats); ошибка — warning: {}."""
        out = {}
        if not self._path:
            return out
        try:
            with sql_conn(self._connect) as conn:
                for row in conn.execute(sql):
                    out[row[0]] = row[1]
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: %s не прочитаны: %s', label, e)
        return out

    def _meta_int(self, key):
        """Целое из meta по ключу (общий бойтлейп get_last_offset/
        get_agentd_offset); нет файла/ошибка/мусор — None."""
        if not self._path or not os.path.exists(self._path):
            return None
        try:
            with sql_conn(self._connect) as conn:
                row = conn.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (key,)).fetchone()
        except (sqlite3.Error, OSError):
            return None
        if not row:
            return None
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return None

    def _meta_set(self, key, value):
        """Целое в meta по ключу (общий бойтлейп set_last_offset/
        set_agentd_offset); мусор — warning."""
        if not self._path:
            return
        try:
            value = int(value)
        except (TypeError, ValueError):
            _log.warning('runtime: %s не сохранён — мусор: %r', key, value)
            return
        try:
            with sql_conn(self._connect) as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO meta (key, value) '
                    'VALUES (?, ?)', (key, str(value)))
                conn.commit()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: %s не сохранён: %s', key, e)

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
            with sql_conn(self._connect) as conn:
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
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: файл не сохранён (%s): %s', file_id, e)
            return
        self._maybe_cleanup()

    def get_files(self):
        """{file_id: подсказка} в порядке реестра (старые первыми —
        rowid; next(reversed(...)) — последний знакомый файл).
        Ошибка — {}."""
        return self._registry_rows(
            'SELECT file_id, hint FROM files ORDER BY rowid', 'файлы')

    # ---- чаты -----------------------------------------------------------------

    def remember_chat(self, chat_id, title, username=None):
        """Запомнить чат ({chat_id: название}). Возвращает True, если
        были изменения. username (п208): None — сохранить имеющийся
        (писатель без username не затирает известное)."""
        if not self._path or chat_id is None:
            return False
        key = str(chat_id)
        try:
            with sql_conn(self._connect) as conn:
                row = conn.execute(
                    'SELECT title, username FROM chats WHERE chat_id = ?',
                    (key,)).fetchone()
                name = str(username if username is not None
                           else (row[1] if row else ''))
                if row is not None and row[0] == title and row[1] == name:
                    return False
                conn.execute(
                    'INSERT OR REPLACE INTO chats (chat_id, title, '
                    'username) VALUES (?, ?, ?)',
                    (key, str(title or ''), name))
                conn.commit()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: чат не сохранён (%s): %s', key, e)
            return False
        return True

    def get_chats(self):
        """{chat_id: название} в порядке реестра. Ошибка — {}."""
        return self._registry_rows(
            'SELECT chat_id, title FROM chats ORDER BY rowid', 'чаты')

    def get_chat_rows(self):
        """Строки (chat_id, title, username) реестра в порядке реестра
        (п208: поиск команды chats). Ошибка — []."""
        out = []
        if not self._path:
            return out
        try:
            with sql_conn(self._connect) as conn:
                for row in conn.execute(
                        'SELECT chat_id, title, username FROM chats '
                        'ORDER BY rowid'):
                    out.append(tuple(row))
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: чаты не прочитаны: %s', e)
        return out

    # ---- last_offset -----------------------------------------------------------

    def get_last_offset(self):
        """Offset поллинга getUpdates (watch). 0 — не задан/мусор."""
        value = self._meta_int('last_offset')
        return value if value is not None else 0

    def set_last_offset(self, value):
        """Сохранить offset поллинга (реестр — п108). Мусор — warning."""
        self._meta_set('last_offset', value)

    # ---- offset апдейтов демона (п53 ч.2 → реестр; решение
    # владельца 2026-12-25: файл agentd.offset.json упразднён) ----

    def get_agentd_offset(self):
        """Offset апдейтов getUpdates демона. 0 — не задан/мусор
        (чтение не создаёт файл, прецедент: last_offset)."""
        value = self._meta_int('agentd_offset')
        return value if value is not None and value >= 0 else 0

    def set_agentd_offset(self, value):
        """Сохранить offset апдейтов демона (писатель — демон:
        граница батча + выключение, п53 ч.2). Мусор — warning."""
        self._meta_set('agentd_offset', value)

    # ---- счётчики токенов Harness (п92 → реестр; решение владельца
    # 2026-12-25: файл harness.usage.json упразднён) -------------------------------

    def get_usage(self):
        """{users, service} — снимок счётчиков токенов Harness;
        отсутствует/битый — {} (чтение не создаёт файл, прецедент:
        last_offset)."""
        if not self._path or not os.path.exists(self._path):
            return {}
        try:
            with sql_conn(self._connect) as conn:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'harness_usage'"
                ).fetchone()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: счётчики не прочитаны: %s', e)
            return {}
        if not row:
            return {}
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def set_usage(self, snapshot):
        """Полная запись снимка счётчиков токенов (писатель — Harness
        демона: периодически + при выключении; дата не хранится —
        счётчики текущего дня, п92). Ошибка — warning."""
        if not self._path:
            return
        try:
            with sql_conn(self._connect) as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO meta (key, value) '
                    "VALUES ('harness_usage', ?)",
                    (json.dumps(snapshot or {}, ensure_ascii=False),))
                conn.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            _log.warning('runtime: счётчики не сохранены: %s', e)

    # ---- баны/счётчики хак-попыток (писатель — демон, п108.2) -----------------

    def sync_hacks(self, hacks, banned):
        """Полная синхронизация таблицы bans (демон — единственный
        писатель: последняя запись выигрывает полным состоянием,
        таблица мала — полная запись дешёва). hacks — {author: число
        попыток}, banned — множество забаненных авторов. Ошибка —
        warning."""
        if not self._path:
            return
        hacks = hacks or {}
        banned = banned or ()
        try:
            with sql_conn(self._connect) as conn:
                conn.execute('DELETE FROM bans')
                for author in set(hacks) | set(banned):
                    conn.execute(
                        'INSERT INTO bans (author_id, attempts, banned) '
                        'VALUES (?, ?, ?)',
                        (str(author), int(hacks.get(author, 0)),
                         1 if author in banned else 0))
                conn.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            _log.warning('runtime: баны не сохранены: %s', e)

    def load_hacks(self):
        """({author: число попыток}, множество забаненных); ошибка —
        ({}, set()). Файла нет — пусто (чтение не создаёт файл,
        прецедент: last_offset)."""
        hacks, banned = {}, set()
        if not self._path or not os.path.exists(self._path):
            return hacks, banned
        try:
            with sql_conn(self._connect) as conn:
                for author, attempts, is_banned in conn.execute(
                        'SELECT author_id, attempts, banned FROM bans'):
                    try:
                        hacks[str(author)] = int(attempts)
                    except (TypeError, ValueError):
                        hacks[str(author)] = 0
                    if is_banned:
                        banned.add(str(author))
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: баны не прочитаны: %s', e)
            return {}, set()
        return hacks, banned

    # ---- незнакомцы (писатель — демон, п108.2) ---------------------------------

    def sync_strangers(self, strangers, allowed):
        """Полная синхронизация таблицы strangers (демон —
        единственный писатель): strangers — {author: {'name',
        'first_seen'}}, allowed — множество временно разрешённых
        авторов. Авторы только с разрешением пишутся синтетической
        записью (имя пусто, first_seen 0) — при загрузке возвращаются
        только в множестве разрешённых. Ошибка — warning."""
        if not self._path:
            return
        strangers = strangers or {}
        allowed = allowed or ()
        try:
            with sql_conn(self._connect) as conn:
                conn.execute('DELETE FROM strangers')
                for author in set(strangers) | set(allowed):
                    entry = strangers.get(author) or {}
                    conn.execute(
                        'INSERT INTO strangers '
                        '(author_id, name, first_seen, allowed) '
                        'VALUES (?, ?, ?, ?)',
                        (str(author), str(entry.get('name') or ''),
                         float(entry.get('first_seen') or 0),
                         1 if author in allowed else 0))
                conn.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            _log.warning('runtime: незнакомцы не сохранены: %s', e)

    def load_strangers(self):
        """({author: {'name', 'first_seen'}}, множество разрешённых);
        ошибка — ({}, set()). Файла нет — пусто (чтение не создаёт
        файл, прецедент: last_offset). Синтетические записи «только
        разрешение» (автор не в strangers, но разрешён: имя пусто и
        first_seen 0) возвращаются только в множестве разрешённых —
        состояние демона восстанавливается точно."""
        strangers, allowed = {}, set()
        if not self._path or not os.path.exists(self._path):
            return strangers, allowed
        try:
            with sql_conn(self._connect) as conn:
                for author, name, first_seen, is_allowed in conn.execute(
                        'SELECT author_id, name, first_seen, allowed '
                        'FROM strangers'):
                    try:
                        fs = float(first_seen)
                    except (TypeError, ValueError):
                        fs = 0.0
                    name = name or ''
                    if is_allowed and not name and not fs:
                        allowed.add(str(author))
                        continue
                    strangers[str(author)] = {'name': name,
                                              'first_seen': fs}
                    if is_allowed:
                        allowed.add(str(author))
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: незнакомцы не прочитаны: %s', e)
            return {}, set()
        return strangers, allowed

    # ---- очередь отложенной отправки (писатель — демон, п108.2) ----------------

    def sync_queue(self, records):
        """Полная синхронизация таблицы send_queue (демон —
        единственный писатель): records — список записей очереди
        (send_at/chat/text/kwargs/tries/error); отправленные просто
        не входят. Ошибка — warning."""
        if not self._path:
            return
        try:
            with sql_conn(self._connect) as conn:
                conn.execute('DELETE FROM send_queue')
                for rec in records or ():
                    conn.execute(
                        'INSERT INTO send_queue '
                        '(send_at, chat, text, kwargs, tries, error) '
                        'VALUES (?, ?, ?, ?, ?, ?)',
                        (float(rec.get('send_at') or 0),
                         str(rec.get('chat') or ''),
                         str(rec.get('text') or ''),
                         json.dumps(rec.get('kwargs') or {},
                                    ensure_ascii=False),
                         int(rec.get('tries') or 0),
                         rec.get('error') or None))
                conn.commit()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            _log.warning('runtime: очередь отложенной отправки не '
                         'сохранена: %s', e)

    def load_queue(self):
        """Список записей очереди send_later (включая упавшие — поле
        error: статус покажет полную картину, демон их не повторяет);
        ошибка — []. Файла нет — пусто (чтение не создаёт файл,
        прецедент: last_offset)."""
        if not self._path or not os.path.exists(self._path):
            return []
        try:
            with sql_conn(self._connect) as conn:
                out = []
                for send_at, chat, text, kw, tries, error in conn.execute(
                        'SELECT send_at, chat, text, kwargs, tries, '
                        'error FROM send_queue ORDER BY seq'):
                    rec = {'send_at': send_at, 'chat': chat,
                           'text': text, 'tries': tries}
                    try:
                        kwargs = json.loads(kw) if kw else {}
                    except ValueError:
                        kwargs = {}
                    rec['kwargs'] = (kwargs if isinstance(kwargs, dict)
                                     else {})
                    if error:
                        rec['error'] = error
                    out.append(rec)
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: очередь отложенной отправки не '
                         'прочитана: %s', e)
            return []
        return out

    # ---- расписание заданий (писатели — CLI и демон, п108.2) -------------------

    # ---- история команд REPL (писатель — клиент, п108.2/решение
    # владельца 2026-12-25: history.txt упразднён) -------------------------------

    # ---- схема ------------------------------------------------------------------

    def _connect(self):
        """Соединение + схема + индексы; свежий файл — сразу с
        приватными правами (как конфиг: best effort). busy_timeout —
        пишут два процесса (клиент + демон, п108.2): ждём освобождения
        блокировки вместо мгновенного «database is locked»."""
        fresh = not os.path.exists(self._path)
        conn = sqlite3.connect(self._path)
        conn.execute('PRAGMA busy_timeout = 5000')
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
            'title TEXT NOT NULL DEFAULT \'\', '
            'username TEXT NOT NULL DEFAULT \'\')')
        # п208: колонка username в существующем реестре (CREATE IF NOT
        # EXISTS не добавляет колонки в готовую таблицу — миграция)
        cols = {row[1] for row in conn.execute('PRAGMA table_info(chats)')}
        if 'username' not in cols:
            conn.execute(
                "ALTER TABLE chats ADD COLUMN username TEXT "
                "NOT NULL DEFAULT ''")
        conn.execute(
            'CREATE TABLE IF NOT EXISTS meta ('
            'key TEXT PRIMARY KEY, '
            'value TEXT NOT NULL DEFAULT \'\')')
        # Демон-писатель (п108.2): баны/хак-счётчики, незнакомцы,
        # очередь отложенной отправки, задания планировщика
        conn.execute(
            'CREATE TABLE IF NOT EXISTS bans ('
            'author_id TEXT PRIMARY KEY, '
            'attempts INTEGER NOT NULL DEFAULT 0, '
            'banned INTEGER NOT NULL DEFAULT 0)')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS strangers ('
            'author_id TEXT PRIMARY KEY, '
            'name TEXT NOT NULL DEFAULT \'\', '
            'first_seen REAL NOT NULL DEFAULT 0, '
            'allowed INTEGER NOT NULL DEFAULT 0)')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS send_queue ('
            'seq INTEGER PRIMARY KEY AUTOINCREMENT, '
            'send_at REAL NOT NULL DEFAULT 0, '
            'chat TEXT NOT NULL DEFAULT \'\', '
            'text TEXT NOT NULL DEFAULT \'\', '
            'kwargs TEXT NOT NULL DEFAULT \'{}\', '
            'tries INTEGER NOT NULL DEFAULT 0, '
            'error TEXT)')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS schedule ('
            'job_id TEXT PRIMARY KEY, '
            'job TEXT NOT NULL)')
        # История команд REPL (решение владельца 2026-12-25:
        # history.txt упразднён)
        conn.execute(
            'CREATE TABLE IF NOT EXISTS repl_history ('
            'seq INTEGER PRIMARY KEY AUTOINCREMENT, '
            "cmd TEXT NOT NULL DEFAULT '')")
        security.harden_new_db(self._path, fresh)
        return conn

    # ---- чистка TTL ---------------------------------------------------------------

    def _cleanup(self):
        """TTL реестра файлов (files_retention_days, п108) + VACUUM.
        Чаты и last_offset не протухают (реестр чатов ограничен числом
        чатов; offset — одно значение). ≤0 — чистка выключена."""
        if self._retention <= 0:
            return
        deleted = run_cleanup(
            _log, 'runtime: чистка не удалась: %s',
            self._connect, self._purge)
        if deleted:
            _log.info('runtime: удалено старых файлов: %d (%s)',
                      deleted, self._path)

    def _purge(self, conn):
        """Тело чистки: удаление протухших файлов + VACUUM; возврат —
        число удалённых записей."""
        cutoff = time.time() - self._retention * 86400.0
        cur = conn.execute('DELETE FROM files WHERE ts < ?', (cutoff,))
        deleted = cur.rowcount
        commit_vacuum(conn, deleted)
        return deleted

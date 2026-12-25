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
  * chats — знакомые чаты ({chat_id: название}, updates/watch/
    chatting); без TTL (реестр ограничен числом чатов);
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

    # ---- offset апдейтов демона (п53 ч.2 → реестр; решение
    # владельца 2026-12-25: файл agentd.offset.json упразднён) ----

    def get_agentd_offset(self):
        """Offset апдейтов getUpdates демона. 0 — не задан/мусор
        (чтение не создаёт файл, прецедент: last_offset)."""
        if not self._path or not os.path.exists(self._path):
            return 0
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'agentd_offset'"
                ).fetchone()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return 0
        if not row:
            return 0
        try:
            off = int(row[0])
        except (TypeError, ValueError):
            return 0
        return off if off >= 0 else 0

    def set_agentd_offset(self, value):
        """Сохранить offset апдейтов демона (писатель — демон:
        граница батча + выключение, п53 ч.2). Мусор — warning."""
        if not self._path:
            return
        try:
            value = int(value)
        except (TypeError, ValueError):
            _log.warning('runtime: agentd_offset не сохранён — мусор: %r',
                         value)
            return
        try:
            conn = self._connect()
            try:
                conn.execute(
                    'INSERT OR REPLACE INTO meta (key, value) '
                    "VALUES ('agentd_offset', ?)", (str(value),))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: agentd_offset не сохранён: %s', e)

    # ---- счётчики токенов Harness (п92 → реестр; решение владельца
    # 2026-12-25: файл harness.usage.json упразднён) -------------------------------

    def get_usage(self):
        """{users, service} — снимок счётчиков токенов Harness;
        отсутствует/битый — {} (чтение не создаёт файл, прецедент:
        last_offset)."""
        if not self._path or not os.path.exists(self._path):
            return {}
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'harness_usage'"
                ).fetchone()
            finally:
                conn.close()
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
            conn = self._connect()
            try:
                conn.execute(
                    'INSERT OR REPLACE INTO meta (key, value) '
                    "VALUES ('harness_usage', ?)",
                    (json.dumps(snapshot or {}, ensure_ascii=False),))
                conn.commit()
            finally:
                conn.close()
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
            conn = self._connect()
            try:
                conn.execute('DELETE FROM bans')
                for author in set(hacks) | set(banned):
                    conn.execute(
                        'INSERT INTO bans (author_id, attempts, banned) '
                        'VALUES (?, ?, ?)',
                        (str(author), int(hacks.get(author, 0)),
                         1 if author in banned else 0))
                conn.commit()
            finally:
                conn.close()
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
            conn = self._connect()
            try:
                for author, attempts, is_banned in conn.execute(
                        'SELECT author_id, attempts, banned FROM bans'):
                    try:
                        hacks[str(author)] = int(attempts)
                    except (TypeError, ValueError):
                        hacks[str(author)] = 0
                    if is_banned:
                        banned.add(str(author))
            finally:
                conn.close()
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
            conn = self._connect()
            try:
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
            finally:
                conn.close()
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
            conn = self._connect()
            try:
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
            finally:
                conn.close()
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
            conn = self._connect()
            try:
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
            finally:
                conn.close()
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
            conn = self._connect()
            try:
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
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: очередь отложенной отправки не '
                         'прочитана: %s', e)
            return []
        return out

    # ---- расписание заданий (писатели — CLI и демон, п108.2) -------------------

    def job_put(self, job_id, job):
        """Upsert задания расписания (JSON). True — сохранено. Ошибка
        — warning, False."""
        if not self._path or not job_id:
            return False
        try:
            conn = self._connect()
            try:
                conn.execute(
                    'INSERT OR REPLACE INTO schedule (job_id, job) '
                    'VALUES (?, ?)',
                    (str(job_id), json.dumps(job, ensure_ascii=False)))
                conn.commit()
            finally:
                conn.close()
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
            conn = self._connect()
            try:
                conn.execute('DELETE FROM schedule WHERE job_id = ?',
                             (str(job_id),))
                conn.commit()
            finally:
                conn.close()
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
            conn = self._connect()
            try:
                for jid, raw in conn.execute(
                        'SELECT job_id, job FROM schedule ORDER BY rowid'):
                    try:
                        job = json.loads(raw)
                    except ValueError:
                        continue    # битая запись — пропускаем
                    if isinstance(job, dict):
                        out[str(jid)] = job
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('runtime: расписание не прочитано: %s', e)
            return {}
        return out

    # ---- история команд REPL (писатель — клиент, п108.2/решение
    # владельца 2026-12-25: history.txt упразднён) -------------------------------

    def history_all(self):
        """Список команд истории REPL (старые первыми, seq). Ошибка —
        []. Файла нет — пусто (чтение не создаёт файл, прецедент:
        last_offset)."""
        if not self._path or not os.path.exists(self._path):
            return []
        try:
            conn = self._connect()
            try:
                return [cmd for (cmd,) in conn.execute(
                    'SELECT cmd FROM repl_history ORDER BY seq')]
            finally:
                conn.close()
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
            conn = self._connect()
            try:
                conn.execute('DELETE FROM repl_history')
                for cmd in commands or ():
                    conn.execute('INSERT INTO repl_history (cmd) '
                                 'VALUES (?)', (str(cmd),))
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            _log.warning('runtime: история REPL не сохранена: %s', e)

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
            'title TEXT NOT NULL DEFAULT \'\')')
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

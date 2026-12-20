# -*- coding: utf-8 -*-
"""Персистентная история чата (HARNESS.md «Персистентная история
чата», решение владельца 2026-12-19).

SQLite-хранилище нормализованных записей всех сообщений, прошедших
фильтры демона (белый список, баны): постоянный аудит переписки.
Переживает рестарт демона и /wipe (решение 1: /wipe стирает только
сессию harness.session, история остаётся). С inbox (ОЗУ, горячее
окно внешнего агента с cursor/непрочитанными) историю не путать:
пишет демон (_process_updates — входящие; _log_sent — исходящие,
фаза 3: Telegram не отдаёт боту его собственные сообщения), читает
LLM (инструмент chat_history, фаза 2).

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
import re
import sqlite3
import threading
import time

from . import security
from .logging_setup import get_logger

_log = get_logger()

_CLEANUP_INTERVAL = 24 * 3600     # чистка не чаще раза в сутки
_CLEANUP_OVERHEAD = 32 * 1024     # накладные расходы SQLite на файл
_CLEANUP_ROW_OVERHEAD = 200       # байт на строку (служебные данные)

# Потолок выдачи поиска (записей на вызов) — как у op_sent (200)
SEARCH_LIMIT_CAP = 200


def _casefold(s):
    """Регистронезависимое сравнение для SQLite: LOWER()/LIKE у
    stdlib-SQLite ASCII-only, кириллицу не нижний регистр — поэтому
    поиск гоняет record и запрос через casefold (Unicode) и сверяет
    LIKE'ом. Не-строки (None) — как есть."""
    return s.casefold() if isinstance(s, str) else s


# Значимые поля записи для regex-поиска (LLM-ревью #1081/#1082:
# regex сопоставляет по ВСЕМУ record — текст + транскрипт + цитата +
# автор; тот же охват, что у подстрочного поиска). Публичная —
# agentd берёт её для метки сматчившегося поля в выдаче.
REGEX_FIELDS = ('text', 'transcript', 'reply_text', 'author')

# Кеш скомпилированных паттернов для UDF (один паттерн на запрос;
# потолок записей — паттерн приходит от админа/модели)
_REGEX_CACHE = {}
_REGEX_CACHE_CAP = 64

# ReDoS-страховка (решение владельца 2026-12-20): adversarial
# паттерн вида (a+)+$ катстрофически бэктректится — поиск по истории
# с regex выполняется в отдельном daemon-потоке; по таймауту —
# честная ошибка RegexTimeout (модель/CLI видят, что сработал
# тайм-аут, а не пустую выдачу). Зависший поток дочитает паттерн
# сам (daemon — выход процесса не блокирует).
REGEX_TIMEOUT_SEC = 10.0


class RegexTimeout(RuntimeError):
    """Таймаут regex-поиска (ReDoS-страховка): честная ошибка, а не
    пустой результат — вызывающий (опы) превращает её в ясный
    отказ с объяснением для модели."""


def _regex_guarded(fn):
    """Выполнить fn в daemon-потоке с таймаутом REGEX_TIMEOUT_SEC
    (страховка от катстрофического бэктрекинга в UDF regex_match).
    Таймаут — RegexTimeout наружу; исключение fn — наружу; результат
    fn — наружу. Поток после таймаута не убивается (потоки Python
    неубиваемы) — дочитает паттерн и умрёт сам."""
    box = {}

    def run():
        try:
            box['result'] = fn()
        except Exception as e:      # наружу как есть (честно)
            box['error'] = e

    t = threading.Thread(target=run, daemon=True,
                         name='chathistory-regex')
    t.start()
    t.join(REGEX_TIMEOUT_SEC)
    if t.is_alive():
        raise RegexTimeout(
            f'regex: поиск занят больше {REGEX_TIMEOUT_SEC:g} с — '
            'паттерн слишком сложный')
    if 'error' in box:
        raise box['error']
    return box.get('result')


def _regex_compile(pattern):
    """Компиляция regex с IGNORECASE (консистентно с подстрочным
    поиском — регистр не важен); кеш скомпилированного (потолок
    записей). Битый паттерн — re.error наружу (честная ошибка, не
    пустая выдача); в нормальном потоке паттерн проверен вызывающим
    (agentd → CommandError)."""
    rx = _REGEX_CACHE.get(pattern)
    if rx is None:
        rx = re.compile(pattern, re.IGNORECASE)
        if len(_REGEX_CACHE) < _REGEX_CACHE_CAP:
            _REGEX_CACHE[pattern] = rx
    return rx


def _regex_match(record_json, pattern):
    """SQLite UDF (create_function, прецедент — nolower): regex-
    сопоставление по значимым полям записи (REGEX_FIELDS). 1/0 для
    SQL WHERE. Битый record (не JSON/не dict) — 0; битый паттерн —
    re.error наружу (честная ошибка)."""
    try:
        rec = json.loads(record_json)
    except (ValueError, TypeError):
        return 0
    if not isinstance(rec, dict):
        return 0
    rx = _regex_compile(pattern)
    for key in REGEX_FIELDS:
        v = rec.get(key)
        if isinstance(v, str) and rx.search(v):
            return 1
    return 0


def _reply_to_col(d):
    """reply_to записи → значение колонки (целое; нет/мусор — None).
    Колонка — решение владельца 2026-12-20 (миграция из record
    JSON); в самой записи поле остаётся как было (полный аудит)."""
    v = (d or {}).get('reply_to')
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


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
            # Тихая потеря недопустима: без chat_id запись не сохраняется
            # вовсе — warning в лог (решение владельца 2026-12-20:
            # наблюдаемость после бага «голых» апдейтов user-чатов)
            _log.warning('chat_history: запись отброшена — нет chat_id '
                         '(message_id=%s, автор=%s)',
                         d.get('message_id'), d.get('author'))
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
                    'reply_to, record) VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (chat_id, d.get('message_id'),
                     str(author_id) if author_id is not None else None,
                     d.get('author'), date, _reply_to_col(d), raw))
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

    # ---- метка удаления --------------------------------------------------------

    def mark_deleted(self, chat_id, message_id, when=None):
        """Пометить сообщение удалённым (решение владельца
        2026-12-19, пункт 5): deleted_at — время удаления, запись
        ФИЗИЧЕСКИ НЕ удаляется и остаётся доступной (поиск её
        видит с меткой). Хук — op_delete после успешного
        deleteMessage. Первичная метка сохраняется (повторный
        delete не сдвигает время). Возврат: число помеченных
        записей (0 — в истории нет или уже помечена). Ошибка —
        warning: конвейер жив."""
        if not self._path or not os.path.exists(self._path):
            return 0
        try:
            when = float(when if when is not None else time.time())
            mid = int(message_id)
        except (TypeError, ValueError):
            return 0
        try:
            conn = self._connect()
            try:
                cur = conn.execute(
                    'UPDATE chat_history SET deleted_at = ? '
                    'WHERE chat_id = ? AND message_id = ? '
                    'AND deleted_at IS NULL',
                    (when, str(chat_id), mid))
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('chat_history: метка удаления не поставлена '
                         '(chat=%s mid=%s): %s', chat_id, message_id, e)
            return 0

    # ---- поиск -----------------------------------------------------------------

    def _search_where(self, query, chat, author, since, until,
                     reply_to=None, media=None, before_id=None,
                     regex=False):
        """WHERE + аргументы для search и count — единая семантика
        фильтров. author — имя автора ИЛИ author_id (решение
        владельца 2026-12-20; имя — регистр не важен). Мусор
        since/until/reply_to/before_id — тихий игнор (ясный отказ —
        на вызывающем). reply_to — колонка (решение владельца
        2026-12-20); media — тип в record JSON ('any' — любое
        медиа); before_id — курсор пагинации: id < before_id
        (внутренний id таблицы, ORDER BY id DESC); regex — query
        интерпретировать как регулярное выражение (UDF regex_match,
        регистр не важен), иначе подстрока LIKE."""
        where = []
        args = []
        if query:
            q = str(query)
            if q:
                if regex:
                    where.append('regex_match(record, ?)')
                else:
                    where.append("nolower(record) LIKE '%' || nolower(?) || '%'")
                args.append(q)
        if chat is not None and str(chat) != '':
            where.append('chat_id = ?')
            args.append(str(chat))
        if author is not None and str(author).strip() != '':
            v = str(author).strip()
            where.append('(nolower(author) = nolower(?) OR author_id = ?)')
            args.extend([v, v])
        if since is not None:
            try:
                where.append('date >= ?')
                args.append(float(since))
            except (TypeError, ValueError):
                pass
        if until is not None:
            try:
                where.append('date <= ?')
                args.append(float(until))
            except (TypeError, ValueError):
                pass
        if reply_to is not None:
            try:
                where.append('reply_to = ?')
                args.append(int(reply_to))
            except (TypeError, ValueError):
                pass
        if media is not None and str(media) != '':
            mv = str(media)
            if mv == 'any':
                where.append("json_extract(record, '$.media') IS NOT NULL")
            else:
                where.append("json_extract(record, '$.media') = ?")
                args.append(mv)
        if before_id is not None:
            try:
                where.append('id < ?')
                args.append(int(before_id))
            except (TypeError, ValueError):
                pass
        return where, args

    def search(self, query=None, chat=None, author=None, since=None,
               until=None, limit=50, reply_to=None, media=None,
               before_id=None, regex=False):
        """Поиск по истории: query — подстрока в record (регистр не
        важен, кириллица через casefold); chat/author — фильтры
        (author — имя автора или ID); since/until — unix-время
        (date >= since, date <= until); limit — потолок выдачи
        (1..SEARCH_LIMIT_CAP, newest first); reply_to — номер
        сообщения, на который был ответ (колонка, решение
        владельца 2026-12-20); media — тип медиа в record ('any' —
        любое); before_id — курсор пагинации (id < before_id);
        regex — query как регулярное выражение (регистр не важен,
        сопоставление по значимым полям record).
        Возврат: список кортежей (date, chat_id, message_id, author,
        deleted_at, record, id) — record строкой JSON (парсит
        вызывающий), id — внутренний (курсор для before_id;
        раскрывается в квитанции CLI и футере тула). Пусто — файла/
        таблицы нет или совпадений нет. Ошибка — warning: пустой
        список (конвейер жив); битый regex-паттерн — re.error наружу,
        таймаут regex-поиска — RegexTimeout (честные ошибки, не
        пустая выдача)."""
        if not self._path or not os.path.exists(self._path):
            return []
        try:
            limit = int(limit or 50)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, SEARCH_LIMIT_CAP))
        if regex and query:
            # Битый паттерн — re.error наружу (честная ошибка, а не
            # пустая выдача); до try, чтобы sqlite3 не обёрнул её в
            # sqlite3.Error (UDF-исключения оборачиваются)
            _regex_compile(str(query))
        where, args = self._search_where(query, chat, author, since,
                                         until, reply_to=reply_to,
                                         media=media, before_id=before_id,
                                         regex=regex)
        sql = ('SELECT date, chat_id, message_id, author, deleted_at, '
               'record, id FROM chat_history')
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY id DESC LIMIT ?'
        args.append(limit)

        def _rows():
            try:
                conn = self._connect()
                try:
                    conn.create_function('nolower', 1, _casefold)
                    if regex:
                        conn.create_function('regex_match', 2,
                                             _regex_match)
                    return conn.execute(sql, args).fetchall()
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as e:
                _log.warning('chat_history: поиск не удался: %s', e)
                return []

        if regex and query:
            # ReDoS-страховка: таймаут — RegexTimeout наружу (честная
            # ошибка, а не пустая выдача)
            return _regex_guarded(_rows)
        return _rows()

    def count(self, query=None, chat=None, author=None, since=None,
              until=None, reply_to=None, media=None, before_id=None,
              regex=False):
        """Всего записей, подходящих под фильтры (total квитанции
        CLI/диагностики): тот же WHERE, что у search. Файла/
        таблицы нет — 0; ошибка — warning: 0 (конвейер жив);
        таймаут regex-поиска — RegexTimeout наружу."""
        if not self._path or not os.path.exists(self._path):
            return 0
        if regex and query:
            _regex_compile(str(query))   # битый паттерн — re.error
        where, args = self._search_where(query, chat, author, since,
                                         until, reply_to=reply_to,
                                         media=media, before_id=before_id,
                                         regex=regex)
        sql = 'SELECT COUNT(*) FROM chat_history'
        if where:
            sql += ' WHERE ' + ' AND '.join(where)

        def _total():
            try:
                conn = self._connect()
                try:
                    conn.create_function('nolower', 1, _casefold)
                    if regex:
                        conn.create_function('regex_match', 2,
                                             _regex_match)
                    return conn.execute(sql, args).fetchone()[0]
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as e:
                _log.warning('chat_history: счётчик не сработал: %s', e)
                return 0

        if regex and query:
            # ReDoS-страховка: таймаут — RegexTimeout наружу
            return _regex_guarded(_total)
        return _total()

    def stats(self, group_by='author', chat=None, since=None,
              until=None, limit=50):
        """Агрегаты истории (тулз chat_stats / agent chat-stats):
        GROUP BY автор или день (+фильтры chat/since/until). На
        группу: count — записей, chars — символов текста (голосовые
        — по транскрипту), words — слов (разделение по пробелам).
        Возврат: список dict {key, count, chars, words} — автор: по
        убыванию count, день: по возрастанию даты; limit — потолок
        числа групп. Файла/таблицы нет — []; ошибка — warning: []
        (конвейер жив)."""
        if not self._path or not os.path.exists(self._path):
            return []
        try:
            limit = max(1, int(limit))
        except (TypeError, ValueError):
            limit = 50
        where, args = [], []
        if chat is not None and str(chat) != '':
            where.append('chat_id = ?')
            args.append(str(chat))
        if since is not None:
            try:
                where.append('date >= ?')
                args.append(float(since))
            except (TypeError, ValueError):
                pass
        if until is not None:
            try:
                where.append('date <= ?')
                args.append(float(until))
            except (TypeError, ValueError):
                pass
        # Текст: text, иначе транскрипт голосовых (NULLIF — пустая
        # строка → NULL, иначе COALESCE не дошёл бы до транскрипта);
        # reply_text НЕ считаем (это цитата чужого сообщения)
        sql = ("SELECT author_id, author, date, "
               "COALESCE(NULLIF(json_extract(record, '$.text'), ''), "
               "json_extract(record, '$.transcript'), '') AS text "
               "FROM chat_history")
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        try:
            conn = self._connect()
            try:
                rows = conn.execute(sql, args).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('chat_history: агрегаты не сработали: %s', e)
            return []
        by_day = str(group_by) == 'day'
        groups = {}
        for aid, auth, date, text in rows:
            text = text or ''
            if by_day:
                try:
                    ts = float(date)
                    key = (time.strftime('%Y-%m-%d',
                                         time.localtime(ts))
                           if ts > 0 else '—')
                except (TypeError, ValueError, OverflowError):
                    key = '—'
            else:
                key = (auth or (str(aid) if aid is not None else None)
                       or '?')
            g = groups.setdefault(key, {'count': 0, 'chars': 0,
                                        'words': 0})
            g['count'] += 1
            g['chars'] += len(text)
            g['words'] += len(text.split())
        items = [dict(key=k, **v) for k, v in groups.items()]
        if by_day:
            items.sort(key=lambda x: str(x['key']))
        else:
            items.sort(key=lambda x: (-x['count'], str(x['key'])))
        return items[:limit]

    # ---- схема -----------------------------------------------------------------

    def _connect(self):
        """Соединение + схема + индексы + миграции; свежий файл —
        сразу с приватными правами (как конфиг: best effort).
        deleted_at — метка удаления (фаза 2: хук op_delete);
        физическое удаление записей не выполняется (решение
        владельца 2026-12-19)."""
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
            'deleted_at REAL, '
            'reply_to INTEGER)')
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_ch_chat '
            'ON chat_history (chat_id, id)')
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_ch_mid '
            'ON chat_history (chat_id, message_id)')
        self._migrate_reply_to(conn)
        if fresh:
            try:
                security.create_private_dir(os.path.dirname(self._path))
                security.harden_file(self._path)
            except OSError:
                pass        # защита best effort: запись не роняем
        return conn

    def _migrate_reply_to(self, conn):
        """Миграция reply_to-колонки (решение владельца 2026-12-20):
        номер сообщения, на которое был ответ, поднимается из record
        JSON в отдельный столбец — фильтр «ответы на #N» без
        json_extract по каждой записи. ALTER TABLE ADD COLUMN (NULL
        по умолчанию — существующие строки не тронуты) + разовый
        backfill из record JSON. Ошибка (нет json_extract и т.п.) —
        warning: фильтр по reply_to видит только новые записи
        (конвейер жив). Индекс не нужен: БД личная, малая."""
        try:
            cols = [r[1] for r in conn.execute(
                'PRAGMA table_info(chat_history)').fetchall()]
            if 'reply_to' in cols:
                return
            conn.execute('ALTER TABLE chat_history '
                         'ADD COLUMN reply_to INTEGER')
            try:
                conn.execute(
                    "UPDATE chat_history SET reply_to = "
                    "CAST(json_extract(record, '$.reply_to') "
                    'AS INTEGER) WHERE reply_to IS NULL')
            except sqlite3.OperationalError as e:
                _log.warning('chat_history: backfill reply_to не '
                             'сделан (%s) — фильтр по reply_to видит '
                             'только новые записи', e)
            conn.commit()
            _log.info('chat_history: миграция reply_to-колонки '
                      'выполнена (ALTER + backfill)')
        except sqlite3.Error as e:
            _log.warning('chat_history: миграция reply_to не удалась: '
                         '%s', e)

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

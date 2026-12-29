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
  физически не удаляем (решение 5). Хуки метки: op_delete (фаза 2 —
  удаления самого бота) и события аккаунт-клиента ('message_deleted'
  → дренаж _drain_deletions, п174 2026-12-30 — удаления владельца
  с телефона и третьих лиц; в bot-режиме Bot API событий об
  удалениях чужих сообщений не даёт — сверено с чейнджлогом
  core.telegram.org, источник внешних удалений — аккаунт-клиент).
  Выдача тулзов чтения истории: флаг deleted=True/False на каждой
  записи (п174, решение владельца 2026-12-30).

Ошибки персистентности/чистки — warning в logs.jsonl: демон жив
(паттерн SessionStore)."""

import json
import os
import re
import sqlite3
import threading
import time

# Дерево разбора для предрегуляной отсечки сложных regex-паттернов
# (ReDoS, решение владельца 2026-12-21): re._parser/re._constants —
# приватные с 3.11, фолбэк — публичные модули (sre_parse/
# sre_constants).
try:
    from re import _constants as _re_constants
    from re import _parser as _re_parser
except ImportError:
    import sre_constants as _re_constants  # pylint: disable=deprecated-module
    import sre_parse as _re_parser  # pylint: disable=deprecated-module

from . import security
from .logging_setup import get_logger
from .sqlite_util import CleanupMixin, commit_vacuum, run_cleanup

_log = get_logger()

# Интервал чистки — в sqlite_util (CleanupMixin)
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
# Первая линия (решение владельца 2026-12-21): предрегуляная
# отсечка сложных паттернов до запуска матча (_check_complexity)
# — для канонических форм ReDoS поток и ожидание не нужны вовсе.
REGEX_TIMEOUT_SEC = 10.0


class RegexTimeout(RuntimeError):
    """Таймаут regex-поиска (ReDoS-страховка): честная ошибка, а не
    пустой результат — вызывающий (опы) превращает её в ясный
    отказ с объяснением для модели."""


class RegexTooComplex(RuntimeError):
    """Паттерн отклонён до запуска матча (предрегуляная отсечка
    _check_complexity, решение владельца 2026-12-21): вложенные
    кванторы или пересекающиеся альтернативы — катстрофический
    бэктрекинг гарантирован. Честная ошибка, а не пустой результат
    (вызывающий превращает в CommandError); вторая линия —
    _regex_guarded."""


def _regex_guarded(fn):
    """Выполнить fn в daemon-потоке с таймаутом REGEX_TIMEOUT_SEC
    (страховка от катстрофического бэктрекинга в UDF regex_match).
    Таймаут — RegexTimeout наружу; исключение fn — наружу; результат
    fn — наружу. Поток после таймаута не убивается (потоки Python
    неубиваемы) — дочитает паттерн и умрёт сам.
    Вторая линия: первая — предрегуляная отсечка (_check_complexity,
    решение владельца 2026-12-21) — канонические формы ReDoS
    отклоняются до запуска матча. Таймаут guard'а для чистого
    C-матча (sre держит GIL на всю длину) — best effort: join
    возвращается после завершения матча (замеры: таймаут 0.3 с
    против ~30-с матча — RegexTimeout на 30.14-й секунде),
    is_alive() борется с завершением потока — флейк теста «ReDoS:
    op_chat_history» был именно этой гонкой."""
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


def _check_complexity(pattern):
    """Предрегуляная отсечка катстрофического бэктрекинга (решение
    владельца 2026-12-21): опасный паттерн отклоняется по дереву
    разбора ДО запуска матча — без потока, без ожидания, без гонки.
    Отклоняются:
    - квантор внутри квантора ((a+)+, (a+)?, (a+|b)+ — любой repeat
      в теле repeat) — каноническая форма ReDoS;
    - квантор над BRANCH, где литеральная префиксная последовательность
      одной ветки — префикс другой или равна ей ((ab|a)+, (a|a)+) —
      неоднозначный разбор экспоненциален.
    Эвристика: анализ неоднозначности в общем случае неразрешим —
    пропущенные экзотические формы ловит _regex_guarded (вторая
    линия); ложные срабатывания возможны ((a+)? тоже отсекается) —
    приемлемо для поиска по чату."""
    try:
        items = _re_parser.parse(pattern)
    except Exception:
        return          # битый паттерн — re.error от _regex_compile
    _scan_complexity(items, False)


def _node_list(x):
    """x → список узлов дерева разбора (список или SubPattern —
    итерируемы в 3.12 re._parser); иначе None (int/str/None — не
    последовательность узлов)."""
    if x is None or isinstance(x, (int, str, bytes, float)):
        return None
    if isinstance(x, (list, tuple)):
        return list(x)
    try:
        return list(x)
    except TypeError:
        return None


def _scan_repeat_node(av, in_repeat):
    """Узел квантора (MAX_REPEAT/MIN_REPEAT): квантор внутри квантора —
    RegexTooComplex; тело — в рекурсию (перенос дословный из
    _scan_complexity)."""
    if in_repeat:
        raise RegexTooComplex(
            'regex: слишком сложный паттерн — квантор внутри '
            'квантора')
    body = av[2] if isinstance(av, tuple) and len(av) > 2 else None
    nl = _node_list(body)
    if nl is not None:
        _scan_complexity(nl, True)


def _scan_branch_node(av, in_repeat):
    """Узел BRANCH: пересекающиеся альтернативы под квантором —
    RegexTooComplex; ветки — в рекурсию (перенос из _scan_complexity)."""
    branches = (av[1]
                if isinstance(av, tuple) and len(av) > 1
                else None)
    bl = _node_list(branches)
    if in_repeat and _branches_overlap(bl):
        raise RegexTooComplex(
            'regex: слишком сложный паттерн — пересекающиеся '
            'альтернативы под квантором')
    if bl is not None:
        for branch in bl:
            nl = _node_list(branch)
            if nl is not None:
                _scan_complexity(nl, in_repeat)


def _scan_tuple_node(av, in_repeat):
    """Узел-подпаттерн (SUBPATTERN/ASSERT): тело — последний
    итерируемый элемент в av (элементы метаданных — не узлы: числа
    enum/int); рекурсия (перенос из _scan_complexity)."""
    for el in reversed(av):
        nl = _node_list(el)
        if nl is not None:
            _scan_complexity(nl, in_repeat)
            break


def _scan_complexity(items, in_repeat):
    """Обход дерева разбора: вложенные кванторы и пересекающиеся
    альтернативы под квантором. Структура узлов (re._parser 3.12):
    пара (op, av); тела-подпаттерны внутри av (MAX_REPEAT:
    (min, max, тело), SUBPATTERN: (группа, флаги..., тело),
    BRANCH: (None, [ветки]), IN: последовательность элементов);
    тело — список или SubPattern (итерируем)."""
    for it in items:
        op = it[0]
        av = it[1] if len(it) > 1 else None
        if op in (_re_constants.MAX_REPEAT, _re_constants.MIN_REPEAT):  # pylint: disable=no-member
            _scan_repeat_node(av, in_repeat)
        elif op == _re_constants.BRANCH:  # pylint: disable=no-member
            _scan_branch_node(av, in_repeat)
        elif isinstance(av, tuple):
            _scan_tuple_node(av, in_repeat)
        else:
            nl = _node_list(av)   # IN и подобные — последовательность
            if nl is not None:
                _scan_complexity(nl, in_repeat)


def _leading_literals(items):
    """Коды LITERAL в начале последовательности узлов (до первого
    не-литерального элемента)."""
    seq = []
    for it in items:
        if it[0] == _re_constants.LITERAL:  # pylint: disable=no-member
            seq.append(it[1])
        else:
            break
    return seq


def _branches_overlap(branches):
    """Две и более ветки BRANCH под квантором, разбор которых
    неоднозначен (экспоненциален):
    - пустая ветка (ε — парсер выносит общий префикс за скобки:
      (a|aa)+ → a(a|)+, (ab|a)+ → a(b|)+): ε — префикс любой
      ветки, одни и те же символы распадаются на итерации
      по-разному ((a|a)+ → 2^n разборов);
    - литеральная префиксная последовательность одной ветки —
      префикс другой или равна ей ((ab|a)+ до факторизации).
    Ветки с не-литеральным началом ([a-z], классы) —
    консервативно: данных о пересечении нет, разрешены (пропуск
    экзотики ловит _regex_guarded)."""
    seqs = []
    for br in branches or []:
        nl = _node_list(br)
        if not nl:
            seqs.append(None)       # пустая ветка (ε)
        else:
            seqs.append(_leading_literals(nl))
    for i, a in enumerate(seqs):
        for b in seqs[i + 1:]:
            if a is None or b is None:
                return True         # ε-ветка — неоднозначность
            if not a or not b:
                continue            # не-литеральное начало — нет данных
            shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
            if longer[:len(shorter)] == shorter:
                return True
    return False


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


def to_int(v):
    """Значение → целое; None/мусор — None. Общий между модулями:
    _reply_to_col (поля записей) и аргументы chat_history (agentd_ops)."""
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _reply_to_col(d):
    """reply_to записи → значение колонки (целое; нет/мусор — None).
    Колонка — решение владельца 2026-12-20 (миграция из record
    JSON); в самой записи поле остаётся как было (полный аудит)."""
    return to_int((d or {}).get('reply_to'))


def _append_cast_filter(where, args, value, clause, cast):
    """Фильтр с безопасным приведением типа: value is None или мусор
    (TypeError/ValueError) — тихий игнор (ясный отказ — на
    вызывающем). Общий для _search_where и stats (перенос дословный)."""
    if value is None:
        return
    try:
        where.append(clause)
        args.append(cast(value))
    except (TypeError, ValueError):
        pass


def _stats_sql(chat, since, until):
    """SQL агрегатов + аргументы: фильтр чата и since/until (приведение
    к float — _append_cast_filter). Перенос дословный из stats
    (п156 R0914)."""
    where, args = [], []
    if chat is not None and str(chat) != '':
        where.append('chat_id = ?')
        args.append(str(chat))
    _append_cast_filter(where, args, since, 'date >= ?', float)
    _append_cast_filter(where, args, until, 'date <= ?', float)
    # Текст: text, иначе транскрипт голосовых (NULLIF — пустая
    # строка → NULL, иначе COALESCE не дошёл бы до транскрипта);
    # reply_text НЕ считаем (это цитата чужого сообщения)
    sql = ("SELECT author_id, author, date, "
           "COALESCE(NULLIF(json_extract(record, '$.text'), ''), "
           "json_extract(record, '$.transcript'), '') AS text "
           "FROM chat_history")
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    return sql, args


def _stats_aggregate(rows, by_day):
    """Агрегаты по ключу группы: count/chars/words на группу; день —
    дата → %Y-%m-%d (битая дата — '—'), автор — автор (ID, '?' если
    нет). Перенос дословный из stats (п156 R0914)."""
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
    return [{'key': k, **v} for k, v in groups.items()]


class SearchFilter:
    """Критерии поиска search/count (п155 R0917): что искать (query —
    подстрока в record, регистр не важен, кириллица через casefold),
    где (chat), кем (author — имя автора ИЛИ author_id, регистр не
    важен), когда (since/until — unix-время). Группировка
    аргументов search/count/_search_where в один объект; regex-режим
    и доп. фильтры (reply_to/media), курсор пагинации (before_id) —
    SearchExtra (второй объект пары)."""

    def __init__(self, query=None, chat=None, author=None, since=None,
                 until=None):
        self.query = query
        self.chat = chat
        self.author = author
        self.since = since
        self.until = until


class SearchExtra:
    """Дополнительные параметры поиска search/count (п155 R0917):
    regex — query интерпретировать как регулярное выражение (регистр
    не важен, сопоставление по значимым полям record); reply_to —
    номер сообщения, на который был ответ (колонка, решение
    владельца 2026-12-20); media — тип медиа в record JSON ('any' —
    любое медиа); before_id — курсор пагинации (id < before_id,
    внутренний id таблицы, ORDER BY id DESC). Второй объект пары
    (критерии — SearchFilter)."""

    def __init__(self, reply_to=None, media=None, before_id=None,
                 regex=False):
        self.reply_to = reply_to
        self.media = media
        self.before_id = before_id
        self.regex = regex


class ChatHistoryStore(CleanupMixin):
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

    def has(self, chat_id, message_id):
        """Есть ли в истории запись (чат, сообщение) — индексная
        проверка (idx_ch_mid: chat_id, message_id). Нужна дренажу
        user-очереди (решение владельца 2026-12-22): исходящие,
        отправленные самим демоном, уже записаны путём отправки
        (_chathistory_record_out) — зеркальная запись того же
        сообщения была бы дублем. Ошибка/мусор — False: пробуем
        записать (потеря записи хуже дубля; дубль-строки правок и
        так легальны). Режим ОЗУ (path=None) — False (record no-op).
        """
        if not self._path or chat_id is None or message_id is None:
            return False
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    'SELECT 1 FROM chat_history WHERE chat_id = ? '
                    'AND message_id = ? LIMIT 1',
                    (str(chat_id), int(message_id))).fetchone()
                return row is not None
            finally:
                conn.close()
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return False

    def sides(self, chat_id):
        """(bot_side, mirror_side): есть ли в истории записи двух
        видов — бот-вида (без маркера account) и зеркальные
        user-чата (account='user'). Нужно маршрутизации отправки
        (решение владельца 2026-12-28, п165): чат бота с человеком
        vs чат владельца с кем-либо. Ошибка/режим ОЗУ —
        (False, False): демон скажет «не знаю» честно."""
        if not self._path or chat_id is None:
            return (False, False)
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    'SELECT MAX(CASE WHEN json_extract(record, '
                    '\'$.account\') IS NULL THEN 1 ELSE 0 END), '
                    'MAX(CASE WHEN json_extract(record, '
                    '\'$.account\') = \'user\' THEN 1 ELSE 0 END) '
                    'FROM chat_history WHERE chat_id = ?',
                    (str(chat_id),)).fetchone()
            finally:
                conn.close()
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return (False, False)
        if not row:
            return (False, False)
        return (bool(row[0]), bool(row[1]))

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

    def _search_where(self, filt, extra):
        """WHERE + аргументы для search и count — единая семантика
        фильтров (SearchFilter: query/chat/author/since/until;
        SearchExtra: reply_to/media/before_id/regex). author — имя
        автора ИЛИ author_id (решение владельца 2026-12-20; имя —
        регистр не важен). Мусор since/until/reply_to/before_id —
        тихий игнор (ясный отказ — на вызывающем). reply_to —
        колонка (решение владельца 2026-12-20); media — тип в
        record JSON ('any' — любое медиа); before_id — курсор
        пагинации: id < before_id (внутренний id таблицы, ORDER BY
        id DESC); regex — query интерпретировать как регулярное
        выражение (UDF regex_match, регистр не важен), иначе
        подстрока LIKE."""
        where = []
        args = []
        if filt.query:
            q = str(filt.query)
            if q:
                if extra.regex:
                    where.append('regex_match(record, ?)')
                else:
                    where.append("nolower(record) LIKE '%' || nolower(?) || '%'")
                args.append(q)
        if filt.chat is not None and str(filt.chat) != '':
            where.append('chat_id = ?')
            args.append(str(filt.chat))
        if filt.author is not None and str(filt.author).strip() != '':
            v = str(filt.author).strip()
            where.append('(nolower(author) = nolower(?) OR author_id = ?)')
            args.extend([v, v])
        _append_cast_filter(where, args, filt.since, 'date >= ?', float)
        _append_cast_filter(where, args, filt.until, 'date <= ?', float)
        _append_cast_filter(where, args, extra.reply_to, 'reply_to = ?', int)
        if extra.media is not None and str(extra.media) != '':
            mv = str(extra.media)
            if mv == 'any':
                where.append("json_extract(record, '$.media') IS NOT NULL")
            else:
                where.append("json_extract(record, '$.media') = ?")
                args.append(mv)
        _append_cast_filter(where, args, extra.before_id, 'id < ?', int)
        return where, args

    def search(self, filt, extra=None, limit=50):
        """Поиск по истории: filt — критерии SearchFilter (что искать:
        query — подстрока в record, регистр не важен, кириллица
        через casefold; где: chat; кем: author — имя автора или ID;
        когда: since/until — unix-время, date >= since, date <=
        until), extra — доп. параметры SearchExtra (regex-режим,
        фильтры reply_to/media, курсор before_id), limit — потолок
        выдачи (1..SEARCH_LIMIT_CAP, newest first).
        Возврат: список кортежей (date, chat_id, message_id, author,
        deleted_at, record, id) — record строкой JSON (парсит
        вызывающий), id — внутренний (курсор для before_id;
        раскрывается в квитанции CLI и футере тула). Пусто — файла/
        таблицы нет или совпадений нет. Ошибка — warning: пустой
        список (конвейер жив); битый regex-паттерн — re.error наружу,
        сложный паттерн — RegexTooComplex (предрегуляная отсечка до
        запуска матча), таймаут regex-поиска — RegexTimeout (честные
        ошибки, не пустая выдача)."""
        if not self._path or not os.path.exists(self._path):
            return []
        try:
            limit = int(limit or 50)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, SEARCH_LIMIT_CAP))
        if extra is None:
            extra = SearchExtra()
        if extra.regex and filt.query:
            # Битый паттерн — re.error наружу (честная ошибка, а не
            # пустая выдача); до try, чтобы sqlite3 не обёрнул её в
            # sqlite3.Error (UDF-исключения оборачиваются)
            _regex_compile(str(filt.query))
            # Предрегуляная отсечка сложного паттерна (решение
            # владельца 2026-12-21): отказ до запуска матча —
            # синхронно, без потока и ожидания
            _check_complexity(str(filt.query))
        where, args = self._search_where(filt, extra)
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
                    if extra.regex:
                        conn.create_function('regex_match', 2,
                                             _regex_match)
                    return conn.execute(sql, args).fetchall()
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as e:
                _log.warning('chat_history: поиск не удался: %s', e)
                return []

        if extra.regex and filt.query:
            # ReDoS-страховка: таймаут — RegexTimeout наружу (честная
            # ошибка, а не пустая выдача)
            return _regex_guarded(_rows)
        return _rows()

    def count(self, filt, extra=None):
        """Всего записей, подходящих под фильтры (total квитанции
        CLI/диагностики): тот же WHERE, что у search (критерии
        SearchFilter + доп. параметры SearchExtra). Файла/таблицы нет —
        0; ошибка — warning: 0 (конвейер жив); сложный паттерн —
        RegexTooComplex наружу, таймаут regex-поиска — RegexTimeout
        наружу."""
        if not self._path or not os.path.exists(self._path):
            return 0
        if extra is None:
            extra = SearchExtra()
        if extra.regex and filt.query:
            _regex_compile(str(filt.query))   # битый паттерн — re.error
            _check_complexity(str(filt.query))   # сложный — RegexTooComplex
        where, args = self._search_where(filt, extra)
        sql = 'SELECT COUNT(*) FROM chat_history'
        if where:
            sql += ' WHERE ' + ' AND '.join(where)

        def _total():
            try:
                conn = self._connect()
                try:
                    conn.create_function('nolower', 1, _casefold)
                    if extra.regex:
                        conn.create_function('regex_match', 2,
                                             _regex_match)
                    return conn.execute(sql, args).fetchone()[0]
                finally:
                    conn.close()
            except (sqlite3.Error, OSError) as e:
                _log.warning('chat_history: счётчик не сработал: %s', e)
                return 0

        if extra.regex and filt.query:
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
        # SQL+аргументы — _stats_sql; выборка строк — _stats_fetch;
        # агрегация — _stats_aggregate (перенос дословный, п156 R0914)
        sql, args = _stats_sql(chat, since, until)
        rows = self._stats_fetch(sql, args)
        if rows is None:
            return []
        by_day = str(group_by) == 'day'
        items = _stats_aggregate(rows, by_day)
        if by_day:
            items.sort(key=lambda x: str(x['key']))
        else:
            items.sort(key=lambda x: (-x['count'], str(x['key'])))
        return items[:limit]

    def _stats_fetch(self, sql, args):
        """Выборка строк агрегатов; ошибка — warning, None (конвейер
        жив). Перенос дословный из stats (п156 R0914)."""
        try:
            conn = self._connect()
            try:
                return conn.execute(sql, args).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            _log.warning('chat_history: агрегаты не сработали: %s', e)
            return None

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
        security.harden_new_db(self._path, fresh)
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

    def _cleanup(self):
        """Срезка под потолок (самые старые записи первыми) + VACUUM."""
        deleted = run_cleanup(
            _log, 'chat_history: чистка не удалась: %s',
            self._connect, self._purge)
        if deleted:
            _log.info('chat_history: удалено старых записей: %d (%s)',
                      deleted, self._path)

    def _purge(self, conn):
        """Тело чистки: срезка под потолок + VACUUM; возврат — число
        удалённых записей."""
        deleted = (self._trim_to_limit(conn)
                   if self._max_bytes > 0 else 0)
        commit_vacuum(conn, deleted)
        return deleted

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

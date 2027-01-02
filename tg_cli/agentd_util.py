"""Константы и чистые хелперы демона (вынесено из
agentd.py 2026-12-22, разгрузка файла — решение владельца; принцип
п82.1: перенос дословный, поведение не менялось).

Состояние демона здесь НЕ живёт: только константы (кольца, потолки,
окна, метки) и функции без self (формат, нормализация, распознавание
голоса, метки ошибок Telegram, общий guard демона —
_harness_offer_common, п152 батч 3). Реэкспорт из agentd.py сохранён:
agentd.X работает как прежде."""

import json
import logging
import os
import tempfile

from . import scheduler as scheduler_mod

_log = logging.getLogger('tg_cli.agentd_util')

# Кольцо СЫРЫХ апдейтов для диагностики (agent tail): что Telegram
# прислал на самом деле — до фильтров демона (белый список, баны).
# Видно, почему сообщение не дошло: незнакомец, бан, чужой чат.
# п190: в кольце также синтетическое зеркало исходящих бота
# (update_id ≥ BOT_MIRROR_ID_BASE, маркер bot_send) — его отправки
# в getUpdates не приходят, без записи в кольце лента REPL их не видела.
RAW_RING = 100

# Кольцо USER-событий для REPL (п185.2): вторая копия очереди
# событий — наполняется хендлерами UserApi через events_tap (реальное
# время). Кольцо НЕ читает дренаж (он потребляет очередь в зеркало
# истории) — кольцо служит потоком REPL: updates/watch/chatting
# читают op user_events с long-pull. maxlen — прецедент RAW_RING
# (конвенция tail: отставший потребитель получает что есть + метка
# расхождения).
USER_EVENT_RING = 100

# Потолок серверного ожидания op user_events (long-pull, п185.2):
# сокет соединения — settimeout PER-I/O-операцию (agentd _handle_conn);
# чистое ожидание его не потребляет, но запас под потолок держим.
USER_EVENTS_MAX_WAIT = 25.0

# Потолок серверного ожидания op bot_events (long-pull, п185.5):
# симметрично user_events — чтение кольца сырых апдейтов (_Counters.
# raw_ring); Condition — общий буфер демона self.cond
# (= Condition(self.lock)); poller будит ждущих REPL после записи
# в кольцо (ложные пробуждения соседей безвредны: перепроверка
# предиката).
BOT_EVENTS_MAX_WAIT = 25.0

# База синтетических update_id зеркала исходящих бота (п190): Bot API
# не возвращает боту его собственные сообщения (getUpdates их не
# видит), поэтому демон сам дописывает свои отправки в raw_ring —
# иначе лента REPL в bot-режиме никогда не показала бы ответ бота.
# id синтетики — в отдельной области (10**15 + счётчик демона): не
# коллидируют с настоящими update_id (порядка 10**8) и монотонны;
# приёмник REPL курсор по синтетике НЕ двигает (иначе offset прыгнул
# бы в синтетическую область и входящие обрезались).
BOT_MIRROR_ID_BASE = 10 ** 15

# Индекс медиа-записей для agent download: ключ «chat:message_id» →
# file_id. Ограничен (вытеснение старых): индекс — служебный, а не
# хранилище; сам файл качается по требованию.
MEDIA_INDEX_CAP = 500

# Ограниченный дренаж voice-воркера при остановке (п214, решение
# владельца 2027-01-02): стоп не убивает распознавание в полёте —
# воркер дорабатывает текущий предмет в пределах таймаута (хвост
# цел: история/inbox/очередь харнеса/квитанция п129). Живой кейс
# 2027-01-02: голосовое получено, offset ушёл дальше него, воркер
# застрял на разборе — перезапуск убил процесс посреди предмета:
# ни записи, ни хода, ни квитанции, ни строки в журнале. Не
# уложился в таймаут — честный warning (in-flight + остаток
# очереди); offset голосового удержан (_persist_offset) —
# повторная доставка на рестарте. Потолок выбран так: короткие
# клипы (модель уже в кэше) укладываются с запасом; длинный разбор
# на CPU может не уложиться — тогда голосовое переживёт рестарт
# повторной доставкой, а не потерей молча.
VOICE_DRAIN_TIMEOUT_SEC = 60

# Журнал исходящих (п43): кольцо в ОЗУ — диагностика доставки (инцидент
# с планировщиком: модель не могла подтвердить, что сообщение доехало
# в чат). Старые записи вытесняются; текст усечён — журнал для
# опознания сообщений, а не хранилище.
SENT_LOG_CAP = 500
SENT_TEXT_CAP = 200
# origin — путь отправки: значение записи журнала и фильтр op_sent
# (неизвестный origin — ошибка с перечнем допустимых)
SENT_ORIGINS = frozenset({'send', 'media', 'answer', 'schedule',
                          'queue', 'edit', 'forward', 'poll',
                          'postponed'})

# Потолок диалогов аккаунта в туле chats (защита от тяжёлой выдачи:
# модель просит список, а не всю историю аккаунта)
CHATS_DIALOGS_CAP = 50

# Параметры поиска chats (п164, требование владельца 2026-12-28):
# type — фильтр по типу чата (типы get_dialogs; объекты бот-стора
# без типа при активном фильтре отсеиваются); sort — сортировка
# выдачи (title — по имени, по умолчанию; unread — сначала
# непрочитанные; id — по chat_id). Неизвестное значение — ошибка
# с перечнем допустимых (конвенция op_sent origin)
CHATS_TYPES = ('private', 'group', 'supergroup', 'channel')
CHATS_SORTS = ('title', 'unread', 'id')
# п170 (решение владельца 2026-12-30): заголовок self-peer-диалога
# («Избранное» / Saved Messages) в туле chats. Отдельного имени у
# этого диалога в Telegram нет — self-peer (peer == id владельца)
# приходит в диалогах с именем владельца; демон подставляет явный
# ярлык, чтобы бот находил чат по имени. п171: вместе с заголовком
# подставляется синтетический chat_id SAVED_MESSAGES_CHAT_ID
# (user_api_base) — id self-peer совпадает с id личного чата бота
# с владельцем, слияние записей давало боту путаницу.
CHATS_SAVED_TITLE = 'Favourites (Saved Messages)'

# Адресная книга аккаунта — тул contacts (срез «контакты», решение
# владельца 2026-12-20): гибрид — кеш в демоне с TTL + fresh=true
# (живой вызов Telegram); поиск по релевантности (_rank_contacts).
CONTACTS_CACHE_TTL = 600.0        # возраст кеша, сек (10 минут)
CONTACTS_LIMIT_DEFAULT = 20       # потолок выдачи по умолчанию
CONTACTS_LIMIT_CAP = 200          # жёсткий потолок limit

# Список участников чата — тул chat_members (п166, решение владельца
# 2026-12-28): лимит — защита от тяжёлого перебора больших групп
# (Telethon get_participants пагинированный); потолок как у contacts
CHAT_MEMBERS_LIMIT_DEFAULT = 20   # участников по умолчанию
CHAT_MEMBERS_LIMIT_CAP = 200      # жёсткий потолок limit

# Отложенная отправка — тул postponed_send (п167, решение владельца
# 2026-12-28): guards времени. Минимум запаса — сервер Telegram
# отклоняет слишком близкое время (SCHEDULE_DATE_INVALID); потолок
# горизонта — лимит планировщика Telegram (~366 суток). Точные
# значения сверяются живьём.
POSTPONED_MIN_LEAD_SEC = 30       # минимальный запас времени, сек
POSTPONED_MAX_HORIZON_SEC = 366 * 86400   # потолок горизонта


def _contact_norm(value):
    """Нормализация для поиска по контактам: нижний регистр, схлоп
    пробелов (имена/username — строки)."""
    return ' '.join(str(value or '').lower().split())


def _contact_score(contact, tokens, q):
    """Балл одного контакта по токенам запроса (перенос дословный из
    _rank_contacts — принцип п82.1). Возврат (балл, полное имя): полное
    имя нужно для тай-брейка сортировки."""
    first = _contact_norm(contact.get('first_name'))
    last = _contact_norm(contact.get('last_name'))
    uname = _contact_norm(contact.get('username')).lstrip('@')
    full = f'{first} {last}'.strip()
    phone = ''.join(ch for ch in str(contact.get('phone') or '')
                    if ch.isdigit())
    cid = str(contact.get('id') or '')
    q_digits = ''.join(ch for ch in q if ch.isdigit())
    score = 0
    for token in tokens:
        best = 0
        if token in (full, uname):
            best = 100
        elif token in (first, last):
            best = 90
        elif first.startswith(token) or last.startswith(token) \
                or uname.startswith(token):
            best = 70
        elif token in first or token in last or token in uname:
            best = 50
        if len(token) >= 3 and phone and token in phone:
            best = max(best, 80)
        if cid and token == cid:
            best = max(best, 60)
        score += best
    if q in full:
        score += 100
    if len(q_digits) >= 4 and phone and q_digits == phone:
        score += 120
    return score, full


def _rank_contacts(contacts, query, limit):
    """Поиск по релевантности в адресной книге (срез «контакты»,
    решение владельца 2026-12-20). Детерминированный скоринг, только
    stdlib — воспроизводимость и тестируемость.

    На каждый токен запроса — лучший балл по полям контакта: полное
    имя или username совпал — 100; имя/фамилия совпал — 90; префикс
    — 70; подстрока — 50; телефон содержит токен (>=3 зн.) — 80; id
    совпал — 60. Балл контакта — сумма по токенам. Бонусы: весь
    запрос внутри полного имени — +100; цифры запроса равны телефону
    (>=4 зн.) — +120.

    Сортировка: балл по убыванию, затем более короткое полное имя,
    затем алфавит. Возврат: top-limit копий с полем score.
    """
    q = _contact_norm(query)
    if not q:
        return []
    tokens = q.split()
    scored = []
    for contact in contacts or []:
        score, full = _contact_score(contact, tokens, q)
        if score > 0:
            scored.append((score, full, contact))
    scored.sort(key=lambda e: (-e[0], len(e[1]), e[1]))
    out = []
    for score, _full, contact in scored[:max(1, int(limit or 0))]:
        item = dict(contact)
        item['score'] = score
        out.append(item)
    return out


# Пакетный режим (agent batch): потолок операций в пачке и белый
# список быстрых операций. Блокирующие (poll/wait/stop) и вложенный
# batch запрещены — пачка не должна вешать соединение.
BATCH_CAP = 50

# Ретрай ответа харнеса в чат при сетевом сбое Telegram: сколько попыток
# и пауза между ними (сек). Ответ модели — ценный результат, терять его
# из-за одного таймаута нельзя (инцидент 2026-12-18: WinError 10060).
HARNESS_SEND_RETRIES = 3
HARNESS_SEND_RETRY_DELAY = 5

# Пауза между частями длинного ответа (п158, решение владельца
# 2026-12-27, вариант A): лимит бота — ~1 сообщение/сек в чат; части
# дробления (TG_TEXT_CAP, п147) не должны приходить пачкой в одну
# секунду. Первая часть — сразу; пауза — перед каждой следующей.
# Не конфиг-ключ: микротемп доставки (прецедент HARNESS_SEND_* —
# константы кода); аккаунтный анти-flood (user throttle) не смешиваем.
ANSWER_CHUNK_PAUSE = 1.5

# Потолок длины текста sendMessage (Telegram Bot API): символов на
# сообщение (len() — кодовые точки; HTML-теги в подсчёт входят).
# Инцидент 2026-12-27 (п147): ответ модели 5434 символа — постоянное
# отклонение «message is too long», ретраи бессмысленны, ответ ушёл
# в очередь отложенной отправки и получил метку error — демон
# «онемел» на длинном ответе. Дробление длинного текста —
# _split_tg_text (agentd_harness.py).
TG_TEXT_CAP = 4096

# Dual-режим демона (USER_ASISTANCE.md §9, v1.48.116): подключение
# user-клиента при старте. Сбой соединения — повтор через
# USER_LOGIN_RETRY_SEC (лог — только смена состояния); 'awaiting_login'
# повтором не лечится — нужен логин через CLI при остановленном демоне.
USER_LOGIN_RETRY_SEC = 60.0
# Дренаж очереди user-апдейтов: live-апдейты user-чатов не зеркалируются
# (решение 5.1: тулзы читают по запросу); дренаж не даёт очереди расти
USER_UPDATES_DRAIN_SEC = 10.0

# Vision харнеса (п58, решение владельца 2026-12-19): картинка
# сообщения уходит модели частями OpenAI (image_url, data-URL
# base64). Потолок размера: data-URL раздувает payload примерно на
# 4/3, и payload повторяется каждый раунд инструментов; фото
# Telegram (сервер сжимает) в лимит обычно влезают. Форматы:
# media 'photo' (Telegram отдаёт JPEG) или документ с расширением
# из списка. Скачивание — в момент ответа (worker-поток), запись
# inbox остаётся лёгкой: base64 в аудит не пишем.
HARNESS_VISION_MAX_BYTES = 10 * 1024 * 1024
HARNESS_VISION_EXTS = frozenset({'.png', '.jpg', '.jpeg', '.webp', '.gif'})
HARNESS_VISION_MIME = {'.png': 'image/png', '.jpg': 'image/jpeg',
                       '.jpeg': 'image/jpeg', '.webp': 'image/webp',
                       '.gif': 'image/gif'}

# п64: окно объединения сообщений — жёсткие потолки ожидания (независимо
# от конфига harness.merge_window): непрерывный поток сообщений не
# задерживает ход вечно
HARNESS_MERGE_MAX = 10        # максимум сообщений в одном слитном ходе
HARNESS_MERGE_HARD_CAP = 5.0  # потолок ожидания окна, сек

# п97-фикс v1.48.180: поиск оригинала пересылки личного чата в зеркале
# (чат/номер Bot API и user-сессии в личках не совпадают — см.
# _resolve_forward_private_mirror). Окно даты — от forward_date (дата
# оригинала в записи; в живых тестах Δt=0 сек); потолок строк поиска —
# с запасом на окно (пересылки редки, окно узкое)
FORWARD_MIRROR_WINDOW_SEC = 2
FORWARD_MIRROR_SEARCH_LIMIT = 50

# Харнес: честный ответ в чат, когда модель недоступна (подробности —
# в logs.jsonl; в чат не светим детали провайдера)
HARNESS_ERROR_TEXT = ('Временно не могу ответить: модель недоступна. '
                      'Попробуйте позже.')

# Планировщик (п29): пометка сообщений планировщика в чате — админ и
# модель (через контекст ответа) видят, что сообщение инициировано
# планировщиком, а не человеком (решение владельца 2026-12-18)
SCHED_TEXT_MARK = '[по расписанию] '

# Планировщик (п54 v2): пометка события-задачи в сессии харнеса —
# модель видит, что инструкция инициирована планировщиком (план
# HARNESS.md «Версия 2 — задача для харнеса»)
SCHED_TASK_MARK = '[scheduled] Задача: '

# Отметка опоздания срабатывания (п55 ч.1 п.4, решение владельца
# 2026-12-21): если демон спал в момент when, событие просрочено —
# говорим об этом модели/админу. Порог 120 с: меньше — обычный jitter
# тика (long-polling ~2 с), помечать нечего.
def _sched_late_note(rec):
    late = rec.get('late_sec')
    if late is None or late < 120:
        return ''
    return f' (просрочено на {scheduler_mod.format_late(late)})'


# Задачи на подтверждение (п95, решение владельца 2026-12-22): единый
# механизм — worker-поток блокирует вызов инструмента и ждёт
# подтверждения владельца в чате бота (личка первого админа:
# уведомление с кнопками; конфиг-ключа нет — решение владельца:
# выводим по ID админа). Гейт — доставочные тулы: send, send_media,
# forward, send_later (решение владельца 2026-12-22 после живого
# теста отправки фото: send_later подтверждается при постановке в
# очередь, доставка потом по расписанию) и schedule (add) —
# постановка задания (решение владельца 2026-12-22: вызов add
# сам всегда подтверждается — освобождение «личка админа» на
# schedule не распространяется, живой кейс рестарта по расписанию);
# del/list — напрямую. Резолвит поток опроса
# (_confirm_resolve): текст /ok /cancel (точное совпадение) или
# нажатие кнопки (callback data). Жёсткий /stop задачу снимает
# (_confirm_cancel). Будущие тулы с подтверждением обслуживаются
# тем же механизмом.
CONFIRM_OK_DATA = 'confirm:ok'          # кнопка «✅ Ок»
CONFIRM_CANCEL_DATA = 'confirm:cancel'  # кнопка «❌ Отмена»
CONFIRM_PREFIX = 'confirm:'             # префикс данных кнопок
CONFIRM_PREVIEW_CHARS = 3000            # превью текста в уведомлении


BATCH_OPS = frozenset({
    'status', 'tail', 'download', 'search', 'send', 'send_later',
    'send_media', 'send_poll', 'poll_results', 'forward', 'skip',
    'typing', 'edit', 'delete', 'react', 'flag', 'allow_stranger',
    'strangers', 'chats', 'export_records', 'sent', 'pin', 'unpin',
    'pinned', 'history', 'stats'})


# Типы апдейтов, которые демон просит у Telegram явно: сообщения
# (и правки), посты каналов, нажатия кнопок и реакции. message_reaction
# Telegram отдаёт только при явном списке (Bot API 7.0+).
ALLOWED_UPDATES = ['message', 'edited_message', 'channel_post',
                   'callback_query', 'message_reaction']

# Поддержание «печатает…» в демоне (вариант Б, решение 2026-12-17): окно
# «взято в работу, но ещё не отвечено» (cursor прошёл сообщения после
# метки ответа) — индикатор продлевается каждые REFRESH секунд; потолок
# CAP страхует от вечного тления, если ответа не будет.
AGENT_TYPING_REFRESH = 4.0
AGENT_TYPING_CAP = 120.0
# Страховочный потолок harness-типинга (решение владельца 2026-12-18):
# жизнь индикатора = жизнь хода (событие done), потолок страхует только
# от аномального зависания (внутри у хода таймауты: HTTP-клиент LLM,
# инструменты 120-600 с). AGENT_TYPING_CAP=120 остаётся у окна inbox
# (внешний агент poll/wait).
HARNESS_TYPING_SAFETY_CAP = 3600.0
# agent ask (предложение п42, решение владельца 2026-12-18): прямой
# запрос к LLM харнеса через сокет. Границы таймаута как у agent wait;
# дефолт — простой ход укладывается, тяжёлому ходу (инструменты
# 120-600 с) может понадобиться побольше --timeout.
ASK_TIMEOUT_DEFAULT = 120.0
ASK_TIMEOUT_MAX = 3600.0
# Живая проба статуса модели для /status (п91, владелец 2026-12-22):
# GET {base_url}/models — стандартный метод OpenAI API (список
# моделей). Таймаут короткий — /status не должен вешать воркер;
# локальный endpoint отвечает миллисекунды.
STATUS_MODEL_PROBE_SEC = 3.0
# Состояния user-клиента — по-русски для чата /status (п91)
_USER_STATE_RU = {'connected': 'подключён', 'connecting': 'подключается',
                  'error': 'ошибка', 'awaiting_login': 'ожидает логина',
                  'disabled': 'выключен'}


def _fmt_uptime(sec):
    """Аптайм в секундах — по-человечески: «2д 3ч» / «5ч 12м» /
    «42м 7с» (п91: /status)."""
    sec = max(0, int(sec))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days:
        return f'{days}д {hours}ч'
    if hours:
        return f'{hours}ч {minutes}м'
    return f'{minutes}м {seconds}с'


def _fmt_1dec(x):
    """Один знак после запятой, нулевой хвост скрыт (п198, решение
    владельца 2026-12-30): 1.0 → '1', 1.4 → '1.4', 10.0 → '10'."""
    text = f'{x:.1f}'
    return text[:-2] if text.endswith('.0') else text


def _fmt_tokens(count):
    """Человекочитаемое число токенов для /status (п197/п198, решение
    владельца 2026-12-30): < 1000 — как есть; 1000–10000 — X.YK (один
    знак, нулевой хвост скрыт: 1000 → 1K); > 10000 — целое K
    (округление); ≥ 1000000 — ярус M зеркально K (1000000–10000000 —
    X.YM, > 10000000 — целое M). Примеры: 200 · 1400 → 1.4K ·
    1000000 → 1M · 1387121 → 1.4M · 256000 → 256K."""
    if count < 1000:
        return str(count)
    if count >= 1000000:
        if count > 10000000:
            return f'{count / 1000000:.0f}M'
        return _fmt_1dec(count / 1000000) + 'M'
    if count > 10000:
        return f'{count / 1000:.0f}K'
    return _fmt_1dec(count / 1000) + 'K'


def _msg_plural(count):
    """Форма слова «сообщение» для числа count (ru): 1 — «сообщение»,
    2-4 — «сообщения», 5+ — «сообщений» (заголовок пачки склеенных
    сообщений — решение владельца 2026-12-22)."""
    if count % 10 == 1 and count % 100 != 11:
        return 'сообщение'
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return 'сообщения'
    return 'сообщений'


# Устойчивость цикла демона: сбойный опрос не роняет сессию, а копит
# паузу (экспоненциальный backoff от BASE до CAP) и повторяет. Пауза
# дробится — остановка (agent stop) быстрая.
AGENT_BACKOFF_BASE = 1.0
AGENT_BACKOFF_CAP = 8.0


# Перезапуск без гонки (фаза 16): agent stop асинхронна — старый демон
# живёт ещё ~2 с (длинный get_updates + shutdown), и serve сразу после
# получает «сессия уже работает». Решение: оп restart спавнит дочку с
# флагом ожидания — дочка ждёт освобождения порта и поднимает serve;
# старый демон останавливается после дренажа очереди харнеса (модель
# успевает доехать ответом-подтверждением в чат).
# Потолки КООРДИНИРУЮТСЯ (п46): старый демон дренирует до
# self._run._drain_timeout (конфиг harness.restart_drain_timeout, дефолт
# RESTART_DRAIN_TIMEOUT), потом форс-стоп; дочка ждёт порт до
# дренаж + RESTART_PORT_MARGIN — она не должна сдаваться раньше, чем
# старый демон гарантированно мёртв. Рассогласование старых чисел
# (дочка 120 с, дренаж 150 с) давало окно 30 с, где дочка уже
# сдавалась и пробовала bind у живого демона — и никто не обслуживал.
# Значение флага RESTART_WAIT_ENV — секунды ожидания порта для дочки
# (старый вид флага '1' — тоже валидно: 1 с).
RESTART_WAIT_ENV = 'TG_CLI_RESTART_WAIT'

# Флаг TG_CLI_RESTART_REPORT (фича, решение владельца 2026-12-22):
# старый демон передаёт свой pid замене — новый демон после старта
# подаёт отчёт в чат бота («Демон перезапущен: pid X → pid Y,
# версия V»). Канал — окружение, не файл: живёт ровно столько,
# сколько процесс-получатель. Тот же паттерн, что RESTART_WAIT_ENV:
# дочка потребляет флаг (pop в _agent_serve) — не течёт в shell-дети.
RESTART_REPORT_ENV = 'TG_CLI_RESTART_REPORT'

# Флаг TG_CLI_RESTART_CONT (п104′, решение владельца 2026-12-25):
# рестарт с продолжением — оп restart (continue=True) кладёт в значение
# ключ целевой сессии (чат хода, откуда вызвали рестарт; без контекста
# хода — личка владельца). Новый демон после старта инжектит в очередь
# харнеса чата запись «Демон перезапущен (pid X → Y), продолжай работу»
# (прецедент SCHED_TASK_MARK) — модель просыпается и продолжает. Тот
# же паттерн ENV, что RESTART_REPORT_ENV: дочка потребляет флаг (pop в
# _agent_serve) — не течёт в shell-дети.
RESTART_CONT_ENV = 'TG_CLI_RESTART_CONT'

# Маркер записи продолжения (прецедент SCHED_TASK_MARK): видно в
# истории сессии, что запись служебная, не от владельца.
RESTART_CONT_MARK = '[перезапуск] '

# Потолок дренажа — больше дефолтного таймаута shell-инструмента (120 с,
# harness_tools): рестарт не должен форс-стопить ход посреди дефолтной
# команды (инцидент 2026-12-18: воркер висел на serve, дренаж 90 с
# истёк — ответ потерян). Конфиг harness.restart_drain_timeout
# перекрывает (дефолт HARNESS_DEFAULTS зеркалит это число).
# п50 ч.2 (решение владельца 2026-12-22): эффективный потолок на
# остановке — max(конфиг, SHELL_MAX_TIMEOUT 600 с): модель может
# поставить команде таймаут до 600 с, дренаж не должен быть меньше —
# иначе легитимная длинная команда форс-стопляется рестартом молча.
RESTART_DRAIN_TIMEOUT = 150.0
# Запас ожидания порта дочки поверх дренажа: shutdown старого демона
# после дренажа (закрытие сокета) — секунды; 30 с с headroom.
RESTART_PORT_MARGIN = 30.0
# Окно grace handshake перед стопом старого демона (п105, решение
# владельца 2026-12-24): замена может ещё стартовать (валидация/
# импорты) — смерть в окне считается вердиктом (старый демон
# продолжает работу), жива после grace — ждёт порт, стоп как
# раньше. Атрибут демона (_restart_handshake_grace) — тесты
# переопределяют.
RESTART_HANDSHAKE_GRACE = 10.0


# ---- хелперы отправки/правил и голос/видение ---------------------------

def _looks_like_caption_error(e):
    """«Текст не правится — это медиа»: нужен editMessageCaption.

    editMessageText на сообщение с подписью Telegram отвергает
    («there is no text in the message to edit», «message can't be
    edited», «message is not a text message») — такие сообщения
    правятся как подпись (caption).
    """
    text = str(getattr(e, 'description', None) or e).lower()
    return ('no text in the message' in text or "can't be edited" in text
            or 'cannot be edited' in text or 'not a text' in text)


def _bot_cannot(e):
    """True — бот ТОЧНО не может выполнить действие (оно не сделано):
    403 (forbidden: нет прав / бот не может начать беседу) или 400
    (запрос отклонён: чат не найден и т.п.). Сеть/таймаут/429 — False:
    состояние неизвестно, повтор с аккаунта рискует двойной отправкой
    (правила авто-маршрутизации — USER_ASISTANCE.md §5.2 rev, владелец
    2026-12-20: одни и те же тулзы, аккаунт выбирает демон)."""
    if getattr(e, 'is_timeout', False):
        return False
    return getattr(e, 'error_code', None) in (400, 403)


def _chat_not_found(e):
    """Ошибка отправки «chat not found» (Bot API 400): чат, вероятно,
    удалён или бот исключён (п102, решение владельца 2026-12-25:
    отдельная пометка в журнале — раньше видна была только сырая
    ошибка API)."""
    return 'chat not found' in str(e).lower()


def _agent_voice_transcript(ctx, update):
    """Голосовое сообщение → {'text': ...} либо {'error': ...} (None — не голос).

    Авто-разбор включён только после явной установки модели (voice
    setup): без неё в ответе ошибка — клиент сам ничего не качает.
    bot: getFile + download_file по file_id; user-режим: download_message
    (chat, message_id). Сбой распознавания сессию не рвёт: ошибка уходит
    в поле transcript_error записи inbox.
    """
    from . import voice as voice_mod
    _cid = update.get('chat_id')
    _mid = update.get('message_id')
    try:
        if not voice_mod.engine_installed():
            return {'error': 'движок распознавания не установлен — '
                             'voice setup'}
        if not voice_mod.model_installed(ctx.config):
            return {'error': 'модель распознавания не установлена — '
                             'voice setup [модель]'}
        # Главный API демона — всегда Bot API (getattr: тестовые
        # SimpleNamespace-фикстуры без bot_api); голосовые в inbox —
        # из бот-потока, качаются по file_id
        api = getattr(ctx, 'bot_api', None) or ctx.api
        # п214: журнал фаз — форензика «где застрял» (живой кейс
        # 2027-01-02: по журналу не различить скачивание и разбор)
        _log.info('voice: чат=%s сообщение=%s — скачивание файла',
                  _cid, _mid)
        with tempfile.TemporaryDirectory(prefix='tgcli_voice_') as tdir:
            if hasattr(api, 'download_message'):      # user-режим (MTProto)
                if update.get('chat_id') is None or update.get('message_id') is None:
                    return None
                path, _info = api.download_message(update['chat_id'],
                                                   update['message_id'], tdir)
            elif update.get('file_id'):                    # bot: по file_id
                path, _info = api.download_file(update['file_id'], tdir)
            else:
                return None
            _log.info('voice: чат=%s сообщение=%s — файл скачан (%d байт)',
                      _cid, _mid, os.path.getsize(path))
            res = voice_mod.transcribe(ctx.config, path)
            return {'text': res.get('text') or None}
    except Exception as e:      # noqa: BLE001 — сбой движка/сети: сессия живёт
        return {'error': f'{type(e).__name__}: {e}'}


def _voice_queue_put(daemon, item):
    """Голосовое → очередь voice-воркера (п55.4): журнал постановки +
    update_id в pending (п214, решение владельца 2027-01-02: пока
    голосовое не разобрано, offset демона удерживается на нём —
    _persist_offset клэмплит по голове pending; освобождение —
    воркер в finally). item — предмет очереди в формате воркера:
    (chat_id, update, line_b, room, update_id). Демон — аргументом
    (паттерн _harness_offer_common)."""
    cid_s, update = item[0], item[1]
    daemon.log.info('voice: чат=%s сообщение=%s — в очереди на '
                    'распознавание', cid_s, update.get('message_id'))
    upd_id = item[4]
    if upd_id is not None:
        with daemon.lock:
            daemon._core._voice_pending.append(upd_id)
    daemon._core._voice_q.put(item)


def _redelivery_skip(daemon, update):
    """п214 (решение владельца 2027-01-02): дедуп повторной доставки —
    True, если сообщение УЖЕ в истории: его хвост дошёл до конца
    (история/inbox/харнес), запись и ход заново были бы дублями
    (пропуск — журнал). Живой кейс: offset удерживается на
    нераспознанном голосовом (_persist_offset) — на рестарте
    getUpdates перевыдаёт его и всё, что после; сообщения после
    голоса хвост уже прошли. Голосовое без записи в истории (хвост
    не прошёл) — False: обрабатывается как обычно (выздоровление
    потерянного). Правки не участвуют (пропуск всегда — аудит,
    прецедент user-дренажа п171: дубль-строки правок легальны).
    Нажатия кнопок (type=callback) и реакции (type=reaction) — тоже
    вне дедупа: их message_id указывает на ИСХОДНОЕ сообщение,
    которое в истории уже есть легально (например, опрос,
    отправленный самим демоном), — дедуп по нему гасил бы живое
    нажатие; нажатие/реакция — событие, а не повторная доставка.
    chathistory None (харнес выключен) — False: писать некуда и
    харнес не зовётся; сбой has() — False внутри хранилища (потеря
    записи хуже дубля)."""
    ch = daemon._store._chathistory
    if (ch is None or update.get('edited')
            or update.get('type') in ('callback', 'reaction')):
        return False
    if ch.has(update.get('chat_id'), update.get('message_id')):
        daemon.log.info('демон: повторная доставка — сообщение %s '
                        '(чат %s) уже в истории, пропуск',
                        update.get('message_id'), update.get('chat_id'))
        return True
    return False


def load_offset(daemon):
    """Восстановить offset из реестра (п53 ч.2; runtime.db — решение
    владельца 2026-12-25): нет снимка/битый/отрицательный — 0
    (чистый старт: getUpdates без offset вернёт неподтверждённые
    апдейты сервера). Тело — agentd_util (п214, C0302; паттерн п200:
    обёртка _load_offset в agentd.py сохранена — вызов через self)."""
    off = daemon.cfg.runtime.get_agentd_offset()
    if off > 0:
        daemon.log.info('демон: offset восстановлен: %d (реестр '
                        'runtime.db)', off)
    return off


def persist_offset(daemon):
    """Записать offset в реестр (п53 ч.2; runtime.db — решение
    владельца 2026-12-25): best-effort — сбой записи не роняет
    конвейер (реестр предупреждает внутри). offset=0 — не пишем
    (пока нечего персистить). Первая запись за жизнь демона —
    info-строка в журнал (владелец 2026-12-22); последующие молчат.
    Вызывается на границе батча (_process_updates) и при выключении
    (shutdown). Тело — agentd_util (п214, C0302; паттерн п200:
    обёртка _persist_offset в agentd.py сохранена — вызов через
    self).

    п214 (решение владельца 2027-01-02): offset НЕ уходит дальше
    нераспознанного голосового — пока pending непуст, сохраняемое
    значение удерживается на голове списка (её update_id:
    getUpdates на рестарте перевыдаст его, дедуп по истории
    пропускает остальное). До п214 краш персистил offset дальше
    голосового, поставленного в очередь: процесс, умерший у
    воркера посреди предмета, терял его безвозвратно (Telegram
    не перевыдаёт). Удержание — пока воркер разберёт предмет
    (освобождение pending — в finally воркера)."""
    # getattr: голые демоны тестов (__new__ без __init__) —
    # паттерн _confirm_cancel
    off = getattr(daemon._counters, 'offset', 0)
    if not off:
        return
    store = getattr(getattr(daemon, 'cfg', None), 'runtime', None)
    if store is None:
        return
    # п214: клэмп — голова pending (FIFO) и есть самое старое
    # нераспознанное голосовое. getattr: голые демоны тестов —
    # поля может не быть
    _pending = getattr(daemon._core, '_voice_pending', None) or []
    with daemon.lock:
        floor = _pending[0] if _pending else None
    hold = getattr(daemon._counters, '_offset_hold_logged', False)
    if floor is not None and floor < off:
        off = floor
        if not hold:
            daemon._counters._offset_hold_logged = True
            daemon.log.warning('демон: offset удержан на %d — '
                               'голосовое не распознано (на рестарте '
                               'приедет повторной доставкой)', floor)
    elif hold:
        daemon._counters._offset_hold_logged = False
        daemon.log.info('демон: голосовое разобрано — offset '
                        'освобождён: %d', off)
    store.set_agentd_offset(off)
    # Наблюдаемость (владелец 2026-12-22): первая запись за жизнь
    # демона — info; дальше молчим (каждая пачка — спам). getattr:
    # голые демоны тестов (__new__) — флаг может отсутствовать
    if not getattr(daemon._counters, '_offset_logged', False):
        daemon._counters._offset_logged = True
        daemon.log.info('демон: offset сохранён: %d (реестр '
                        'runtime.db)', off)


def _agent_image_info(update):
    """Картинка сообщения для vision (п58): (имя, расширение) либо
    None. media 'photo' — файл отдаёт Telegram (сжатый JPEG; имя
    условное, file_name у фото нет); документ — только с расширением
    изображения из HARNESS_VISION_EXTS (прочие документы — не трогаем);
    стикер — только статичный (.webp): анимированный (.tgs Lottie) и
    видео — не картинка (решение владельца 2026-12-23).
    """
    media = update.get('media')
    if media == 'photo':
        return (update.get('file_name') or 'photo.jpg'), '.jpg'
    if media == 'document':
        fn = str(update.get('file_name') or '')
        ext = os.path.splitext(fn)[1].lower()
        if ext in HARNESS_VISION_EXTS:
            return fn, ext
    if media == 'sticker':
        # Статичный стикер (.webp) — картинка; анимированный (.tgs) и
        # видео модели как изображение не отправим (флаги в записи —
        # из _agent_msg)
        if not update.get('sticker_animated') and not update.get('sticker_video'):
            return 'sticker.webp', '.webp'
    return None


def _harness_offer_common(daemon, cid_s, update, kind):
    """Общий guard предложения сообщения харнесу (п152 батч 3, дедуп
    R0801 — решение владельца 2026-12-27, прецедент батча 2):
    _harness_offer (agentd.py) и _voice_harness_offer
    (agentd_interaction.py) в HEAD были в одном файле (внутрифайловый
    дубль R0801 не флагует); резка разнесла их — сработал
    межфайловый. Тело — дословно из обоих блоков; kind — метка перед
    «сообщение» в логе пропуска ('' — сообщение, 'голосовое ' — хвост
    голосового): тексты логов воспроизводятся дословно. Демон —
    аргументом (duck typing: тестовые стабы переопределяют
    _group_addressed/_harness_enqueue).
    """
    if daemon._core.harness is None:
        return
    if daemon._group_addressed(update):
        daemon._harness_enqueue(cid_s, update)
    else:
        # п68: групповое сообщение не адресовано боту — ход
        # не запускается (запись inbox остаётся — аудит)
        daemon.log.info('harness: чат=%s %sсообщение=%s не '
                        'адресовано боту — пропуск',
                        cid_s, kind, update.get('message_id'))


def _harness_ask_slots(ask_slots, answer, result):
    """ask (п42): результат хода в слоты сокет-клиента (CLI).
    Перенос дословный из _harness_answer (п156 R0914; принцип п152
    батч 3 — чистый хелпер без self в agentd_util)."""
    for slot in ask_slots:
        # done.set() ДО _send_answer — CLI не блокируется
        # ретраями доставки в чат; ход при этом обычный (вариант
        # А: ответ доедет и в чат). Ветка LLMError: CLI получает
        # ту же ошибку, что чат. Аномальные сбои (не LLMError)
        # слот не заполняют — CLI получит timed_out (безопасно
        # by design, п42).
        slot['result'] = {
            'text': answer,
            'iterations': (result or {}).get('iterations'),
            'usage': (result or {}).get('usage')}
        slot['done'].set()


def _confirm_note(kind, chat_label, body, section):
    """Текст уведомления задачи на подтверждение: с заголовком блока
    (section — Текст/Медиа/Пересылка/Копия) или без него (None —
    превью со своей структурой идёт сразу после «В чат:», правка
    владельца 2026-12-22 для schedule). Перенос дословный из
    _confirm_request (п156 R0914)."""
    if section:
        return (f'⏳ Задача на подтверждение: {kind}\n'
                f'В чат: {chat_label}\n'
                f'{section}:\n{body}')
    return (f'⏳ Задача на подтверждение: {kind}\n'
            f'В чат: {chat_label}\n'
            f'{body}')


def _mirror_cands(rows, text, media, chat_id):
    """Кандидаты оригинала из строк зеркала: строгий фильтр (не
    удалённое, не чат, где пересылка, account='user', совпадение
    текста/медиа). Перенос дословный из
    _resolve_forward_private_mirror (п156 R0914)."""
    cands = []
    for row in rows or ():
        try:
            _date, cid, mid, author, deleted_at, rec_json, _id = row
        except Exception:
            continue
        if deleted_at is not None:
            continue          # удалённое — реакция не поставить
        if str(cid) == str(chat_id):
            continue          # чат, где пересылка — не оригинал
        try:
            rec = json.loads(rec_json) if rec_json else {}
        except Exception:
            continue
        if rec.get('account') != 'user':
            continue          # вид бота — id MTProto в зеркале юзера
        if text:
            if rec.get('text') != text:
                continue
        elif rec.get('media') != media:
            continue
        cands.append((cid, mid, author))
    return cands

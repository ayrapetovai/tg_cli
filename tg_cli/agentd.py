"""Агент-демон: постоянная сессия в чате + сокет-канал для LLM-клиентов.

Архитектура (решения владельца, 2026-12-17):
  * «agent serve --detach» поднимает detached-демон (чистый Python,
    кроссплатформенно: Windows — DETACHED_PROCESS + новая группа
    процесса, Unix — новая сессия);
  * демон держит цикл опроса Telegram И ВСЁ состояние сессии в памяти:
    inbox, cursor, метка ответа, очередь отложенной отправки,
    hacks/баны, незнакомцы, разрешения;
  * LLM-клиент (agent poll/wait/send/...) — тонкий сокет-клиент:
    TCP 127.0.0.1 (loopback), протокол — JSON-строки (запрос → ответ);
  * адрес и auth — В КОНФИГЕ (agent_port, agent_auth): точки встречи
    (serve.json) нет вообще. Живость — по факту подключения: отказ =
    сессия не запущена, таймаут = демон не отвечает. Данные сообщений
    через файлы не ходят; потеря состояния при перезапуске приемлема.

Потоки: главный (опрос Telegram + поддержание индикатора + очередь),
accept (приём соединений) и на каждое соединение — обработчик-поток
(wait может блокироваться до таймаута клиента). Всё изменяемое
состояние — под lock (RLock); wait ждёт через Condition.

Модульные части без состояния демона вынесены (п82.1, 2026-12-21):
сокет-транспорт — agentd_proto.py, detached-запуск — agentd_spawn.py,
формат chat_history — agentd_chathistory_fmt.py, конвертация апдейтов —
agentd_updates.py. Имена реэкспортированы: agentd.X работает как прежде.
"""

import base64
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

from . import (chathistory, file_snapshots, harness_tools,
               scheduler as scheduler_mod)
from . import __version__

# Re-export вынесенных модульных частей (п82.1, 2026-12-21): имена
# остаются доступными как agentd.X (commands.py, installer.py и
# тесты обращаются через agentd.*).
from .agentd_chathistory_fmt import (CHAT_HISTORY_MEDIA_TYPES,
                                     CHATHISTORY_NO_MATCH_HINT,
                                     CHATHISTORY_TEXT_CAP,
                                     _CHATHISTORY_MEDIA_LABELS,
                                     _REGEX_FIELD_LABELS,
                                     _chathistory_text, _fmt_unix,
                                     _regex_matched_fields)
from .agentd_proto import (BIND_RETRY_SEC, BIND_RETRY_STEP, MAX_LINE,
                           SessionNotRunning, _port_listening,
                           _recv_line, _send_line, client_call,
                           connect, server_socket)
from .agentd_spawn import (DETACH_ENV, RESTART_PORT_WAIT,
                           spawn_detached, wait_port_free)
from .agentd_updates import (REPLY_TEXT_LIMIT, _REPLY_TYPE_LABELS,
                             _agent_callback, _agent_msg,
                             _agent_reaction, _answer_cb,
                             _forward_author, _id_str, _reply_fragment,
                             _reply_label)

from .api import TelegramError
from .commands import (BOT_ADMIN_COMMANDS, CommandError, _agent_out,
                       default_download_dir, md_to_html)
from .config import harness_config_error, token_placeholder_error
from .harness import (Harness, LLMClient, LLMError, SessionStore,
                      TokenBudget, TurnInterrupted, WebSearchBudget,
                      interrupt_text)
from .logging_setup import get_logger as _get_log
from .mcp import MCP_TOOL_PREFIX, McpManager
from .user_api import UserApi, UserApiError


# Кольцо СЫРЫХ апдейтов для диагностики (agent tail): что Telegram
# прислал на самом деле — до фильтров демона (белый список, баны).
# Видно, почему сообщение не дошло: незнакомец, бан, чужой чат.
RAW_RING = 100

# Индекс медиа-записей для agent download: ключ «chat:message_id» →
# file_id. Ограничен (вытеснение старых): индекс — служебный, а не
# хранилище; сам файл качается по требованию.
MEDIA_INDEX_CAP = 500

# Журнал исходящих (п43): кольцо в ОЗУ — диагностика доставки (инцидент
# с планировщиком: модель не могла подтвердить, что сообщение доехало
# в чат). Старые записи вытесняются; текст усечён — журнал для
# опознания сообщений, а не хранилище.
SENT_LOG_CAP = 500
SENT_TEXT_CAP = 200
# origin — путь отправки: значение записи журнала и фильтр op_sent
# (неизвестный origin — ошибка с перечнем допустимых)
SENT_ORIGINS = frozenset({'send', 'media', 'answer', 'schedule',
                          'queue', 'edit', 'forward'})

# Потолок диалогов аккаунта в туле chats (защита от тяжёлой выдачи:
# модель просит список, а не всю историю аккаунта)
CHATS_DIALOGS_CAP = 50

# Адресная книга аккаунта — тул contacts (срез «контакты», решение
# владельца 2026-12-20): гибрид — кеш в демоне с TTL + fresh=true
# (живой вызов Telegram); поиск по релевантности (_rank_contacts).
CONTACTS_CACHE_TTL = 600.0        # возраст кеша, сек (10 минут)
CONTACTS_LIMIT_DEFAULT = 20       # потолок выдачи по умолчанию
CONTACTS_LIMIT_CAP = 200          # жёсткий потолок limit


def _contact_norm(s):
    """Нормализация для поиска по контактам: нижний регистр, схлоп
    пробелов (имена/username — строки)."""
    return ' '.join(str(s or '').lower().split())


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
    q_digits = ''.join(ch for ch in q if ch.isdigit())
    scored = []
    for c in contacts or []:
        first = _contact_norm(c.get('first_name'))
        last = _contact_norm(c.get('last_name'))
        uname = _contact_norm(c.get('username')).lstrip('@')
        full = f'{first} {last}'.strip()
        phone = ''.join(ch for ch in str(c.get('phone') or '')
                        if ch.isdigit())
        cid = str(c.get('id') or '')
        score = 0
        for t in tokens:
            best = 0
            if t == full or t == uname:
                best = 100
            elif t == first or t == last:
                best = 90
            elif first.startswith(t) or last.startswith(t) \
                    or uname.startswith(t):
                best = 70
            elif t in first or t in last or t in uname:
                best = 50
            if len(t) >= 3 and phone and t in phone:
                best = max(best, 80)
            if cid and t == cid:
                best = max(best, 60)
            score += best
        if q in full:
            score += 100
        if len(q_digits) >= 4 and phone and q_digits == phone:
            score += 120
        if score > 0:
            scored.append((score, full, c))
    scored.sort(key=lambda e: (-e[0], len(e[1]), e[1]))
    out = []
    for score, _full, c in scored[:max(1, int(limit or 0))]:
        item = dict(c)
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
# в client.log; в чат не светим детали провайдера)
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


# Инструменты харнеса для модели (фазы 8, 10–12): subset ops демона для
# админа + просмотр сессий («админу все сообщения и все истории») +
# файловые инструменты read/write/edit/glob/grep и shell (такие же,
# как в opencode; модуль harness_tools; пути — по всей системе,
# относительные от harness.workdir). Тул code (п74, 2026-12-21) —
# прямое исполнение Python-кода без файла на диске (не из opencode,
# machinery — из shell). Ops сокет-протокола вне subset
# (poll/wait/stop/skip/...) модели недоступны — белый список на
# уровне вызова. Правка сообщения: имя инструмента edit_message (оп
# остаётся «edit» — сокет-протокол не трогаем; имя «edit» занято
# файловым инструментом). Планировщик (п54 v2): инструмент
# schedule — задания-задачи для харнеса (только админ).
HARNESS_TOOL_NAMES = frozenset({
    'send', 'send_media', 'save_media', 'edit_message', 'delete',
    'react', 'pin', 'unpin', 'pinned', 'forward',
    'export_records', 'sent', 'chats', 'contacts', 'status', 'restart',
    'flag',
    'strangers', 'allow_stranger', 'sessions', 'session_history',
    'chat_history', 'chat_stats', 'schedule',
    'read', 'write', 'edit', 'glob', 'grep', 'shell', 'python',
    'view_image', 'snapshots', 'revert', 'cd', 'webfetch',
    'websearch'})

# Имя инструмента → имя оп демона (edit_message — это оп edit)
HARNESS_TOOL_OP_ALIAS = {'edit_message': 'edit'}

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


def _tool(name, desc, props, required=()):
    """Схема инструмента в формате OpenAI function calling."""
    return {'type': 'function',
            'function': {'name': name, 'description': desc,
                         'parameters': {'type': 'object',
                                        'properties': props,
                                        'required': list(required)}}}


def _account_prop(extra=''):
    """Свойство «account» для тулз-отправителей (send/send_media/
    forward): явный выбор аккаунта-отправителя вместо авто-
    маршрутизации демоном (§5.2 rev, решение владельца 2026-12-20)."""
    return {'type': 'string',
            'enum': ['auto', 'bot', 'user'],
            'description': ('от чьего имени отправить: auto — демон '
                            'выбирает сам (бот первый, при его ошибке '
                            '403/400 — аккаунт владельца); bot — только '
                            'бот (ошибка финальна, без фолбэка); user — '
                            'только аккаунт владельца. По умолчанию '
                            'auto' + extra)}


HARNESS_TOOL_SCHEMAS = [
    _tool('send', 'Отправить текстовое сообщение в чат',
          {'chat': {'type': 'integer',
                    'description': 'id чата; если пропущен — текущий '
                                   'чат хода'},
           'text': {'type': 'string'},
           'reply_to': {'type': 'integer',
                        'description': 'номер сообщения, на которое '
                                       'отвечать (цитата)'},
           'account': _account_prop()},
          ('text',)),
    _tool('send_media', 'Отправить медиа: фото/документ/голосое/стикер',
          {'kind': {'type': 'string',
                    'enum': ['photo', 'document', 'voice', 'sticker']},
           'chat': {'type': 'integer'},
           'source': {'type': 'string',
                      'description': 'путь к файлу на компьютере'},
           'caption': {'type': 'string'},
           'reply_to': {'type': 'integer'},
           'account': _account_prop()},
          ('kind', 'chat', 'source')),
    _tool('save_media', 'Сохранить картинку на диск: из текущего '
          'сообщения, из сообщения-цели ответа или по message_id '
          '(write — только текст)',
          {'path': {'type': 'string',
                    'description': 'куда сохранить: абсолютный путь или '
                                   'относительно рабочей директории'},
           'name': {'type': 'string',
                    'description': 'имя картинки из метки «[приложено '
                                   'изображение: ...]» — если картинок '
                                   'несколько в текущем сообщении'},
           'message_id': {'type': 'integer',
                          'description': 'номер сообщения с картинкой '
                                         '(инструмент export_records) '
                                         '— если картинка не в текущем '
                                         'сообщении и нет ответа на '
                                         'неё'}},
          ('path',)),
    _tool('edit_message', 'Править своё отправленное сообщение',
          {'chat': {'type': 'integer'}, 'mid': {'type': 'integer'},
           'text': {'type': 'string'}},
          ('chat', 'mid', 'text')),
    _tool('delete', 'Удалить сообщение',
          {'chat': {'type': 'integer'}, 'mid': {'type': 'integer'}},
          ('chat', 'mid')),
    _tool('react', 'Поставить реакцию на сообщение. mid — номер из '
                   'метки «[сообщение #N]» в тексте сообщения. Если '
                   'сообщение переслано — реакция ставится на '
                   'оригинал: чат и номер из маркера «[переслано: '
                   'оригинал — чат C, сообщение #M]» (chat=C, mid=M); '
                   '«источник не определён» — попроси владельца '
                   'указать чат и номер. '
                   'emoji — любое, например: 👍 👎 ❤️ 🔥 💯 😂 😁 🥰 '
                   '😮 🙏 👏 ✅ 🎉 🤔 😢 🤩',
          {'chat': {'type': 'integer'}, 'mid': {'type': 'integer'},
           'emoji': {'type': 'string'}},
          ('chat', 'mid', 'emoji')),
    _tool('pin', 'Закрепить сообщение в чате: в личке — без прав; в '
                 'группе нужны права администратора "закрепление '
                 'сообщений"',
          {'chat': {'type': 'integer',
                    'description': 'id чата; если пропущен — текущий '
                                   'чат хода'},
           'mid': {'type': 'integer',
                   'description': 'номер сообщения (message_id)'},
           'silent': {'type': 'boolean',
                      'description': 'закрепить без уведомления '
                                     '(по умолчанию — с уведомением)'}},
          ('mid',)),
    _tool('unpin', 'Открепить сообщение в чате: mid — конкретное, '
                   'all=true — все закреплённые (all — только bot-режим)',
          {'chat': {'type': 'integer',
                    'description': 'id чата; если пропущен — текущий '
                                   'чат хода'},
           'mid': {'type': 'integer',
                   'description': 'номер сообщения (message_id)'},
           'all': {'type': 'boolean',
                   'description': 'открепить все закреплённые '
                                  '(вместо mid)'}},
          ()),
    _tool('pinned', 'Самое свежее закреплённое сообщение чата (Bot API '
                    'не отдаёт полный список закреплённых — только '
                    'последнее; pinned=null — ничего не закреплено)',
          {'chat': {'type': 'integer',
                    'description': 'id чата; если пропущен — текущий '
                                   'чат хода'}},
          ()),
    _tool('forward', 'Переслать или скопировать сообщение (mode)',
          {'to': {'type': 'integer', 'description': 'куда'},
           'from': {'type': 'integer', 'description': 'откуда'},
           'mid': {'type': 'integer'},
           'mode': {'type': 'string', 'enum': ['forward', 'copy']},
           'account': _account_prop(' (для mode=copy — только bot)')},
          ('to', 'from', 'mid')),
    _tool('export_records', 'Выгрузить все записи чата из inbox',
          {'chat': {'type': 'integer'}}, ('chat',)),
    _tool('sent', 'Журнал исходящих: хвост отправленных сообщений — '
                  'диагностика доставки (дошло ли и каким путём: '
                  'send/media/answer/schedule/queue/edit/forward)',
          {'limit': {'type': 'integer',
                    'description': 'сколько последних записей '
                                   '(1..200, по умолчанию 50)'},
           'chat': {'type': 'integer', 'description': 'фильтр по чату'},
           'origin': {'type': 'string',
                      'enum': sorted(SENT_ORIGINS),
                      'description': 'фильтр по пути отправки'}},
          ()),
    _tool('chats', 'Список чатов бота с непрочитанными; при '
                   'подключённом аккаунте — плюс его диалоги (поле '
                   'dialogs)', {}),
    _tool('contacts', 'Адресная книга аккаунта владельца (MTProto '
                      'contacts.GetContacts): поиск по релевантности '
                      '(query — имя, username или телефон) или список '
                      '(limit). Кеш с TTL — fresh: true форсирует '
                      'живой запрос к Telegram',
          {'query': {'type': 'string',
                     'description': 'поисковый запрос (имя/username/'
                                    'телефон); результаты сортируются '
                                    'по релевантности'},
           'fresh': {'type': 'boolean',
                     'description': 'обойти кеш — живой запрос к '
                                    'Telegram (по умолчанию: кеш с '
                                    'TTL)'},
           'limit': {'type': 'integer',
                     'description': 'потолок числа результатов '
                                    '(по умолчанию 20)'}},
          {}),
    _tool('status', 'Статус демона: pid, счётчики, очередь, баны', {}),
    _tool('restart', 'Перезапустить демона: подтверждение придёт сразу; '
                     'демон остановится после завершения текущего ответа '
                     'и поднимется заново на том же порту (история '
                     'сессий сохраняется — harness.session). Перезапуск '
                     'делай только этим инструментом.', {}),
    _tool('flag', 'Пометить автора попыткой промпт-хака (бан при '
                  'превышении порога)',
          {'author': {'type': 'string', 'description': 'id автора'},
           'reason': {'type': 'string'}}, ('author',)),
    _tool('strangers', 'Список незнакомцев, которые пытались писать', {}),
    _tool('allow_stranger', 'Разрешить незнакомцу писать (до конца '
                            'сессии)',
          {'author': {'type': 'string'}}, ('author',)),
    _tool('sessions', 'Сессии харнеса: у каких чатов есть диалог', {}),
    _tool('session_history', 'История сессии (диалог с чатом)',
          {'chat': {'type': 'string', 'description': 'id чата'},
           'limit': {'type': 'integer',
                     'description': 'хвост истории (по умолчанию 50)'}},
          ('chat',)),
    _tool('chat_history', 'Поиск по персистентной истории чата '
                          '(chat_history.db): все сообщения, прошедшие '
                          'фильтры, плюс ответы самого бота (Telegram '
                          'не отдаёт боту его собственные сообщения — '
                          'исходящие пишет демон); всё переживает '
                          'рестарт демона и /wipe (в отличие от inbox '
                          'и сессии). Удалённые сообщения помечены '
                          '«[удалено: время]» — физически не '
                          'удаляются и остаются в выдаче. Исходящие '
                          'помечены «[исх.]».',
          {'query': {'type': 'string',
                     'description': 'подстрока поиска по тексту '
                                    'сообщений (регистр не важен)'},
           'chat': {'type': 'integer',
                    'description': 'id чата для фильтрации; если '
                                   'пропущен — поиск по всем чатам'},
           'author': {'type': 'string',
                     'description': 'фильтр по автору: имя (регистр '
                                    'не важен) или ID'},
           'since': {'type': 'integer',
                     'description': 'unix-время: не раньше'},
           'until': {'type': 'integer',
                     'description': 'unix-время: не позже'},
           'limit': {'type': 'integer',
                     'description': 'сколько записей выдать (1..200, '
                                    'по умолчанию 50)'},
           'reply_to': {'type': 'integer',
                        'description': 'номер сообщения, на которое '
                                       'был ответ (фильтр «ответы на '
                                       '#N»)'},
           'media': {'type': 'string',
                     'description': 'фильтр по медиа: тип ('
                                    'photo/document/video/video_note/'
                                    'voice/audio/animation/sticker) '
                                    'или any — любое медиа'},
           'before_id': {'type': 'integer',
                         'description': 'курсор пагинации: записи '
                                        'старше внутреннего id (в '
                                        'выдаче упёрся в limit — футер '
                                        '«следующая страница»)'},
           'regex': {'type': 'boolean',
                     'description': 'query как регулярное выражение '
                                    '(Python re, регистр не важен); '
                                    'в выдаче помечается, какое поле '
                                    'сматчилось; битый паттерн — '
                                    'ошибка; слишком сложный '
                                    'паттерн — тайм-аут'}},
          ()),
    _tool('chat_stats', 'Агрегаты истории чата (chat_history.db): '
                        'GROUP BY автор или день — число записей, '
                        'символов, слов (голосовые — по транскрипту). '
                        'В отличие от chat_history (список записей) — '
                        'сводная таблица для вопросов «сколько / где '
                        'больше». Фильтры: chat, since/until.',
          {'group_by': {'type': 'string',
                        'description': 'группировка: author (по '
                                       'автору, по умолчанию) или '
                                       'day (по дням)'},
           'chat': {'type': 'integer',
                    'description': 'id чата для фильтрации; если '
                                   'пропущен — по всем чатам'},
           'since': {'type': 'integer',
                     'description': 'unix-время: не раньше'},
           'until': {'type': 'integer',
                     'description': 'unix-время: не позже'},
           'limit': {'type': 'integer',
                     'description': 'потолок числа групп (по '
                                    'умолчанию 50)'}},
          ()),
    # Файловые инструменты (фаза 10): как в opencode; пути — по всей
    # системе (относительные — от harness.workdir)
    _tool('read', 'Прочитать содержимое файла или каталога. Текстовый '
                  'файл возвращается с номерами строк «<line>: '
                  '<content>» (номера — для ссылки, не содержимое); '
                  'каталог — по записи в строке. Для больших файлов — '
                  'offset/limit (потолок: 2000 строк / 50 KB за вызов).',
          {'path': {'type': 'string',
                    'description': 'файл или каталог для чтения'},
           'offset': {'type': 'integer',
                      'description': 'номер строки или записи каталога, '
                                     'с которой начать чтение (1-based)'},
           'limit': {'type': 'integer',
                     'description': 'максимум строк или записей к '
                                    'чтению (по умолчанию и потолок: '
                                    '2000)'}},
          ('path',)),
    # view_image (п62 PROPOSALS.md): файл-картинка с диска — глаза
    # модели (картинка видна в ходу частями запроса; read — только текст)
    _tool('view_image', 'Показать себе изображение с диска: '
                        'png/jpeg/gif/webp (mime — по сигнатуре байт, '
                        'потолок 10 МБ). Картинка видна модели в '
                        'течение хода (части запроса); в истории '
                        'остаётся только метка. Когда нужно '
                        'посмотреть файл-картинку на диске (например, '
                        'сохранённую save_media) — этот инструмент.',
           {'path': {'type': 'string',
                     'description': 'путь к файлу-изображению '
                                    '(абсолютный или относительно '
                                    'рабочей директории)'}},
           ('path',)),
    _tool('write', 'Создать или перезаписать файл (пропущенные '
                   'родительские каталоги создаются автоматически). Для '
                   'частичных правок существующего файла — edit.',
          {'path': {'type': 'string',
                    'description': 'путь к файлу для записи'},
           'content': {'type': 'string',
                       'description': 'содержимое для записи в файл'}},
          ('path', 'content')),
    _tool('edit', 'Точная замена строки в файле. Без replaceAll '
                  'oldString должна совпасть ровно один раз; с '
                  'replaceAll — заменяются все вхождения. newString '
                  'обязана отличаться от oldString.',
          {'path': {'type': 'string', 'description': 'файл для правки'},
           'oldString': {'type': 'string',
                         'description': 'точный текст для поиска и '
                                        'замены'},
           'newString': {'type': 'string',
                         'description': 'текст замены oldString '
                                        '(обязан отличаться)'},
           'replaceAll': {'type': 'boolean',
                          'description': 'заменять все вхождения '
                                         'oldString (по умолчанию false '
                                         '— тогда требуется ровно одно '
                                         'совпадение)'}},
          ('path', 'oldString', 'newString')),
    # Поиск (фаза 11): как в opencode; только стандартная библиотека
    _tool('glob', 'Найти пути файлов по шаблону glob. Шаблон '
                  'сопоставляется с относительным путём от корня '
                  'поиска и с именем файла (примеры: "*.py", '
                  '"tg_cli/*.py"). Каталоги .git и точечные файлы/'
                  'каталоги игнорируются (если hidden не задан).',
          {'pattern': {'type': 'string',
                       'description': 'шаблон поиска файлов'},
           'path': {'type': 'string',
                    'description': 'файл или каталог поиска (по '
                                   'умолчанию — рабочий каталог)'},
           'hidden': {'type': 'boolean',
                      'description': 'включать точечные файлы и '
                                     'каталоги (по умолчанию false)'}},
          ('pattern',)),
    _tool('grep', 'Поиск по содержимому файлов: регулярное выражение '
                  'или литерал. Результат — строки в формате '
                  '«файл:строка:содержимое». Каталоги .git игнорируются, '
                  'бинарные файлы пропускаются.',
          {'pattern': {'type': 'string',
                       'description': 'регулярное выражение или текст '
                                      'для поиска'},
           'path': {'type': 'string',
                    'description': 'файл или каталог поиска (по '
                                   'умолчанию — рабочий каталог)'},
           'include': {'type': 'string',
                       'description': 'glob-фильтр имён файлов '
                                      '(пример: "*.py" или "*.{ts,tsx}")'},
           'literal': {'type': 'boolean',
                       'description': 'считать pattern точным текстом, '
                                      'а не регулярным выражением '
                                      '(по умолчанию false)'},
           'caseSensitive': {'type': 'boolean',
                             'description': 'учитывать регистр при '
                                            'поиске (по умолчанию true)'},
           'limit': {'type': 'integer',
                     'description': 'максимум строк результата '
                                    '(по умолчанию 100)'}},
          ('pattern',)),
    # Оболочка (фаза 12): как в opencode (v1 без фона)
    _tool('shell', 'Выполнить команду в системном шелле (Windows: '
                   'cmd.exe). stdout и stderr объединены; код возврата '
                   'в первой строке. Таймаут по умолчанию 120 секунд, '
                   'потолок 600; по таймауту убивается всё дерево '
                   'процессов команды. '
                   'Большой вывод (свыше 2000 строк / '
                   '50 KB) целиком сохраняется в файл, возвращается '
                   'превью. В окружении доступен TGCLI_CHAT_ID.',
          {'command': {'type': 'string',
                       'description': 'команда для выполнения'},
           'workdir': {'type': 'string',
                       'description': 'рабочий каталог команды (по '
                                      'умолчанию — рабочий каталог '
                                      'харнеса)'},
           'timeout': {'type': 'number',
                       'description': 'таймаут в секундах (по '
                                      'умолчанию 120, максимум 600)'}},
          ('command',)),
    # Тул python (п74, 2026-12-21, тикет из чата с ботом; переименован
    # из code, v1.48.162): прямое исполнение Python-кода без файла на
    # диске — код через stdin интерпретатору (python -X utf8 -B -):
    # без экранирования, без лимита командной строки, без __pycache__
    _tool('python', 'Выполнить Python-код напрямую, без файла на диске: '
                  'код передаётся интерпретатору через stdin (stdin '
                  'внутри скрипта пуст — EOF; данные зашивать в код '
                  'или читать из файлов). stdout и stderr объединены; '
                  'код возврата в первой строке. Таймаут по '
                  'умолчанию 120 секунд, потолок 600; по таймауту '
                  'убивается всё дерево процессов. Вызов блокируется '
                  'до завершения скрипта: интерактивные сценарии '
                  '(ожидание ввода, GUI с mainloop) выполняй прямо '
                  'в python — таймаут ставь под ожидаемое время '
                  '(п76). Синтаксис проверяется заранее compile()-'
                  'ом: синтаксическая ошибка возвращается сразу, с '
                  'номером строки. Большой вывод '
                  '(свыше 2000 строк / 50 KB) целиком сохраняется в '
                  'файл, возвращается превью. В окружении доступен '
                  'TGCLI_CHAT_ID. Код — UTF-8, до 256 KB. Права — '
                  'как у shell (песочницы нет). Для одноразового '
                  'многострочного Python предпочитай python shell-у '
                  'с python -c: без экранирования и файлов.',
          {'code': {'type': 'string',
                    'description': 'Python-код для выполнения'},
           'workdir': {'type': 'string',
                       'description': 'рабочий каталог скрипта (по '
                                      'умолчанию — рабочий каталог '
                                      'харнеса)'},
           'timeout': {'type': 'number',
                       'description': 'таймаут в секундах (по '
                                      'умолчанию 120, максимум 600)'}},
          ('code',)),
    # Снимки файловых изменений (п35): страховка отката write/edit
    _tool('snapshots', 'Список снимков файлов: с path — снимки этого '
                       'файла (write/edit фиксируют прежнюю версию '
                       'перед записью): id, время, размер; без path — '
                       'сводка хранилища.',
          {'path': {'type': 'string',
                    'description': 'путь к файлу (без path — сводка)'}},
          ()),
    _tool('revert', 'Откатить файл к снимку (по умолчанию — '
                    'последнему; конкретный — snapshot id из '
                    'snapshots). Восстанавливает байты прежней версии '
                    'дословно (переводы строк, кодировка).',
          {'path': {'type': 'string',
                    'description': 'путь к файлу для отката'},
           'snapshot': {'type': 'string',
                        'description': 'id снимка (без — последний)'}},
          ('path',)),
    # cd (п56): смена рабочей директории сессии — только админ
    _tool('cd', 'Сменить рабочую директорию харнеса: относительные '
                'пути всех инструментов (read/write/edit/glob/grep/'
                'shell/code) и cwd shell-команд резолвятся от неё. '
                'Доступен только администратору. Выход за пределы '
                'папки разрешён (абсолютные пути и ..). Смена '
                'живёт в сессии (сессии изолированы); при '
                'перезапуске демона возвращается к конфигу '
                '(harness.workdir).',
           {'path': {'type': 'string',
                     'description': 'новый рабочий каталог '
                                    '(относительный — от текущего, '
                                    'абсолютный — как есть)'}},
           ('path',)),
    # Веб-инструменты (п48 PROPOSALS.md): по образцу opencode
    # webfetch/websearch; поиск работает без API-ключа (keyless-
    # режим Tavily)
    _tool('webfetch', 'Прочитать страницу как текст по URL (только '
                      'http/https). HTML снимается в текст (скрипты и '
                      'стили вырезаются); длинная страница усекается. '
                      'Для поиска по интернету — websearch.',
           {'url': {'type': 'string',
                    'description': 'URL страницы (http или https)'}},
           ('url',)),
    _tool('websearch', 'Поиск в интернете (провайдер настраивается в '
                        'конфиге демона; работает без API-ключа). '
                        'Результат — JSON: для каждого совпадения '
                        'заголовок, URL и фрагмент. Для чтения '
                        'конкретной страницы — webfetch.',
           {'query': {'type': 'string',
                      'description': 'поисковый запрос'},
            'max_results': {'type': 'integer',
                            'description': 'максимум результатов '
                                           '(1..10, по умолчанию 5)'}},
           ('query',)),
     # Планировщик (п54 v2): задача для харнеса — автономный ход по
     # расписанию; только админ (гейт в op_schedule). chat — строка
     # (решение владельца 2026-12-21: хранимый ключ, конвенция
     # «ID — строки» 2026-12-19)
     _tool('schedule', 'Планировщик заданий: задача для харнеса '
                       '(автономный ход по расписанию). add — создать '
                       '(текст-инструкция + ровно одно расписание: '
                       'in/at/every, опционально имя), del — отменить '
                       'по id или имени, list — активные задания',
           {'action': {'type': 'string',
                       'enum': ['add', 'del', 'list']},
            'chat': {'type': 'string',
                     'description': 'id чата (строка); если пропущен — '
                                    'текущий чат хода (задача '
                                    'внедряется в сессию чата '
                                    'создания)'},
            'text': {'type': 'string',
                     'description': 'для add: инструкция задачи — что '
                                    'сделать при срабатывании'},
            'name': {'type': 'string',
                     'description': 'для add: короткое имя задания '
                                    '(отмена по имени без поиска id); '
                                    'для del: имя вместо id'},
            'in': {'type': 'string',
                   'description': 'для add: разовое через N + '
                                  'единицу s/m/h/d — ЛЮБОЕ целое '
                                  '(30m, 90m, 2h, 150m, 1d)'},
            'at': {'type': 'string',
                   'description': 'для add: разовое в конкретное '
                                  'время: HH:MM (сегодня/завтра), '
                                  'ДД.ММ.ГГГГ ЧЧ:ММ или '
                                  'ГГГГ-ММ-ДД ЧЧ:ММ (дата), день '
                                  'недели ЧЧ:ММ («понедельник '
                                  '09:30»/«пн 09:30» — ближайшее '
                                  'будущее вхождение)'},
            'every': {'type': 'string',
                      'description': 'для add: повтор — интервал N + '
                                     'единицу s/m/h/d (ЛЮБОЕ целое: '
                                     '1h, 90m, 2d) ИЛИ якорный фикс '
                                     'момент по расписанию: «daily '
                                     '09:00» / «ежедневно 09:00» '
                                     '(каждый день), «weekdays '
                                     '09:00» / «будни 09:00» (по '
                                     'будням), «пн 09:30» '
                                     '(еженедельно в день недели)'},
            'id': {'type': 'string',
                   'description': 'для del: id задания (из list); '
                                  'альтернатива — имя (name)'}},
           ('action',)),
]

# Вызовы CLI opencode — без консольного окна (Windows): демон
# detached (своей консоли нет), и без флага у каждого вызова на
# мгновение всплывало окно консоли (заметил владелец в живом тесте)
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
BATCH_OPS = frozenset({
    'status', 'tail', 'download', 'search', 'send', 'send_later',
    'send_media', 'forward', 'skip', 'typing', 'edit', 'delete',
    'react', 'flag', 'allow_stranger', 'strangers', 'chats',
    'export_records', 'sent', 'pin', 'unpin', 'pinned', 'history',
    'stats'})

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
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f'{d}д {h}ч'
    if h:
        return f'{h}ч {m}м'
    return f'{m}м {s}с'


def _msg_plural(n):
    """Форма слова «сообщение» для числа n (ru): 1 — «сообщение»,
    2-4 — «сообщения», 5+ — «сообщений» (заголовок пачки склеенных
    сообщений — решение владельца 2026-12-22)."""
    if n % 10 == 1 and n % 100 != 11:
        return 'сообщение'
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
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
# self._drain_timeout (конфиг harness.restart_drain_timeout, дефолт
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


# ---- хелперы отправки/правил и голос/видение ---------------------------

def _looks_like_caption_error(e):
    """«Текст не правится — это медиа»: нужен editMessageCaption.

    editMessageText на сообщение с подписью Telegram отвергает
    («there is no text in the message to edit», «message can't be
    edited», «message is not a text message») — такие сообщения
    правятся как подпись (caption).
    """
    s = str(getattr(e, 'description', None) or e).lower()
    return ('no text in the message' in s or "can't be edited" in s
            or 'cannot be edited' in s or 'not a text' in s)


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


def _agent_voice_transcript(ctx, d):
    """Голосовое сообщение → {'text': ...} либо {'error': ...} (None — не голос).

    Авто-разбор включён только после явной установки модели (voice
    setup): без неё в ответе ошибка — клиент сам ничего не качает.
    bot: getFile + download_file по file_id; user-режим: download_message
    (chat, message_id). Сбой распознавания сессию не рвёт: ошибка уходит
    в поле transcript_error записи inbox.
    """
    from . import voice as voice_mod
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
        with tempfile.TemporaryDirectory(prefix='tgcli_voice_') as tdir:
            if hasattr(api, 'download_message'):      # user-режим (MTProto)
                if d.get('chat_id') is None or d.get('message_id') is None:
                    return None
                path, _info = api.download_message(d['chat_id'],
                                                   d['message_id'], tdir)
            elif d.get('file_id'):                    # bot: по file_id
                path, _info = api.download_file(d['file_id'], tdir)
            else:
                return None
            res = voice_mod.transcribe(ctx.config, path)
            return {'text': res.get('text') or None}
    except Exception as e:      # noqa: BLE001 — сбой движка/сети: сессия живёт
        return {'error': f'{type(e).__name__}: {e}'}


def _agent_image_info(d):
    """Картинка сообщения для vision (п58): (имя, расширение) либо
    None. media 'photo' — файл отдаёт Telegram (сжатый JPEG; имя
    условное, file_name у фото нет); документ — только с расширением
    изображения из HARNESS_VISION_EXTS (прочие документы — не трогаем).
    """
    media = d.get('media')
    if media == 'photo':
        return (d.get('file_name') or 'photo.jpg'), '.jpg'
    if media == 'document':
        fn = str(d.get('file_name') or '')
        ext = os.path.splitext(fn)[1].lower()
        if ext in HARNESS_VISION_EXTS:
            return fn, ext
    return None


# ---- флаг detached-дочки (кеш и чтение; спавн — agentd_spawn.py) ------

# Кеш флага detached-дочки: consume_detached потребляет его один раз
_detached_cached = None


def consume_detached():
    """Потребить флаг detached-дочки: значение кешируется, переменная
    убирается из environ.

    Уборка обязательна: демон спавнит детей (harness shell-инструменты,
    opencode, MCP), они наследуют всё окружение — если флаг уйдёт им,
    их `agent serve --detach` примет вызывающий процесс за detached-
    дочку и поднимет демона в себе вместо спавна копии (инцидент
    2026-12-21: test_rotation, запущенный из харнеса демона, завис —
    процесс-тест стал демоном и не вернул управление). Тот же класс
    утечки, что RESTART_WAIT_ENV (инцидент 2026-12-18).
    """
    global _detached_cached
    if _detached_cached is None:
        _detached_cached = os.environ.pop(DETACH_ENV, None) == '1'
    return _detached_cached


def detached():
    """Я ли я detached-дочкой (значение потребляется один раз —
    consume_detached; повторные вызовы читают кеш)."""
    return consume_detached()


# ---- демон --------------------------------------------------------------------

class AgentDaemon:
    """Постоянная сессия: опрос Telegram + сокет-сервер + состояние в памяти.

    Белый список, админы, промпт-хаки, незнакомцы — та же семантика,
    что у файловой сессии (решения владельца, 2026-12-17), но состояние
    живёт в памяти и сбрасывается при перезапуске демона.
    """

    def __init__(self, ctx, filt_allow, mode, offset=None,
                 restart_report_from=None):
        self.ctx = ctx
        self.cfg = ctx.config
        # Плейсхолдер токена в конфиге — отказ старта с понятной
        # причиной (п72): иначе непонятный 401 от getMe на первом
        # опросе
        t_err = token_placeholder_error(self.cfg.token)
        if t_err:
            _get_log().error('демон: %s', t_err)
            raise CommandError(t_err)
        # Валидация харнес-конфига (HARNESS.md «Конфиг»): enabled=true
        # без ключа/модели — отказ стартовать: ошибка сразу на старте,
        # а не на первом сообщении. Detached-дочка: причина уходит в
        # client.log, родитель репортит ненулевой код возврата.
        h_err = harness_config_error(self.cfg.data.get('harness'))
        if h_err:
            _get_log().error('демон: харнес — %s', h_err)
            raise CommandError(f'harness: {h_err}')
        # Главный поллинг — всегда Bot API независимо от backend
        # (USER_ASISTANCE.md §9.7, инцидент 2026-12-20: user login
        # переключал backend — демон «поллил» user-события, сообщения
        # боту отсеивались как «своё эхо»). getattr: тестовые
        # SimpleNamespace-фикстуры без bot_api. Строим сразу: ошибка
        # токена — на старте.
        self.api = getattr(ctx, 'bot_api', None) or ctx.api
        self.filt_allow = filt_allow
        self.mode = mode
        self.admins = list(self.cfg.admins or [])
        self.admins_set = set(self.admins)
        self.log = _get_log()
        # Offset апдейтов (п53 ч.2, решение владельца 2026-12-22):
        # персистится в файл рядом с конфигом (прецедент
        # harness.usage.json, п92); восстановление на старте — крэш
        # между получением батча и подтверждением серверу больше не
        # даёт повторной доставки обработанных апдейтов. Битый/
        # отсутствующий файл — фолбэк 0. Явный offset (аргумент)
        # приоритетнее файла (тесты)
        self.offset_path = (Path(self.cfg.path).parent
                            / 'agentd.offset.json')
        self.offset = (self._load_offset() if offset is None
                       else offset)
        # Первая запись за жизнь демона — info-строка в журнал
        # (владелец 2026-12-22): наблюдаемость персиста; последующие
        # записи молчат (каждая пачка — было бы спамом)
        self._offset_logged = False
        # п73.1: user-режим без throttle — риск ограничений аккаунта:
        # warning на старте (дефолт с v1.48.113 — 3/10; 0/0 — только
        # явная настройка `user throttle off` или старый конфиг)
        w = self._throttle_warning()
        if w:
            self.log.warning('%s', w)
        # Dual-режим (USER_ASISTANCE.md §9, решение владельца
        # 2026-12-20): user_login_enabled — демон стартует с постоянным
        # user-клиентом (Telethon) в дополнение к боту. Валидация как у
        # харнеса: enabled без api_id/api_hash — отказ старта; сессии
        # нет/невалидна — деградация (bot-only + маркер статуса), старт
        # не отказываем. Подключение — в фоне (run → _user_login_start):
        # сеть не блокирует запуск бота.
        self.user_api = None
        # disabled|connecting|connected|awaiting_login|error
        self._user_state = 'disabled'
        self._user_info = None      # {'id', 'first_name', 'username'}
        self._user_me = None        # get_me аккаунта (автор исход. от аккаунта)
        self._user_error = None     # текст последней ошибки (состояние error)
        self._user_drained = 0      # вычерпано user-апдейтов (дренаж, §5.1)
        self._user_thread = None
        if self.cfg.user_login_enabled:
            if not (self.cfg.user_api_id and self.cfg.user_api_hash):
                err = ('user_login_enabled задан, но нет api_id/api_hash: '
                       'сохрани реквизиты — user api <api_id> <api_hash> '
                       '(my.telegram.org)')
                self.log.error('демон: user login — %s', err)
                raise CommandError(f'user login: {err}')
            if getattr(self.ctx, 'demo', False):
                # Демо: офлайн-симуляция — user-клиент не поднимаем
                self.log.info('демон: user login — демо-режим, '
                              'user-клиент не поднимается')
            else:
                self._user_state = 'connecting'
        # Состояние в памяти (под lock)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        self._restarting = False    # перезапуск запрошен (оп restart)
        self._restart_deadline = None  # момент форс-стопа дренажа (п46:
                                       # подсказка при повторном restart)
        # Pid старого демона для отчёта о перезапуске (фича 2026-12-22):
        # ставит дочка перезапуска (флаг RESTART_REPORT_ENV, _agent_serve);
        # None — отчёт не нужен (обычный старт)
        self._restart_report_from = restart_report_from
        # Потолок дренажа (п46): конфиг harness.restart_drain_timeout
        # (мусор/отсутствие — дефолт RESTART_DRAIN_TIMEOUT внутри
        # свойства); дочка перезапуска ждёт порт на этот потолок + запас.
        # п50 ч.2 (решение владельца 2026-12-22): при остановке демон
        # берёт БОЛЬШИЙ таймаут — max(конфиг, SHELL_MAX_TIMEOUT): ход
        # с длинной shell/code-командой (до 600 с) доедет, а не будет
        # форс-стоплен посреди команды
        self._drain_timeout = max(
            float(self.cfg.harness_restart_drain_timeout),
            float(harness_tools.SHELL_MAX_TIMEOUT))
        self._harness_busy = False  # worker отвечает прямо сейчас
        # Steering (HARNESS.md «Steering: сообщения во время хода — в
        # LLM», план 2026-12-20): чей ход активен (воркер внутри
        # _harness_answer) и inbox сообщений, пришедших во время хода
        # — внедряются в текущий ход на границе шага (opencode).
        # Под self.lock: поток опроса пишет, воркер читает
        self._harness_turn_chat = None
        self._harness_steer = {}
        # Жёсткое прерывание хода харнеса (п50, решение владельца
        # 2026-12-21): /stop админа из чата АКТИВНОГО хода — событие
        # chat-scoped (ставит поток опроса в _check_interrupt,
        # чекпоинты харнеса проверяют через _harness_interrupted;
        # сброс — в начале каждого хода _harness_turn). Ручка
        # LLMAbort — разрыв блокирующего вызова модели (транспорт
        # http.client закрывает сокет); ставится при старте харнеса
        self._harness_stop = threading.Event()
        self._harness_abort = None
        # Задача на подтверждение (п95): None | dict — текущая задача
        # ({'kind', 'chat', 'event', 'result'}); ставит воркер
        # (_confirm_request), резолвит поток опроса (_confirm_resolve),
        # снимает жёсткий /stop (_confirm_cancel)
        self._confirm = None
        # Кэш человекочитаемых имён чатов для уведомлений (п95):
        # str(chat_id) → имя | None (отказ тоже кэшируется)
        self._chat_labels = {}
        # п64: окно объединения сообщений (сек; 0 — выключено)
        self._merge_window = float(self.cfg.harness_merge_window)
        self.inbox = []             # принятые сообщения (list, порядок)
        self.cursor = 0             # позиция прочитанного (двигают poll/wait)
        self.sent_lines = 0         # метка ответа (send/skip)
        self.inbox_bytes = 0        # приблизительный объём inbox (байты)
        self.received = 0
        self.dropped = 0
        self.fails = 0
        self.raw_ring = deque(maxlen=RAW_RING)   # сырые апдейты (tail)
        self.last_error = None
        self.empty = 0              # подряд пустых опросов (демо-останов)
        self.hacks = {}             # author_id → число попыток
        self.banned = set()         # author_id, превысившие порог
        self.spam_windows = {}      # п20: author_id → deque меток (окно 60 с)
        self.spam_drops = {}        # п20: author_id → число отброшенных лимитом
        self.strangers = {}         # author_id → {'name', 'first_seen'}
        self.stranger_ok = set()    # временно разрешённые писать
        self.media_index = {}       # «chat:message_id» → file_id (download)
        self.sent_log = deque(maxlen=SENT_LOG_CAP)  # исходящие (п43)
        self.interrupt = False      # флаг прерывания (стоп-слово админа)
        self.interrupt_info = None  # подробности последнего прерывания
        # Рабочая директория харнеса (п56.2): живёт в LLM-сессии
        # (Session.workdir), меняется инструментом cd (только админ) —
        # сессии изолированы; см. _harness_cwd()/_harness_session().

        self.queue = []             # очередь отложенной отправки
        self.tk = {'last_fire': 0.0, 'since': None}
        self.started = time.time()
        self._server = None
        # Снимки файловых изменений (п35): хранилище рядом с конфигом;
        # write/edit фиксируют прежнюю версию, snapshots/revert —
        # инструменты модели. Чистка TTL — на старте (снимки на диске
        # переживают рестарт; harness выключен — хранилище не нужно).
        self.snapshots = None
        # История чата (HARNESS.md «Персистентная история чата»,
        # решение владельца 2026-12-19): SQLite-аудит переписки рядом
        # с конфигом (прецедент harness.session); запись — в
        # _process_updates (входящие, независимо от ёмкости inbox) и
        # _log_sent (исходящие, фаза 3: Telegram не отдаёт боту его
        # собственные сообщения); читатель — LLM (инструмент
        # chat_history, фаза 2). None — харнес выключен (гейт
        # harness_enabled: пишем только когда есть читатель)
        self._chathistory = None
        # Планировщик заданий (п29 v1): персистентный schedule.json
        # рядом с конфигом; _schedule_tick в главном цикле отправляет
        # наступившие тексты в чат. Задания создаются CLI (agent
        # schedule); действие «задача для харнеса» — v2 (план
        # HARNESS.md).
        self.scheduler = None
        if self.cfg.harness_enabled:
            self.snapshots = file_snapshots.make_store(self.cfg)
            try:
                self.snapshots.cleanup()
            except Exception as e:      # страховка: чистка не роняет старт
                self.log.warning('снимки: чистка при старте не удалась: %s',
                                 e)
            self.scheduler = scheduler_mod.make_scheduler(self.cfg)
            # Файл истории: chat_history_path из конфига или дефолт
            # рядом с конфигом (относительный путь разрешается от
            # каталога конфига — Config.harness_chat_history_path)
            ch_file = (self.cfg.harness_chat_history_path
                       or str(Path(self.cfg.path).parent
                              / 'chat_history.db'))
            self._chathistory = chathistory.ChatHistoryStore(
                ch_file,
                per_chat_limit=self.cfg.harness_chat_history_limit,
                max_bytes=self.cfg.harness_chat_history_max_mb * 1024
                * 1024)
        # Харнес (фаза 5): LLM-ассистент внутри демона. Выключен
        # (дефолт) — None: поведение как раньше (inbox + внешний
        # агент). Включён: очередь + worker-поток (обработка
        # последовательная — порядок сообщений чата важен). Сессии
        # персистентны: файл harness.session рядом с конфигом — история
        # переживает рестарт (фазы 14–15, дополнение 4 HARNESS.md).
        self.harness = None
        self._harness_q = None
        # Счётчики токенов (п92): момент последнего периодического
        # сохранения harness.usage.json (первый тик — через интервал)
        self._last_counter_save = time.time()
        # MCP (HARNESS.md «MCP: план поддержки», фаза 3): менеджер
        # настроенных stdio-серверов; None — харнес выключен или
        # серверов нет
        self._mcp = None
        # Картинки текущего хода (п58.2): [{'name', 'mime', 'data',
        # 'message_id'}] — байты в памяти для save_media; на диск
        # автоматически ничего не пишется (п58.1), запись — только по
        # явному вызову модели. Сброс — в начале каждого хода
        # (_harness_images) и после хода (_harness_answer).
        self._harness_media = []
        # Запись текущего хода (п58.3): для save_media — цель ответа
        # (reply_to): админ присылает картинку в одном сообщении, а
        # «сохрани на диск» отвечает на него отдельным.
        self._harness_msg = None
        # Имена бота для гейта адресации в группах (п68): кешируются
        # при первом групповом сообщении (getMe); None — ещё не
        # получены (сбой — повторная попытка на следующем сообщении)
        self._bot_names_cache = None
        # Ответ getMe для истории исходящих (фаза 3): id + имя
        # автора; None — ещё не получен (сбой — повтор на отправке)
        self._bot_me = None
        if self.cfg.harness_enabled:
            # Файл сессий: harness.session_path из конфига или дефолт
            # рядом с конфигом (относительный путь разрешается от
            # каталога конфига — Config.harness_session_path)
            session_file = (self.cfg.harness_session_path or
                            str(Path(self.cfg.path).parent / 'harness.session'))
            # Схемы инструментов: КОПИЯ модульного списка (MCP-план,
            # фаза 3) — менеджер MCP добавляет свои схемы в копию
            # на месте (sink); модульный HARNESS_TOOL_SCHEMAS не
            # мутируем — тесты его импортируют
            self._tool_schemas = list(HARNESS_TOOL_SCHEMAS)
            # Модель суммаризации (фаза 5): второй клиент тем же
            # endpoint; не задана — None (фолбэк на клиент сессии)
            _summary_client = None
            _cm = self.cfg.harness_compaction_model
            if _cm:
                _summary_client = LLMClient(
                    self.cfg.harness_base_url, self.cfg.harness_api_key,
                    _cm, temperature=self.cfg.harness_temperature)
            # Клиент сессии: ручка LLMAbort — жёсткое прерывание
            # блокирующего вызова (п50): /stop закрывает сокет;
            # температура (п57) — дефолт 0.5, харнес всегда шлёт
            _llm_client = LLMClient(
                self.cfg.harness_base_url, self.cfg.harness_api_key,
                self.cfg.harness_model,
                temperature=self.cfg.harness_temperature)
            self._harness_abort = _llm_client.abort
            self.harness = Harness(
                _llm_client,
                sessions=SessionStore(
                    Path(session_file),
                    max_bytes=self.cfg.harness_session_max_mb * 1024 * 1024,
                    retention_days=self.cfg.harness_session_retention_days),
                max_iters=self.cfg.harness_max_iters,
                prompts=self.cfg.harness_prompts,
                # Инструкции AGENTS.md (2026-12-21, вариант А по образцу
                # opencode): глобальный файл по умолчанию — AGENTS.md
                # рядом с конфигом (нет файла — молча пропускается)
                agents_md=self.cfg.harness_agents_md,
                agents_md_global=(self.cfg.harness_agents_md_global or
                                  str(Path(self.cfg.path).parent
                                      / 'AGENTS.md')),
                agents_md_extra=self.cfg.harness_agents_md_extra,
                workdir=self.cfg.harness_workdir,
                budget=TokenBudget(self.cfg.harness_token_cap_per_day),
                context_tokens=self.cfg.harness_context_tokens,
                compact_keep=self.cfg.harness_compact_keep,
                background=self.cfg.harness_compaction_background,
                compact_buffer=self.cfg.harness_compact_buffer,
                summary_client=_summary_client,
                executor=self._harness_tool,
                tool_schemas=self._tool_schemas,
                # Счётчики токенов выживают рестарт (п92): файл
                # harness.usage.json рядом с конфигом (прецедент
                # harness.session); запись — периодически
                # (_counter_tick) + при выключении демона (shutdown)
                usage_path=(str(Path(self.cfg.path).parent
                                / 'harness.usage.json')),
                # п50: чекпоинт жёсткого прерывания — событие
                # chat-scoped (_check_interrupt ставит только при
                # совпадении чата хода)
                interrupt_check=self._harness_interrupted)
            # MCP (HARNESS.md «MCP: план поддержки», фазы 3-4):
            # настроенные локальные stdio-серверы; старт
            # асинхронный (потоки-супервайзеры; ход ждёт новые
            # серверы grace'ом — wait_grace в _harness_loop); отказ
            # сервера — backoff-повторы, остальные стартуют.
            # Отложенные тулзы: harness.mcp.json рядом с конфигом
            # (как harness.session; TTL 30 дней)
            self._mcp = McpManager(
                self.cfg.harness_mcp,
                call_timeout=self.cfg.harness_mcp_call_timeout,
                workdir=self.cfg.harness_workdir,
                base_schemas=self._tool_schemas,
                sink=self._tool_schemas,
                retained_path=(Path(self.cfg.path).parent
                               / 'harness.mcp.json'))
            self._mcp.start_all()
            # Дневной потолок websearch (п48): счётчик в памяти,
            # сброс при рестарте — как TokenBudget; инструменты
            # только у админа — по-user счётчик не нужен
            self._web_search_budget = WebSearchBudget(
                self.cfg.harness_websearch_max_per_day)
            self._harness_q = queue.Queue()

    # ---- жизненный цикл ------------------------------------------------------

    def run(self):
        """Главный цикл: сокет-сервер на порту из конфига (клиенты знают
        адрес из того же конфига — точки встречи нет) + опрос Telegram +
        поддержание индикатора + очередь отложенной отправки.

        Печатает квитанцию (foreground; detached-дочка молчит — её stdout
        это /dev/null, квитанцию печатает родитель), затем крутится до
        остановки (agent stop / Ctrl+C / в демо — апдейты закончились).

        Ожидание освобождения порта дочкой перезапуска — в _agent_serve
        (commands.py) ДО конструирования демона: SessionStore грузит
        историю в __init__, и загрузка должна случиться после полной
        смерти старого демона (фикс фазы 16).
        """
        self._server = server_socket(self.cfg)
        threading.Thread(target=self._accept_loop, daemon=True).start()
        if self.harness is not None:
            threading.Thread(target=self._harness_loop, daemon=True).start()
            self.log.info('harness: включён модель=%s лимит_итераций=%s',
                          self.cfg.harness_model, self.cfg.harness_max_iters)
        if self._user_state == 'connecting':
            # Dual-режим (USER_ASISTANCE.md §9): user-клиент в фоне —
            # сеть не блокирует запуск бота
            self._user_thread = threading.Thread(
                target=self._user_login_start, daemon=True)
            self._user_thread.start()
        receipt = {'ok': True, 'serving': True, 'pid': os.getpid(),
                   'mode': self.mode,
                   'detached': detached(), 'port': self.cfg.agent_port}
        if self.filt_allow:
            receipt['allow'] = sorted(self.filt_allow)
        if self.admins:
            receipt['admins'] = self.admins
        _agent_out(receipt)
        sys.stdout.flush()
        self.log.info('демон: старт pid=%s mode=%s allow=%s '
                      'admins=%s порт=%s', os.getpid(), self.mode,
                      receipt.get('allow'),
                      self.admins or None, self.cfg.agent_port)
        # Меню команд бота (решение владельца 2026-12-22: ручной
        # setcommands удалён — меню пушится автоматически на каждом
        # старте); в фоне — сеть не блокирует старт (прецедент
        # _report_restart ниже)
        threading.Thread(target=self._push_bot_menu, daemon=True).start()
        if self._restart_report_from:
            # Отчёт о перезапуске (фича 2026-12-22): в фоне — сеть не
            # блокирует старт главного цикла; сбой — warning в лог
            threading.Thread(target=self._report_restart,
                             daemon=True).start()
        try:
            while not self.stop_event.is_set():
                # Поддержание «печатает…»: окно «взято в работу, но не
                # отвечено» — индикатор тлеет, пока LLM думает (вариант Б)
                self._typing_tick()
                # Отложенная отправка: если пришло время — отправить
                self._queue_tick()
                # Планировщик заданий (п29): наступившие — текст в чат
                self._schedule_tick()
                # Счётчики токенов (п92): периодическое сохранение
                self._counter_tick()
                err = None
                try:
                    ups = self.api.get_updates(offset=self.offset, timeout=2,
                                               limit=100, socket_timeout=5,
                                               allowed_updates=ALLOWED_UPDATES)
                except TelegramError as e:
                    if getattr(e, 'is_timeout', False):
                        ups = []       # сеть молчит — продолжаем сидеть
                    else:
                        ups, err = None, e   # сбой API — к обработчику ниже
                if ups is not None:
                    try:
                        new = self._process_updates(ups)
                        self.fails, self.last_error = 0, None
                        if new:
                            self.empty = 0
                        else:
                            self.empty += 1
                            if self.ctx.demo and self.empty >= 2:
                                break  # демо: апдейты закончились
                        continue
                    except Exception as e:   # сбой обработки — тоже переживаем
                        err = e
                # сбой (сеть/API/обработка) не роняет сессию: пауза с
                # backoff и повтор; состояние отказа видно в agent status
                self._fail(err)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()
        _agent_out({'ok': True, 'stopped': True, 'received': self.received,
                    'dropped': self.dropped,
                    'strangers': len(self.strangers)})

    def shutdown(self):
        """Закрыть сокет демона (файлов сессии больше нет)."""
        self.stop_event.set()
        # Счётчики токенов (п92, владелец 2026-12-22): сохранить при
        # выключении (помимо периодического _counter_tick) — иначе
        # расход с последнего сохранения терялся бы
        h = getattr(self, 'harness', None)
        if h is not None:
            h.persist_usage()
        # Offset апдейтов (п53 ч.2): сохранить при выключении (помимо
        # персиста на границе батча в _process_updates) — последний
        # батч гарантированно записан
        self._persist_offset()
        # MCP-дочки (HARNESS.md «MCP: план поддержки», фазы 3-4):
        # останавливаем до выхода — иначе сироты при дренаже/
        # рестарте (паттерн — как у shell-инструмента)
        mcp = getattr(self, '_mcp', None)
        if mcp is not None:
            mcp.stop_all()
        # Dual-режим (USER_ASISTANCE.md §9): закрыть user-клиент — сессия
        # персистится, session-файл освобождён (инвариант одного
        # владельца: CLI user login/logout — при остановленном демоне)
        uapi = getattr(self, 'user_api', None)
        if uapi is not None:
            try:
                uapi.close()
            except Exception:
                pass    # остановка не должна падать
            self.log.info('демон: user-клиент закрыт')
        try:
            if self._server is not None:
                self._server.close()
        except OSError:
            pass
        self.log.info('демон: стоп received=%s dropped=%s strangers=%s',
                      self.received, self.dropped, len(self.strangers))

    def _throttle_warning(self):
        """п73.1: текст предупреждения, если user-режим включён, а
        throttle выключен (0/0) — отправка на машинной скорости, риск
        ограничений аккаунта. Иначе None (bot-режим или пауза задана).
        ctx.backend в юнит-тестовых фикстурах может отсутствовать —
        getattr (демон в проде строится из Context с backend)."""
        if getattr(self.ctx, 'backend', None) != 'user':
            return None
        tmin, tmax = self.cfg.throttle
        if tmin or tmax:
            return None
        return ('user-режим включён, но анти-flood не задан (0/0) — '
                'отправка на машинной скорости, риск ограничений '
                'аккаунта. Задай паузу: user throttle 3 10')

    # ---- dual-режим: user-клиент (USER_ASISTANCE.md §9) ------------------------

    def _user_flood_notify(self, text):
        """Анти-flood UserApi → client.log. Секреты сюда не попадают:
        текст про паузы, не про код/пароль логина (они живут только в
        терминале CLI user login — §9.1)."""
        self.log.warning('демон: user анти-flood: %s', text)

    def _user_login_attempt(self):
        """Одна попытка подключения user-клиента; ставит состояние.

        connected — сессия валидна (dual-режим); awaiting_login — сессии
        нет/невалидна (bot-only; логин — CLI user login при остановленном
        демоне, §9.1: клиент закрываем — освобождаем session-файл);
        error — сбой подключения (сеть/Telethon; повтор — _user_login_start).
        """
        api = None
        try:
            api = UserApi(str(Path(self.cfg.path).parent / 'user.session'),
                          self.cfg.user_api_id, self.cfg.user_api_hash,
                          notify=self._user_flood_notify)
            api.throttle_min, api.throttle_max = self.cfg.throttle
            authorized = api.connect()
        except Exception as e:
            if api is not None:
                try:
                    api.close()
                except Exception:
                    pass
            with self.lock:
                msg = f'{type(e).__name__}: {e}'
                if self._user_error != msg:
                    self.log.warning('демон: user-клиент — сбой подключения: '
                                     '%s', msg)
                self._user_state = 'error'
                self._user_error = msg
            return 'error'
        me = api.get_me_quiet() if authorized else None
        with self.lock:
            if authorized:
                self.user_api = api
                self._user_info = ({'id': me['id'],
                                    'first_name': me.get('first_name', ''),
                                    'username': me.get('username', '')}
                                   if me else None)
                self._user_state = 'connected'
                self._user_error = None
                self.log.info('демон: user-клиент подключён (id=%s) — '
                              'dual-режим',
                              (self._user_info or {}).get('id', '?'))
                return 'connected'
            # Сессия пуста/невалидна: закрываем клиент (освобождаем
            # session-файл — инвариант одного владельца, §9.1) и живём
            # bot-only с маркером в статусе
            try:
                api.close()
            except Exception:
                pass
            self._user_state = 'awaiting_login'
            self._user_info = None
            self.log.info('демон: user_login_enabled задан, но сессия '
                          'отсутствует/невалидна — bot-only; логин: '
                          'agent stop → user login <телефон> → agent start')
            return 'awaiting_login'

    def _user_login_start(self):
        """Фоновый поток старта: попытка + повтор при ошибке соединения."""
        while not self.stop_event.is_set():
            state = self._user_login_attempt()
            if state != 'error':
                break
            # Повтор через паузу (только error; awaiting_login — действие
            # владельца: логин через CLI при остановленном демоне)
            self.stop_event.wait(USER_LOGIN_RETRY_SEC)
        with self.lock:
            connected = self._user_state == 'connected'
        if connected:
            threading.Thread(target=self._user_drain_loop,
                             daemon=True).start()

    def _user_drain_once(self):
        """Один виток дренажа очереди user-апдейтов (число вычерпанного).

        Входящие user-чатов зеркалятся в историю чата (решение
        владельца 2026-12-20, отмена прежнего 5.1 «не зеркалируются»):
        запись — сырой chat_id + маркер account:'user' (та же конвенция,
        что у исходящих через аккаунт), чтобы модель видела ответы
        собеседников в личках аккаунта. Зеркало — в персистентный стор
        (chat_history), НЕ в inbox: контекст личными чатами не
        засоряется, авто-ответов нет. Гейт — _chathistory (история
        включена) и cfg.harness_mirror_user_chats. TTL не персистим
        (условия API 1.4, п73.2); исходящие (out) и служебные _agent_msg
        отсеивает. Пропущенное за простой догоняет state sync.
        """
        api = self.user_api
        if api is None:
            return 0
        try:
            items = api.drain_queue()
        except Exception:
            return 0
        if not items:
            return 0
        n = len(items)
        ch = getattr(self, '_chathistory', None)
        if (ch is not None
                and getattr(self.cfg, 'harness_mirror_user_chats', True)):
            for u in items:
                if not isinstance(u, dict):
                    continue
                try:
                    d = _agent_msg(u)
                except Exception:
                    continue
                if d is None or d.get('ttl'):
                    continue
                d['account'] = 'user'
                ch.record(d)
        with self.lock:
            self._user_drained += n
        return n

    def _user_drain_loop(self):
        """Периодический дренаж очереди user-апдейтов (см. _user_drain_once)."""
        while not self.stop_event.is_set():
            if self.stop_event.wait(USER_UPDATES_DRAIN_SEC):
                break
            n = self._user_drain_once()
            if n:
                self.log.debug('демон: user-очередь вычерпана (%s апдейтов, '
                               'дренаж — dual-режим)', n)

    def _fail(self, err):
        """Сбой опроса/обработки: не роняем сессию, backoff и повтор."""
        self.fails += 1
        self.last_error = (f'{type(err).__name__}: {err}' if err
                                    else 'неизвестный сбой')
        self.log.error('демон: сбой #%s: %s', self.fails, self.last_error)
        delay = min(AGENT_BACKOFF_CAP,
                                AGENT_BACKOFF_BASE * 2 ** (self.fails - 1))
        # 429: серверная пауза (п73.3) — не жать; stop_event проверка
        # в цикле ниже сохраняет отзывчивость к остановке
        ra = getattr(err, 'retry_after', None)
        if ra and ra > delay:
            delay = ra
        slept = 0.0
        while slept < delay and not self.stop_event.is_set():
            step = min(0.5, delay - slept)
            time.sleep(step)
            slept += step

    # ---- offset апдейтов: персист (п53 ч.2) ----------------------------------

    def _load_offset(self):
        """Восстановить offset из файла (п53 ч.2, решение владельца
        2026-12-22): нет файла/битый JSON/отрицательный — 0 (чистый
        старт: getUpdates без offset вернёт неподтверждённые
        апдейты сервера)."""
        try:
            data = json.loads(self.offset_path.read_text(encoding='utf-8'))
            off = int(data['offset'])
        except (OSError, ValueError, TypeError, KeyError):
            return 0
        if off < 0:
            return 0
        if off > 0:
            self.log.info('демон: offset восстановлен: %d (%s)', off,
                          self.offset_path)
        return off

    def _persist_offset(self):
        """Записать offset в файл (п53 ч.2): атомарно (tmp+replace —
        прецедент persist_usage, п92), best-effort — сбой записи не
        роняет конвейер (warning). offset=0 — не пишем (пока нечего
        персистить). Первая запись за жизнь демона — info-строка в
        журнал (владелец 2026-12-22); последующие молчат. Вызывается
        на границе батча (_process_updates) и при выключении
        (shutdown)."""
        # getattr: голые демоны тестов (__new__ без __init__) —
        # паттерн _confirm_cancel
        path = getattr(self, 'offset_path', None)
        if path is None or not self.offset:
            return
        try:
            tmp = path.with_name(path.name + '.tmp')
            tmp.write_text(json.dumps({'offset': self.offset}),
                           encoding='utf-8')
            tmp.replace(path)
        except OSError as e:
            self.log.warning('демон: offset не сохранён: %s', e)
            return
        # Наблюдаемость (владелец 2026-12-22): первая запись за жизнь
        # демона — info; дальше молчим (каждая пачка — спам). getattr:
        # голые демоны тестов (__new__) — флаг может отсутствовать
        if not getattr(self, '_offset_logged', False):
            self._offset_logged = True
            self.log.info('демон: offset сохранён: %d (%s)',
                          self.offset, path)

    # ---- обработка апдейтов (главный поток) ------------------------------------

    def _process_updates(self, ups):
        """Апдейты → inbox (белый список, баны, незнакомцы, маркер admin).

        Возвращает число обработанных апдейтов.
        """
        new = 0
        for u in ups:
            self.offset = u.get('update_id', self.offset or 0) + 1
            new += 1
            with self.lock:
                self.raw_ring.append(u)   # сырой апдейт — в кольцо (tail)
            if u.get('callback_query'):
                # нажатие кнопки отвечаем всегда (даже если чат
                # отфильтрован сессией) — иначе «крутилка» вечная
                _answer_cb(self.api, u['callback_query'])
            d = _agent_msg(u)
            if d is None:
                continue   # не сообщение или своё эхо
            cid_s = (str(d['chat_id'])
                     if d.get('chat_id') is not None else None)
            aid_s = (str(d['author_id'])
                     if d.get('author_id') is not None else None)
            # Бан за промпт-хаки — ДО любых фильтров и обработки:
            # сообщения забаненного автора молча отбрасываются: без
            # записи, без счётчиков, без логирования, без реакции
            # (нажатия его кнопок отвечаем — «крутилку» гасим)
            if aid_s is not None and aid_s in self.banned:
                continue
            # Белый список: filt_allow — ТОЛЬКО АВТОРЫ (решение
            # владельца 2026-12-19: чат-записи двери не открывают,
            # каждый автор добавляется лично; раньше сверяли «чат ИЛИ
            # автор»). Админы и временно разрешённые незнакомцы
            # проходят всегда — поэтому админ не может попасть в
            # список незнакомцев (запись ниже до админов не доходит)
            if self.filt_allow is not None:
                if not ((aid_s is not None and aid_s in self.filt_allow)
                        or (aid_s is not None and aid_s in self.admins_set)
                        or (aid_s is not None
                            and aid_s in self.stranger_ok)):
                    # Незнакомец: сообщение не записывается; автор один
                    # раз запоминается (id + имя) — без счётчика и фрагментов
                    if aid_s is not None:
                        with self.lock:
                            if aid_s not in self.strangers:
                                self.strangers[aid_s] = {
                                    'name': d.get('author'),
                                    'first_seen': time.time()}
                                self.log.info('незнакомец: author=%s имя=%r',
                                              aid_s, d.get('author'))
                    continue   # нет в белом списке
            # Лимит спама (п20): не более spam_max_per_min сообщений от
            # одного автора в минуту (окно 60 с); сверх — отбрасываются
            # со счётчиком (spam_drops — видно в agent status). Админам
            # не применяется: сообщения владельца — не спам; незнакомцы
            # уже отфильтрованы выше и лимит не тратят.
            if aid_s is not None and aid_s not in self.admins_set:
                if not self._spam_ok(aid_s):
                    with self.lock:
                        n = self.spam_drops.get(aid_s, 0) + 1
                        self.spam_drops[aid_s] = n
                        first = n == 1
                    if first:
                        self.log.warning(
                            'spam: автор=%s превысил лимит (%s/мин) — '
                            'сообщения отбрасываются (счётчик в статусе)',
                            aid_s, self.cfg.spam_max_per_min)
                    continue
            # Индекс медиа для agent download: file_id запоминается для
            # сообщения (запись inbox могла уже быть прочитана poll/wait —
            # файл по требованию всё равно доступен)
            if (d.get('file_id') and cid_s is not None
                    and d.get('message_id') is not None):
                with self.lock:
                    if len(self.media_index) >= MEDIA_INDEX_CAP:
                        self.media_index.pop(next(iter(self.media_index)))
                    self.media_index[
                        f'{cid_s}:{d["message_id"]}'] = d['file_id']
            # Жёсткий потолок inbox (count + МБ): достигли — не
            # записываем в inbox (старые сохраняются); счётчик — в
            # agent status (dropped). Проверка ДО транскрипции: если
            # история чата выключена, отброшенное голосовое не тратит
            # скачивание/распознавание (итоговая — под lock при
            # записи). История чата пишется НЕЗАВИСИМО от ёмкости
            # inbox (постоянный аудит; HARNESS.md «Персистентная
            # история чата») — при выключенной истории поведение как
            # раньше
            line_b = len(json.dumps(d, ensure_ascii=False).encode('utf-8')) + 1
            room = self._room(line_b)
            if not room and self._chathistory is None:
                with self.lock:
                    self.dropped += 1
                continue
            # Администраторы: машинно-проверяемый маркер автора —
            # author_id приходит из Telegram (в тексте подделать нельзя);
            # LLM исполняет команды только по admin:true
            d['admin'] = aid_s in self.admins_set
            # Источник пересылки (запрос владельца 2026-12-22): Bot
            # API для user-пересылок чат/номер оригинала не отдаёт —
            # демон добирает их из user-сессии (MTProto видит полный
            # заголовок): forward_chat/forward_mid — чтобы операции
            # (react и пр.) шли на оригинал, а не на копию в чате.
            # Не удалось — честная пометка forward_source (модель не
            # спутает копию с оригиналом)
            if d.get('forwarded') and 'forward_mid' not in d:
                self._resolve_forward_source(d)
            # Стоп-слово (решение владельца, 2026-12-17): текст сообщения
            # админа начинается со стоп-слова → флаг прерывания + жёсткое
            # прерывание сессии OpenCode (в фоне). Само сообщение записывается
            # в inbox как обычно — флаг доедет квитанцией следующего poll/wait
            consumed = False          # п95: /ok /cancel / кнопка задачи
            if d['admin']:
                self._check_interrupt(d)
                consumed = self._confirm_resolve(d)
            elif d.get('chat_type') == 'private':
                # /stop пользователя (решение владельца 2026-12-22):
                # в личном чате стоп-слово работает у любого — только
                # жёсткое прерывание, chat-scoped (рвёт ход СВОЕГО
                # чата); soft-флаг (квитанция poll/wait) — только
                # админ. В группах — только админ (как раньше)
                self._check_interrupt(d, soft=False)
            if d.get('media') == 'voice':
                res = _agent_voice_transcript(self.ctx, d)
                if res:
                    if res.get('text'):
                        d['transcript'] = res['text']
                    if res.get('error'):
                        d['transcript_error'] = res['error']
            # История чата (HARNESS.md «Персистентная история чата»,
            # решение владельца 2026-12-19): постоянный аудит всех
            # сообщений, прошедших фильтры (белый список, баны), —
            # переживает рестарт демона и /wipe; пишется независимо
            # от ёмкости inbox. Ошибка записи — warning внутри
            # хранилища: конвейер жив. Гейт — harness_enabled (стор
            # создаётся только при включённом харнесу; читатель — LLM).
            # Исключение (п73.2, условия Telegram API 1.4): ttl-
            # сообщения не персистим — локальная копия не должна
            # переживать удаление на сервере (в памяти/ходе видны)
            if self._chathistory is not None and not d.get('ttl'):
                self._chathistory.record(d)
            if consumed:
                # п95: команда поглощена механизмом подтверждения —
                # в inbox не кладём и ход не запускаем (в истории
                # чата запись осталась — аудит)
                continue
            if room:
                with self.lock:
                    if not self._room(line_b):
                        self.dropped += 1
                    else:
                        self.inbox.append(d)
                        self.inbox_bytes += line_b
                        self.received += 1
                        self.cond.notify_all()
            else:
                with self.lock:
                    self.dropped += 1
            # Харнес получает сообщение независимо от ёмкости inbox:
            # inbox — аудит, харнес — ответ. Выключен — harness None,
            # поведение демона как раньше
            if self.harness is not None:
                if self._group_addressed(d):
                    self._harness_enqueue(cid_s, d)
                else:
                    # п68: групповое сообщение не адресовано боту — ход
                    # не запускается (запись inbox остаётся — аудит)
                    self.log.info('harness: чат=%s сообщение=%s не '
                                  'адресовано боту — пропуск',
                                  cid_s, d.get('message_id'))
        if new > 0:
            # п53 ч.2: граница батча — offset консистентен (весь батч
            # обработан), сохраняем: крэш между батчами не оставит
            # обработанные апдейты неподтверждёнными (повторная
            # доставка на старте закрыта)
            self._persist_offset()
        return new

    def _resolve_forward_source(self, d):
        """Источник пересылки (запрос владельца 2026-12-22; фикс
        v1.48.180 — живой кейс: Bot API нумерует сообщения личного
        чата иначе, чем user-сессия, и поиск по id в личке всегда
        пуст).

        Личный чат — локальное зеркало, ноль API: оригинал ищется в
        chat_history по тексту и дате (_resolve_forward_private_
        mirror); заголовок user-сессии для user-пересылок чат/номер
        оригинала не несёт (только автор — схема MessageFwdHeader).

        Группы/каналы — user-сессия (Bot API id == MTProto peer id):
        messageFwdHeader (user_api.resolve_forward; каналы Bot API
        часто отдаёт сразу — forward_origin type=channel, их _agent_msg
        берёт без резолва).

        Итог — в полях записи: forward_chat/forward_mid при успехе;
        forward_source='не определён' при неудаче — честная пометка
        для модели, чтобы она не приняла копию за оригинал.
        Вызывается из _process_updates (главный поток опроса)."""
        if d.get('chat_type') == 'private':
            self._resolve_forward_private_mirror(d)
            return
        api = self.user_api
        if api is None:
            d['forward_source'] = 'не определён'
            return
        chat_id = d.get('chat_id')
        try:
            res = api.resolve_forward(chat_id, d.get('message_id'))
        except Exception as e:
            self.log.warning('пересылка: резолв источника не удался '
                             'чат=%s сообщение=%s: %s',
                             d.get('chat_id'), d.get('message_id'), e)
            res = None
        if res is None:
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: источник не определён чат=%s '
                          'сообщение=%s (запрос не выполнен)',
                          d.get('chat_id'), d.get('message_id'))
            return
        # структура заголовка — в лог (пересылки редки; диагностика
        # маппинга источников — фикс извлечения 2026-12-22)
        self.log.info('пересылка: заголовок чат=%s сообщение=%s: %s',
                      d.get('chat_id'), d.get('message_id'),
                      res.get('detail'))
        if res.get('chat_id') is not None \
                and res.get('message_id') is not None:
            d['forward_chat'] = res['chat_id']
            d['forward_mid'] = res['message_id']
            self.log.info('пересылка: источник определён чат=%s '
                          'сообщение=%s — оригинал чат=%s сообщение=%s',
                          d.get('chat_id'), d.get('message_id'),
                          res['chat_id'], res['message_id'])
        else:
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: источник не определён чат=%s '
                          'сообщение=%s', d.get('chat_id'),
                          d.get('message_id'))

    def _resolve_forward_private_mirror(self, d):
        """Оригинал пересылки личного чата — через локальное зеркало
        (ноль API; фикс v1.48.180, решение владельца 2026-12-22).

        Bot API нумерует сообщения личного чата иначе, чем user-сессия
        (живой кейс 2026-12-22: 4 пары одних сообщений #1783 ↔ #183974,
        #1788 ↔ #184011) — поиск в user-сессии по id Bot API всегда
        пуст. Оригинал — в зеркале (chat_history): в записи есть
        forward_date — дата оригинала (проверено на живых тестах:
        Δt=0 сек). Поиск: точное совпадение текста + дата в ±окне сек +
        исключить чат, где пересылка + account='user' (MTProto id —
        реакция идёт через user-сессию) + не удалённое. Медиа без
        текста — совпадение по типу медиа. Строгая уникальность:
        ровно одно совпадение — иначе честная «не определён» (демон не
        угадывает). Успех: forward_chat/forward_mid; автор — из записи
        зеркала (автор ОРИГИНАЛА; Bot API forward_author при hidden_user
        недостоверен — показывал имя переславшего), перезаписывает его."""
        store = getattr(self, '_chathistory', None)
        fdate = d.get('forward_date')
        text = d.get('text')
        media = d.get('media')
        if store is None or fdate is None or (not text and not media):
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: зеркало — поиск не выполнен '
                          'чат=%s сообщение=%s (нет зеркала/даты/'
                          'контента)', d.get('chat_id'),
                          d.get('message_id'))
            return
        try:
            rows = store.search(
                query=text or None,
                since=int(fdate) - FORWARD_MIRROR_WINDOW_SEC,
                until=int(fdate) + FORWARD_MIRROR_WINDOW_SEC,
                limit=FORWARD_MIRROR_SEARCH_LIMIT)
        except Exception as e:
            self.log.warning('пересылка: зеркало — поиск не удался '
                             'чат=%s сообщение=%s: %s',
                             d.get('chat_id'), d.get('message_id'), e)
            rows = None
        cands = []
        for row in rows or ():
            try:
                _date, cid, mid, author, deleted_at, rec_json, _id = row
            except Exception:
                continue
            if deleted_at is not None:
                continue          # удалённое — реакция не поставить
            if str(cid) == str(d.get('chat_id')):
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
        if len(cands) != 1:
            d['forward_source'] = 'не определён'
            self.log.info('пересылка: зеркало — оригинал не найден '
                          'чат=%s сообщение=%s (совпадений=%d)',
                          d.get('chat_id'), d.get('message_id'),
                          len(cands))
            return
        cid, mid, author = cands[0]
        d['forward_chat'] = str(cid)
        d['forward_mid'] = int(mid)
        d['forward_author'] = author or None
        self.log.info('пересылка: зеркало — оригинал найден чат=%s '
                      'сообщение=%s автор=%s', cid, mid, author)

    def _room(self, line_b):
        """Есть ли место в inbox для нового сообщения (жёсткий потолок).

        Count-лимит (inbox_max_messages) — по НЕПРОЧИТАННЫМ; МБ-лимит
        (inbox_max_mb) — по приблизительному объёму. ≤0 — лимит выключен.
        Вызывать под lock (или без — проверочный вызов до транскрипции).
        """
        cnt_lim = self.cfg.inbox_max_messages
        mb_lim = self.cfg.inbox_max_mb
        if not (cnt_lim or mb_lim):
            return True
        if cnt_lim:
            unread = max(0, len(self.inbox)
                         - min(self.cursor, len(self.inbox)))
            if unread >= cnt_lim:
                return False
        if mb_lim and self.inbox_bytes + line_b > mb_lim * 1024 * 1024:
            return False
        return True

    def _spam_ok(self, author):
        """п20: проверка частоты сообщений одного автора (окно 60 с).

        True — сообщение разрешено (метка времени записана); False —
        лимит превышен (отбрасывается вызывающим; метка НЕ записывается,
        окно остаётся полным, пока старые метки не выпадут).
        spam_max_per_min — None — лимит выключен (всегда True).
        """
        limit = self.cfg.spam_max_per_min
        if not limit:
            return True
        now = time.time()
        with self.lock:
            win = self.spam_windows.get(author)
            if win is None:
                win = self.spam_windows[author] = deque()
            while win and now - win[0] >= 60.0:
                win.popleft()
            if len(win) >= limit:
                return False
            win.append(now)
            return True

    # ---- прерывание размышления агента ----------------------------------------

    def _check_interrupt(self, d, soft=True):
        """Стоп-слово: флаг прерывания (решение владельца,
        2026-12-17) + жёсткое прерывание хода харнеса (п50, решение
        владельца 2026-12-21).

        Триггер: текст сообщения (новое или правка) начинается со
        стоп-слова из конфига (agent_interrupt_words; регистр не
        важен, пробелы отбрасываются). Сообщение записывается в
        inbox как обычно; флаг доезжает до агента квитанцией
        следующего poll/wait (поле interrupt) и там потребляется.
        Жёсткое прерывание (п50) — только если стоп-слово прилетело
        из чата АКТИВНОГО хода харнеса (решение владельца:
        прерывание не должно трогать чужой ход): событие
        _harness_stop (чекпоинты цикла), разрыв блокирующего вызова
        модели (LLMAbort) и убийство дерева shell/python-процесса
        (kill_live_procs). История хода откачивается к mark, в чат
        уйдёт квитанция «⏹ Ход прерван…». Фича жёсткого прерывания
        сессии opencode удалена (решение владельца, 2026-12-21:
        больше не нужна).

        soft — soft-флаг (поле interrupt квитанции poll/wait):
        только админ (решение владельца 2026-12-22: /stop
        пользователя в личном чате — жёсткое прерывание без
        soft-флага; чужой стоп не должен дёргать квитанцию
        CLI-агента)."""
        text = (d.get('text') or '').strip().lower()
        if not text:
            return
        words = self.cfg.agent_interrupt_words
        hit = next((w for w in words if text.startswith(w)), None)
        if hit is None:
            return
        info = {'word': hit, 'at': time.time(),
                'chat_id': d.get('chat_id'),
                'message_id': d.get('message_id')}
        with self.lock:
            if soft:
                self.interrupt = True
                self.interrupt_info = info
                self.cond.notify_all()
            # п50: жёсткое прерывание — чат /stop == чат активного
            # хода? (_harness_turn_chat ставит воркер в начале хода;
            # идентификаторы — строки)
            cid_i = (str(info['chat_id'])
                     if info['chat_id'] is not None else None)
            hard = (self.harness is not None and cid_i is not None
                    and self._harness_turn_chat == cid_i)
        if hard:
            self._harness_stop.set()
            abort = self._harness_abort
            if abort is not None:
                abort.fire()    # разрыв блокирующего вызова модели
            n_kill = harness_tools.kill_live_procs()   # shell/code-дерево
            # п95: жёсткий /stop снимает и задачу на подтверждение —
            # воркер висит на Event.wait, чекпоинты ему не светят
            self._confirm_cancel(hit)
            self.log.info('interrupt: жёсткое прерывание хода чат=%s '
                          'shell-процессов убито=%s', cid_i, n_kill)
        self.log.info('interrupt: слово=%r author_id=%s message_id=%s',
                      hit, d.get('author_id'), d.get('message_id'))

    def _harness_interrupted(self):
        """Чекпоинт-колбэк харнеса (п50): активный ход прерван —
        /stop админа из чата хода. True — прервать. Событие
        chat-scoped: ставится только при совпадении чата (см.
        _check_interrupt), сбрасывается в начале хода (_harness_turn).
        """
        return self._harness_stop.is_set()

    # ---- задачи на подтверждение (п95) ---------------------------------------

    def _confirm_chat(self):
        """Чат подтверждения: личка первого админа (в личке chat_id
        == id пользователя; решение владельца 2026-12-22: конфиг-ключа
        нет — выводим по ID админа). None — админы не настроены
        (фича невыполнима: подтверждение пропускается с warning)."""
        return self.admins[0] if self.admins else None

    def _chat_label(self, chat):
        """Человекочитаемое имя чата для уведомления (п95, решение
        владельца 2026-12-22: сырой id ничего не говорит): getChat —
        группа/канал: title, личка: first_name; @username — по
        наличию («Принц (@elqelinho)»). Кэш: имена стабильны, getChat
        не долбить на каждый send; кэшируется и отказ. Сбой (сеть,
        нет доступа, бот не знает чат) — None: вызов покажет сырой
        id (best effort — уведомление не роняем)."""
        key = str(chat)
        cache = getattr(self, '_chat_labels', None)
        if cache is None:
            cache = self._chat_labels = {}
        if key in cache:
            return cache[key]
        label = None
        try:
            data = self.api.get_chat(key) or {}
            name = data.get('title') or data.get('first_name')
            if name:
                label = str(name)
                uname = data.get('username')
                if uname:
                    label += f' (@{uname})'
        except Exception:
            pass    # best effort: имя декоративно, id достаточно
        cache[key] = label
        return label


    def _confirm_exempt(self, chat):
        """Освобождение: целевой чат — личка админа (группы не
        освобождаются: ID групп отрицательные, с ID админа не
        совпадут)."""
        return str(chat) in self.admins_set

    def _confirm_request(self, kind, chat, preview, section='Текст'):
        """Задача на подтверждение: уведомление в чат подтверждения
        (кнопки ✅ Ок / ❌ Отмена — решение владельца 2026-12-22;
        section — заголовок блока содержимого: Текст/Медиа/
        Пересылка/Копия; None — без заголовка, превью идёт сразу
        после «В чат:» — правка владельца 2026-12-22 для schedule)
        + ожидание до потолка (harness.confirm_timeout;
        0 — вечно). Вызывается из worker-потока (ход харнеса) —
        блокирует вызов инструмента; резолвит поток опроса
        (_confirm_resolve), жёсткий /stop — _confirm_cancel.
        Возврат: 'ok' | 'cancel' | 'timeout'; 'ok' также при
        отсутствии админов (фича пропущена с warning)."""
        confirm_chat = self._confirm_chat()
        if confirm_chat is None:
            self.log.warning('confirm: админы не настроены — '
                             'подтверждение пропущено (kind=%s)', kind)
            return 'ok'
        timeout = float(self.cfg.harness_confirm_timeout)
        self.log.info('confirm: задача kind=%s чат=%s превью=%d симв.',
                      kind, chat, len(preview))
        ev = threading.Event()
        task = {'kind': kind, 'chat': str(chat), 'event': ev,
                'result': None, 'msg_chat': str(confirm_chat),
                'msg_id': None}
        with self.lock:
            self._confirm = task
        body = (preview if len(preview) <= CONFIRM_PREVIEW_CHARS
                else preview[:CONFIRM_PREVIEW_CHARS] + '…')
        # Имя чата — человекочитаемое (решение владельца 2026-12-22:
        # сырой id ничего не говорит о пункте назначения); сбой
        # getChat — сырой id. Строки-подсказки /ok /cancel в
        # уведомлении нет (решение владельца 2026-12-22: шум —
        # кнопки самодостаточны; команды /ok /cancel работают)
        chat_label = self._chat_label(chat) or str(chat)
        if section:
            note = (f'⏳ Задача на подтверждение: {kind}\n'
                    f'В чат: {chat_label}\n'
                    f'{section}:\n{body}')
        else:
            # без заголовка блока (правка владельца 2026-12-22:
            # schedule — первое «Задание:» убрано, превью со своей
            # структурой идёт сразу после «В чат:»)
            note = (f'⏳ Задача на подтверждение: {kind}\n'
                    f'В чат: {chat_label}\n'
                    f'{body}')
        try:
            # reply_markup — JSON-строка (транспорт call — urlencode,
            # dict ушёл бы repr'ом; стиль commands.py --kb)
            sent = self.api.send_message(
                confirm_chat, note,
                reply_markup=json.dumps(
                    {'inline_keyboard': [[
                        {'text': '✅ Ок',
                         'callback_data': CONFIRM_OK_DATA},
                        {'text': '❌ Отмена',
                         'callback_data': CONFIRM_CANCEL_DATA},
                    ]]}, ensure_ascii=False))
            with self.lock:
                if self._confirm is task:
                    task['msg_id'] = (sent or {}).get('message_id')
        except TelegramError as e:
            with self.lock:
                if self._confirm is task:
                    self._confirm = None
            raise CommandError(f'не удалось уведомить владельца: {e}')
        if timeout > 0:
            timed_out = not ev.wait(timeout)
        else:
            ev.wait()
            timed_out = False
        with self.lock:
            result = task['result']
            if result is None:
                result = 'timeout' if timed_out else 'cancel'
                task['result'] = result
            if self._confirm is task:
                self._confirm = None
        if result == 'timeout':
            # кнопки гасятся и по таймауту (запрос владельца
            # 2026-12-22): задача протухла, жать уже нечего
            self._drop_confirm_kbd(task['msg_chat'], task['msg_id'])
        self.log.info('confirm: задача kind=%s чат=%s исход=%s',
                      kind, chat, result)
        return result

    def _confirm_resolve(self, d):
        """Резолв задачи на подтверждение (поток опроса; вызывается
        для сообщений админа). True — сообщение/нажатие поглощено
        механизмом (в inbox не кладётся и ход не запускает).
        Источники: текст /ok /cancel (точное совпадение после
        strip/lower) или кнопка (callback data confirm:ok /
        confirm:cancel). Просроченное нажатие (задачи нет) —
        поглощается молча (шум в inbox не нужен); чужие кнопки и
        /ok /cancel без задачи — как прежде (обычная обработка).
        После резолва кнопкой или текстом кнопки сообщения
        подтверждения гасятся (запрос владельца 2026-12-22: после
        нажатия обе исчезают); просроченное нажатие — гасит по
        id из самого колбэка."""
        data = str(d.get('data') or '')
        if data:
            if not data.startswith(CONFIRM_PREFIX):
                return False            # чужая кнопка — как прежде
            with self.lock:
                task = self._confirm
                if task is None:
                    drop = (d.get('chat_id'), d.get('message_id'))
                else:
                    task['result'] = ('ok' if data == CONFIRM_OK_DATA
                                      else 'cancel')
                    task['event'].set()
                    drop = (task.get('msg_chat'), task.get('msg_id'))
            self._drop_confirm_kbd(*drop)
            return True
        text = (d.get('text') or '').strip().lower()
        if text not in ('/ok', '/cancel'):
            return False
        with self.lock:
            task = self._confirm
            if task is None:
                return False            # задачи нет — обычный текст
            task['result'] = 'ok' if text == '/ok' else 'cancel'
            task['event'].set()
            drop = (task.get('msg_chat'), task.get('msg_id'))
        self._drop_confirm_kbd(*drop)
        return True

    def _drop_confirm_kbd(self, chat_id, message_id):
        """Снять кнопки подтверждения (запрос владельца
        2026-12-22): пустая inline-клавиатура — обе кнопки
        исчезают, текст сообщения остаётся. Best-effort: сбой не
        фатален (задача уже решена/протухла), отметка в лог."""
        if chat_id is None or message_id is None:
            return
        try:
            self.api.edit_message_reply_markup(chat_id, message_id)
        except TelegramError as e:
            self.log.info('confirm: кнопки не сняты чат=%s msg=%s: %s',
                          chat_id, message_id, e)

    def _confirm_cancel(self, word):
        """Снять задачу на подтверждение (жёсткий /stop, п95):
        воркер висит на Event.wait — чекпоинты харнеса ему не
        светят, событие ставится напрямую."""
        with self.lock:
            # getattr: голые демоны тестов (__new__ без __init__) —
            # паттерн shutdown() (_mcp); у реального демона атрибут
            # всегда есть (__init__)
            task = getattr(self, '_confirm', None)
            if task is None:
                return
            task['result'] = 'cancel'
            task['event'].set()
        self.log.info('confirm: задача снята жёстким /stop (%s)', word)

    # ---- поддержание индикатора и очередь отложенной отправки ------------------

    def _typing_raise(self, msgs):
        """Best-effort «печатает…» для чатов из сообщений (poll/wait --typing).

        Индикатор поднимается только по явному флагу вызывающей стороны:
        сообщение принято в работу. Ошибка sendChatAction не фатальна —
        счётчик поднятого попадает в квитанцию (typing).
        """
        raised = 0
        for cid in dict.fromkeys(m.get('chat_id') for m in msgs
                                 if m.get('chat_id') is not None):
            try:
                self.api.send_chat_action(cid)
                raised += 1
            except TelegramError:
                pass
        return raised

    def _typing_tick(self):
        """Поддержание «печатает…» (вызывается каждый виток).

        Пока окно «взято в работу, но ещё не отвечено» активно (cursor
        прошёл сообщения после метки ответа) — продлевает индикатор раз
        в AGENT_TYPING_REFRESH секунд; потолок AGENT_TYPING_CAP страхует
        от вечного тления, если ответа не будет. Состояние времени — в tk.
        """
        with self.lock:
            active = (len(self.inbox) > self.sent_lines
                      and self.cursor > self.sent_lines)
            chats = []
            if active:
                for m in self.inbox[self.sent_lines:]:
                    cid = m.get('chat_id')
                    if cid is not None and cid not in chats:
                        chats.append(cid)
        now = time.time()
        if not active:
            self.tk['since'] = None
            return
        if self.tk['since'] is None:
            self.tk['since'] = now
        if now - self.tk['since'] >= AGENT_TYPING_CAP:
            return
        if now - self.tk['last_fire'] < AGENT_TYPING_REFRESH:
            return
        self.tk['last_fire'] = now
        for cid in chats:
            try:
                self.api.send_chat_action(cid)
            except TelegramError:
                pass

    def _queue_tick(self):
        """Очередь отложенной отправки: отправить наступившее (виток).

        Ошибка отправки — tries+=1 и повтор через минуту; после трёх
        попыток запись получает поле error и больше не пробуется (видно
        в agent status). Отправленные записи уходят из очереди.
        """
        now = time.time()
        with self.lock:
            todo = [r for r in self.queue
                    if not r.get('error') and r.get('send_at', 0) <= now]
        done = set()
        for rec in todo:
            if 'chat' not in rec or 'text' not in rec:
                rec['error'] = 'запись очереди повреждена'
                done.add(id(rec))
                continue
            try:
                msg = self.api.send_message(rec['chat'], rec['text'],
                                            **rec.get('kwargs', {}))
                done.add(id(rec))
                self._log_sent(rec['chat'], msg, rec['text'], 'queue',
                               (rec.get('kwargs') or {}).get('reply_to'))
            except TelegramError:
                rec['tries'] = rec.get('tries', 0) + 1
                if rec['tries'] >= 3:
                    rec['error'] = f'не отправлено за {rec["tries"]} попыток'
                else:
                    rec['send_at'] = now + 60
        if done:
            with self.lock:
                self.queue = [r for r in self.queue if id(r) not in done]

    def _schedule_tick(self):
        """Планировщик заданий (п29 v1 + п54 v2): наступившие →
        действие по типу задания.

        type='text' (напоминание, v1) — текст в чат с пометкой
        SCHED_TEXT_MARK («[по расписанию]»): админ и модель (через
        контекст ответа) видят, что сообщение инициировано
        планировщиком. type='task' (задача для харнеса, v2) —
        _schedule_task: событие «[scheduled] Задача: …» в очередь
        харнеса чата (автономный ход, HARNESS.md «Версия 2»).

        Статус задания меняется при тике (до отправки — иначе при
        сбое сети интервал зациклится на каждом витке); результат
        доставки — confirm_delivered: ok — разовое уходит в fired
        (TTL-чистка в планировщике), сбой — задание остаётся активным
        (разовое повторится на следующем тике; интервал — when уже
        сдвинут, повтор через интервал, не шквал)."""
        if self.scheduler is None:
            return
        try:
            fired = self.scheduler.tick()
        except Exception as e:
            self.log.error('планировщик: сбой тика: %s', e)
            return
        for rec in fired:
            try:
                if rec.get('type') == 'task':
                    self._schedule_task(rec)
                    continue
                marked = SCHED_TEXT_MARK + rec['text'] + _sched_late_note(rec)
                kwargs, need_md = self._md_kwargs({})
                msg = self.api.send_message(
                    rec['chat'], self._md_text(marked, need_md),
                    **kwargs)
                self.scheduler.confirm_delivered(rec['id'], True)
                self._log_sent(rec['chat'], msg, marked, 'schedule')
                self.log.info('планировщик: сработало задание %s '
                              'chat=%s', rec['id'], rec['chat'])
            except Exception as e:   # сеть/формат — задание не роняет
                # виток; confirm(False) вернёт разовое в активные
                self.log.error('планировщик: не отправлено задание %s: %s',
                               rec['id'], e)
                try:
                    self.scheduler.confirm_delivered(rec['id'], False)
                except Exception:
                    pass

    def _counter_tick(self):
        """Периодическое сохранение счётчиков токенов (п92, владелец
        2026-12-22): каждые harness.counter_update_interval минут
        (дефолт 30; 0 — выключено). Помимо shutdown: жёсткое
        убийство демона теряет расход с последнего сохранения —
        решение владельца принято осознанно."""
        h = getattr(self, 'harness', None)
        if h is None or not h.usage_path:
            return
        interval = self.cfg.harness_counter_update_interval * 60
        if interval <= 0:
            return
        now = time.time()
        if now - self._last_counter_save < interval:
            return
        self._last_counter_save = now
        h.persist_usage()

    def _schedule_task(self, rec):
        """Задание-задача (п54 v2): событие → очередь харнеса чата.

        Put ПРЯМОЙ в очередь (мимо _harness_enqueue): занятый ход чата
        не прерывается и не драйвится steering'ом — событие ждёт
        конца текущего хода и становится следующим автономным ходом
        (решение владельца 2026-12-21, п54 п.5; в отличие от
        steering, в активный ход событие не внедряется). Ход
        админский (admin=True): задачу создал админ (CLI/инструмент),
        исполнять её надо инструментами.

        Фолбэк (решение владельца 2026-12-21, п54 п.d): харнес
        выключен — текст в чат как напоминание + warning. При
        текущей конструкции ветка недостижима (планировщик
        создаётся только при harness_enabled — __init__) — страховка
        на случай расхождения гейтов."""
        text = SCHED_TASK_MARK + rec['text'] + _sched_late_note(rec)
        if self.harness is None:
            self.log.warning('планировщик: харнес выключен — задание-'
                             'задача %s уходит в чат как текст '
                             '(фолбэк)', rec['id'])
            kwargs, need_md = self._md_kwargs({})
            msg = self.api.send_message(
                rec['chat'], self._md_text(text, need_md), **kwargs)
            self.scheduler.confirm_delivered(rec['id'], True)
            self._log_sent(rec['chat'], msg, text, 'schedule')
            return
        self._harness_q.put((str(rec['chat']), {
            'text': text,
            'admin': True,
            'author_id': str(rec['chat']),   # ID — строки (2026-12-19)
            'message_id': None,
            'date': time.time()}))
        self.scheduler.confirm_delivered(rec['id'], True)
        self.log.info('планировщик: задание-задача %s → очередь харнеса '
                      'чат=%s', rec['id'], rec['chat'])

    def _mark_sent(self):
        """Метка ответа: всё до текущей строки inbox «отвечено» —
        поддержание индикатора гаснет."""
        with self.lock:
            self.sent_lines = len(self.inbox)

    def _log_sent(self, chat, msg, text, origin, reply_to=None,
                  media=None, account=None):
        """Журнал исходящих (п43): запись при каждой УСПЕШНОЙ
        отправке; deque — старые записи вытесняются. origin — путь
        отправки (SENT_ORIGINS): по нему видно, КАК ушло сообщение.
        Текст усечён SENT_TEXT_CAP с пометкой многоточия (как у
        REPLY_TEXT_LIMIT — видно, что хвост обрезан).

        reply_to — номер цитируемого сообщения (отправка с ответ-
        цитатой); уходит в запись истории (решение владельца
        2026-12-20: исходящая запись обязана содержать цитату —
        иначе модель не видит своих ответов цитатой). RAM-кольцо
        (журнал отправлений) не меняется.

        media — тип медиа исходящей записи (send_media: photo/
        document/voice/sticker; решение владельца 2026-12-20 —
        структурный поиск по медиа, раньше был только caption/
        маркер '[фото]' в тексте). RAM-кольцо не меняется.

        account — кто отправил ('bot'|'user', авто-маршрутизация
        §5.2 rev): метка в RAM-журнале (sent) и в записи истории;
        автором записи истории для 'user' становится владелец
        аккаунта (не бот) — честное авторство в поиске.

        Дополнительно — персистентная история чата (фаза 3, решение
        владельца 2026-12-19): исходящие НЕ приходят в getUpdates
        (Telegram не отдаёт боту его собственные сообщения), поэтому
        без этой записи история была бы только входящей. Пиется
        ПОЛНЫЙ текст (кап усечения — только RAM-кольцо и выдача
        поиска); ошибки record() гасит внутри — конвейер жив."""
        full = str(text or '')
        text = full
        if len(text) > SENT_TEXT_CAP:
            text = text[:SENT_TEXT_CAP] + '…'
        rec = {'chat_id': chat,
               'message_id': (msg or {}).get('message_id'),
               'date': (msg or {}).get('date') or int(time.time()),
               'text': text,
               'origin': origin}
        if account:
            rec['account'] = account
        with self.lock:
            self.sent_log.append(rec)
        # getattr: голые демоны тестов (__new__ без __init__) —
        # паттерн shutdown() (_mcp); у реального демона атрибут
        # всегда есть (__init__)
        if getattr(self, '_chathistory', None) is not None:
            self._chathistory_record_out(chat, msg, full, origin,
                                         reply_to, media,
                                         account=account)

    def _chathistory_record_out(self, chat, msg, text, origin,
                                reply_to=None, media=None, account=None):
        """Исходящее сообщение → история чата (фаза 3). Запись —
        форма входящей (record() не меняется): автор — бот, маркер
        out: true, origin — путь отправки. Правка (origin='edit') —
        с меткой edited, как входящие правки (_agent_msg).
        reply_to — номер цитируемого сообщения (отправка с ответ-
        цитатой, решение владельца 2026-12-20): в записи поле
        reply_to; без цитаты поля нет (не None — как у входящих,
        где reply_to есть только при ответе).
        media — тип медиа (send_media, решение владельца
        2026-12-20 — структурный поиск по медиа в истории): поле
        есть только у отправки медиа; без него поля нет.
        account — кто отправил (§5.2 rev): 'user' — автором записи
        становится владелец аккаунта (id/имя из get_me, кешируется;
        сбой — автор бота), плюс поле account в записи; 'bot'/None —
        автор — бот, поля account нет.
        ID — строки (согласованность с входящими: _id_str и
        convention «ID — строки» 2026-12-19): chat от вызывающего
        может прийти числом, bot_id — число из getMe.
        Гейт (_chathistory is not None) — на вызывающем."""
        msg = msg if isinstance(msg, dict) else {}
        try:
            date = float(msg.get('date') or 0)
        except (TypeError, ValueError):
            date = 0.0
        if date <= 0:
            date = time.time()
        author_id = author = None
        if account == 'user':
            author_id, author = self._user_identity()
        if author_id is None and author is None:
            author_id, author = self._bot_identity()
        d = {'chat_id': str(chat) if chat is not None else None,
             'message_id': msg.get('message_id'),
             'author_id': str(author_id) if author_id is not None else None,
             'author': author,
             'date': date,
             'text': text,
             'out': True,
             'origin': origin}
        if account == 'user':
            d['account'] = 'user'
        if origin == 'edit':
            d['edited'] = True
        if reply_to is not None:
            d['reply_to'] = reply_to
        if media:
            d['media'] = media
        self._chathistory.record(d)

    def _user_identity(self):
        """Id + отображаемое имя владельца аккаунта (автор исходящих
        ОТ АККАУНТА в истории чата, §5.2 rev): get_me при первом
        вызове, результат кешируется (self._user_me). None при
        недоступном клиенте или сбое — запись истории без автора
        аккаунта (конвейер жив), повторная попытка на следующем
        вызове (как у _bot_identity)."""
        me = getattr(self, '_user_me', None)
        if not me:
            uapi = self._route_user_api()
            if uapi is None:
                return None, None
            try:
                me = uapi.get_me_quiet() or {}
            except Exception:
                return None, None
            if not me:
                return None, None
            self._user_me = me
        name = (str(me.get('first_name') or '').strip()
                or str(me.get('username') or '').strip())
        return me.get('id'), (name or None)

    # ---- маршрутизация харнеса (фаза 5) ---------------------------------------

    def _harness_session(self):
        """Текущая LLM-сессия хода (п56.2): один чат = одна сессия
        (ключ — id чата; сессии изолированы). None — харнес выключен
        или нет контекста хода."""
        cid = getattr(self, '_harness_chat', None)
        if cid is None or self.harness is None:
            return None
        return self.harness.sessions.get(cid)

    def _harness_cwd(self):
        """Рабочая директория текущего хода (п56.2): живёт в сессии
        (Session.workdir), меняется инструментом cd; дефолт — из
        конфига (harness.workdir)."""
        session = self._harness_session()
        if session is not None and session.workdir:
            return session.workdir
        return self.cfg.harness_workdir


    def _harness_tool(self, name, arguments):
        """Вызов инструмента моделью: имя → op демона, MCP-тул
        (mcp__сервер__тул, план «MCP», фаза 3), файлово-оболочечный
        инструмент (модуль harness_tools) или веб-инструмент
        (webfetch/websearch, п48). Безопасность — как у сокет-
        протокола: проверка набора символов + белый список (вне
        subset админских инструментов модель не имеет доступа:
        poll/wait/stop и прочее); MCP-имена динамические — ветка
        стоит ДО обоих гейтов, диспетчеризация по реестру менеджера;
        файловые/оболочные — по всей системе (относительные пути — от
        harness.workdir); веб-поиск — под дневным потолком
        (_web_search_budget). Ошибка — исключение: харнес превратит
        его в строку для модели, цикл не падает."""
        op = str(name or '').strip()
        if op.startswith(MCP_TOOL_PREFIX):
            # MCP (HARNESS.md «MCP: план поддержки», фаза 3): имена
            # тулов серверов динамические — в статический белый
            # список ниже не попадут никогда; диспетчеризация — по
            # реестру менеджера. Только админ (страж как у cd).
            mgr = getattr(self, '_mcp', None)
            if mgr is None:
                raise CommandError(f'неизвестный инструмент: {name}')
            if not getattr(self, '_harness_is_admin', False):
                raise CommandError(
                    'MCP-инструменты доступны только администратору')
            return mgr.call(op, arguments,
                            chat_id=getattr(self, '_harness_chat', None))
        if not op or not all(c.isalnum() or c == '_' for c in op):
            raise CommandError(f'неизвестный инструмент: {name!r}')
        if op not in HARNESS_TOOL_NAMES:
            raise CommandError(f'инструмент модели недоступен: {op}')
        req = arguments if isinstance(arguments, dict) else {}
        if op in ('send', 'pin', 'unpin', 'pinned') and 'chat' not in req:
            # п68/п70: нет chat — текущий чат хода (страховка: модель
            # знает текущий чат из контекста и может не указывать id)
            cur = getattr(self, '_harness_chat', None)
            if cur is None:
                raise CommandError(f'{op}: нет chat и нет контекста '
                                   'текущего чата')
            req = dict(req)
            req['chat'] = cur
        if op in harness_tools.TOOL_NAMES:
            if op == 'cd':
                # п56: смена рабочей директории — только админ
                # (решение владельца 2026-12-18). Админ-ход
                # гарантирован: неадмин получает промпт без
                # инструментов (harness.handle), но проверяем явно.
                # п56.2: смена живёт в сессии — сессии изолированы
                # (один чат = одна сессия).
                if not getattr(self, '_harness_is_admin', False):
                    raise CommandError(
                        'cd доступен только администратору')
                session = self._harness_session()
                new_wd = harness_tools.cd_workdir(
                    req, self._harness_cwd(),
                    chat_id=getattr(self, '_harness_chat', None))
                if session is not None:
                    session.workdir = json.loads(new_wd)['workdir']
                return new_wd
            return harness_tools.execute(
                op, arguments, self._harness_cwd(),
                chat_id=getattr(self, '_harness_chat', None),
                shell_exe=self.cfg.harness_shell,
                read_line_limit=self.cfg.harness_read_line_limit,
                store=self.snapshots,
                diff_context=self.cfg.harness_edit_diff_context,
                diff_enabled=self.cfg.harness_edit_diff)
        if op in harness_tools.WEB_TOOL_NAMES:
            if op == 'websearch':
                if not self._web_search_budget.allowed():
                    raise CommandError(
                        'дневной потолок websearch исчерпан '
                        f'({self._web_search_budget.used_today()}/'
                        f'{self._web_search_budget.cap}) — сообщи '
                        'владельцу')
                # Попытка учитывается сразу (включая упавшие —
                # наблюдаемость, как расход токенов у админа)
                self._web_search_budget.add()
            return harness_tools.web_execute(
                op, arguments,
                provider=self.cfg.harness_websearch_provider,
                api_key=self.cfg.harness_websearch_api_key,
                fetch_max_chars=self.cfg.harness_webfetch_max_chars,
                chat_id=getattr(self, '_harness_chat', None))
        if op in ('send', 'send_media', 'forward', 'send_later'):
            # п95: задача на подтверждение (решение владельца
            # 2026-12-22: все доставочные тулы — send/send_media/
            # forward/send_later; send_later подтверждается при
            # постановке в очередь; op_* — прямой путь CLI)
            return self._harness_confirm_dispatch(op, req)
        if op == 'schedule':
            # п95: подтверждение — только постановка задания (add;
            # решение владельца 2026-12-22); del/list — напрямую
            if str(req.get('action') or '').strip().lower() == 'add':
                return self._harness_confirm_dispatch('schedule', req)
        if op == 'save_media':
            # п58.2: картинка текущего сообщения → файл на диске
            # (ветка демона, не harness_tools: нужны байты хода)
            return self._harness_save_media(req)
        fn = getattr(self, 'op_' + HARNESS_TOOL_OP_ALIAS.get(op, op),
                     None)
        if fn is None or not callable(fn):
            raise CommandError(f'неизвестный инструмент: {op}')
        return fn(req)

    def _harness_send(self, req):
        """send-тул с задачей на подтверждение (п95): делегат
        единого гейта _harness_confirm_dispatch. CLI agent send —
        op_send напрямую (без подтверждения)."""
        return self._harness_confirm_dispatch('send', req)

    def _harness_confirm_dispatch(self, op, req):
        """Гейт доставочных тулов и постановки задания (п95, решение
        владельца 2026-12-22 — после живого теста отправки фото:
        подтверждение нужно и send_media; постановка задания —
        решение владельца 2026-12-22): целевой чат и превью по тулу.
        send/send_later — текст; send_media — тип/файл/подпись;
        forward — номер/источник (человекочитаемое имя, если
        резолвится); schedule — инструкция + время. Чата нет — op
        сам честно донесёт об ошибке (спрашивать нечего).
        Освобождение (личка админа) — только доставочные тулы;
        schedule add подтверждается всегда (решение владельца
        2026-12-22)."""
        if op in ('send', 'send_later'):
            chat = req.get('chat')
            section, preview = 'Текст', req.get('text') or ''
        elif op == 'send_media':
            chat = req.get('chat')
            section, preview = 'Медиа', self._media_preview(req)
        elif op == 'schedule':
            # chat — как в op_schedule: req.chat или чат текущего
            # хода; нигде нет — op сам честно донесёт об ошибке
            chat = (str(req.get('chat') or '').strip()
                    or str(getattr(self, '_harness_chat', '')
                           or '').strip()) or None
            # без заголовка блока (правка владельца 2026-12-22:
            # первое «Задание:» убрано — в превью уже есть своя
            # структура: Имя/Когда/Задание)
            section, preview = None, self._schedule_preview(req)
        else:                                    # forward
            chat = req.get('to')
            section = ('Копия'
                       if str(req.get('mode') or 'forward') == 'copy'
                       else 'Пересылка')
            preview = self._forward_preview(req)
        if chat is None:
            return getattr(self, f'op_{op}')(req)
        if not self.cfg.harness_confirm:
            return getattr(self, f'op_{op}')(req)
        if op != 'schedule' and self._confirm_exempt(chat):
            # освобождение — личка админа (доставочные тулы);
            # schedule НЕ освобождается: решение владельца
            # 2026-12-22 — вызов add сам всегда подтверждается
            # (задача — не ответ владельцу, а автономное действие
            # в будущем)
            return getattr(self, f'op_{op}')(req)
        outcome = self._confirm_request(op, chat, preview,
                                        section=section)
        if outcome == 'ok':
            return getattr(self, f'op_{op}')(req)
        if outcome == 'cancel':
            return 'Отменено владельцем'
        timeout = float(self.cfg.harness_confirm_timeout)
        return (f'Отменено: таймаут подтверждения ({timeout:g} с) — '
                f'владелец не ответил')

    def _media_preview(self, req):
        """Превью send_media для уведомления: тип + файл + подпись
        (п95)."""
        kind = str(req.get('kind') or '?')
        src = str(req.get('source') or '')
        name = src.replace('\\', '/').rsplit('/', 1)[-1] if src else ''
        line = kind + (f' ({name})' if name else '')
        caption = req.get('caption')
        if caption:
            line += f'\nПодпись: {caption}'
        return line

    def _forward_preview(self, req):
        """Превью forward для уведомления: номер сообщения + источник
        (п95; имя человекаочитаемое, если резолвится). Режим — в
        заголовке блока уведомления (Пересылка/Копия)."""
        frm = req.get('from')
        frm_s = ((self._chat_label(frm) or str(frm))
                 if frm is not None else '?')
        return (f'Сообщение #{req.get("mid")}\n'
                f'Откуда: {frm_s}')

    def _schedule_preview(self, req):
        """Превью schedule (add) для уведомления: имя + «Когда:» +
        инструкция (п95, правки владельца 2026-12-22: абсолютное
        время срабатывания и одноразовая ли задача или периодическая
        — относительной дельты мало; «Когда:» — до инструкции —
        сначала WHEN, потом что делать; метка инструкции —
        «Задание:» вместо «Текст:»). Сбой парсинга — сырое
        значение параметра."""
        parts = []
        name = str(req.get('name') or '').strip()
        if name:
            parts.append(f'Имя: {name}')
        parts.append(f'Когда: {self._schedule_when_str(req)}')
        parts.append(f'Задание:\n{req.get("text") or ""}')
        return '\n'.join(parts)

    def _schedule_when_str(self, req):
        """Человекочитаемое «Когда:»: абсолютное время первого
        срабатывания + одноразовая/периодическая (п95, правка
        владельца 2026-12-22). at — дата; in — абсолютное время +
        дельта; every — первое срабатывание + расписание повтора
        (интервал или якорный). Мусор в параметре — сырое значение."""
        now = time.time()
        try:
            at_raw = str(req.get('at') or '').strip()
            in_raw = str(req.get('in') or '').strip()
            every_raw = str(req.get('every') or '').strip()
            if at_raw:
                ts = scheduler_mod.parse_at(at_raw)
                return (f'{scheduler_mod.format_when(ts)} — '
                        f'одноразовая')
            if in_raw:
                ts = now + scheduler_mod.parse_duration(in_raw)
                delta = scheduler_mod.format_delta(ts, now=now)
                tail = f' ({delta})' if delta else ''
                return (f'{scheduler_mod.format_when(ts)}{tail} — '
                        f'одноразовая')
            if every_raw:
                kw = scheduler_mod.parse_every(every_raw)
                if 'recur' in kw:
                    ts = scheduler_mod.next_recur_time(kw['recur'],
                                                       now)
                    return (f'первое {scheduler_mod.format_when(ts)}, '
                            f'затем '
                            f'{scheduler_mod.format_recur(kw["recur"])}'
                            f' — периодическая')
                interval = int(kw['interval_sec'])
                ts = now + interval
                return (f'первое {scheduler_mod.format_when(ts)}, '
                        f'затем каждые '
                        f'{scheduler_mod.format_late(interval)} — '
                        f'периодическая')
        except Exception:
            pass        # мусор в параметре — покажем сырым
        return next((str(req[k]).strip() for k in ('in', 'at', 'every')
                     if req.get(k) is not None
                     and str(req[k]).strip()), '?')

    def _harness_save_media(self, req):
        """save_media (п58.2/п58.3): картинка → файл на диске.
        Инциденты владельца 2026-12-19: №1 (п58.2) — модель видела
        картинку (vision), но «сохрани на диск» не смогла: байты
        живут только в памяти хода (п58.1), пути к файлу нет, write —
        текст. №2 (п58.3) — админ прислал картинку в одном
        сообщении, а «сохрани на диск» ответил на него отдельным:
        save_media не видел байты предыдущего хода («нет изображений
        в текущем сообщении»).

        Источник картинки (по порядку):
        1) message_id в аргументах — конкретное сообщение (номер —
           из export_records);
        2) картинка текущего хода (self._harness_media, п58.2) —
           выбор по name из метки вложения;
        3) цель ответа — если текущее сообщение есть ответ на
           картинку (d['reply_to']), байты цели докачиваются.

        Для источников 1/3 — докачка из Telegram (fetch_file/
        fetch_message — только в память, паттерн п58.1; на диск
        автоматически ничего не пишется); потолок —
        HARNESS_VISION_MAX_BYTES. Путь — _resolve (абсолютный или от
        workdir сессии), родительские каталоги создаются, прежняя
        версия — снимок (семантика write). Только админ (явная
        проверка, как у cd — неадмин и так получает промпт без
        инструментов). Ошибки — CommandError: харнес превратит в
        строку для модели, цикл не падает; аудит — client.log."""
        if not getattr(self, '_harness_is_admin', False):
            raise CommandError('save_media доступен только '
                               'администратору')
        cid = getattr(self, '_harness_chat', None)
        mid_req = req.get('message_id')
        if mid_req is not None:
            # 1) конкретное сообщение (п58.3)
            d = self._harness_inbox_record(cid, mid_req)
            if d is None:
                raise CommandError(f'сообщение {mid_req} не найдено в '
                                   'inbox — проверь номер (инструмент '
                                   'export_records)')
            if _agent_image_info(d) is None:
                raise CommandError(f'сообщение {mid_req} — не картинка, '
                                   'сохранять нечего')
            data = self._harness_fetch_image_bytes(d)
            src = f'сообщение {mid_req}'
        elif getattr(self, '_harness_media', None):
            # 2) картинка текущего хода (п58.2)
            media = self._harness_media
            name = str(req.get('name') or '').strip()
            if name:
                picked = [m for m in media if m['name'] == name]
                if not picked:
                    raise CommandError(f'нет изображения «{name}» — '
                                       'доступны: '
                                       + ', '.join(m['name'] for m in media))
            elif len(media) > 1:
                raise CommandError('в сообщении несколько изображений — '
                                   'укажи name: '
                                   + ', '.join(m['name'] for m in media))
            else:
                picked = media[:1]
            data = picked[0]['data']
            src = f'текущее сообщение ({picked[0]["name"]})'
        else:
            # 3) ответ на картинку (п58.3): байты предыдущего хода не
            # живём — докачиваем цель ответа из inbox по file_id
            cur = getattr(self, '_harness_msg', None) or {}
            rt = cur.get('reply_to')
            if rt is None:
                raise CommandError('нет изображения для сохранения: в '
                                   'текущем сообщении картинки нет, '
                                   'ответа на картинку нет — передай '
                                   'message_id (инструмент '
                                   'export_records)')
            d = self._harness_inbox_record(cid, rt)
            if d is None:
                raise CommandError(f'ответ на #{rt}: сообщение не '
                                   'найдено в inbox — сохранять нечего')
            if _agent_image_info(d) is None:
                raise CommandError(f'ответ на #{rt}: в том сообщении '
                                   'нет картинки — сохранять нечего')
            data = self._harness_fetch_image_bytes(d)
            src = f'ответ на #{rt}'
        abs_path = harness_tools._resolve(req.get('path'),
                                          self._harness_cwd())
        existed = os.path.exists(abs_path)
        snap_id = None
        if existed:
            snap_id = self.snapshots.snapshot(abs_path)
        try:
            parent = os.path.dirname(abs_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(abs_path, 'wb') as f:
                f.write(data)
        except OSError as e:
            raise CommandError(f'не удалось записать файл: {e}') from e
        self.log.info('harness save_media: чат=%s источник=%s путь=%s '
                      'байт=%s%s',
                      cid, src, abs_path, len(data),
                      f' (snapshot {snap_id})' if snap_id else '')
        word = 'Wrote' if existed else 'Created'
        tail = f' (snapshot {snap_id})' if snap_id else ''
        return f'{word} file successfully: {abs_path}{tail}'

    def _harness_inbox_record(self, cid, message_id):
        """Запись inbox по (чат, message_id) — для save_media (п58.3):
        цель ответа или явный номер сообщения. Inbox правит poll-цикл
        — поиск под lock; с конца (свежие сообщения вероятнее)."""
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            return None
        cid_s = str(cid)
        with self.lock:
            for d in reversed(self.inbox):
                if (str(d.get('chat_id')) == cid_s
                        and d.get('message_id') == mid):
                    return d
        return None

    def _harness_fetch_image_bytes(self, d):
        """Байты картинки из записи inbox: скачивание только в память
        (паттерн п58.1: bot — fetch_file по file_id, user-режим —
        fetch_message), потолок HARNESS_VISION_MAX_BYTES. Проблема —
        CommandError (строка для модели, цикл не падает)."""
        if hasattr(self.api, 'download_message'):   # user-режим
            data = self.api.fetch_message(d['chat_id'], d['message_id'])
        elif d.get('file_id'):                      # bot: file_id
            data = self.api.fetch_file(d['file_id'])
        else:
            raise CommandError('в записи нет file_id — скачивать нечего')
        if data is None:
            raise CommandError('скачивать нечего (в сообщении нет медиа)')
        if len(data) > HARNESS_VISION_MAX_BYTES:
            mib = 1024 * 1024
            raise CommandError(f'изображение слишком большое '
                               f'({len(data) // mib} МБ — потолок '
                               f'{HARNESS_VISION_MAX_BYTES // mib} МБ)')
        return data

    def _bot_names(self):
        """Имена бота для гейта адресации в группах (п68): getMe при
        первом вызове, результат кешируется (username + first_name,
        нижний регистр, с @ и без). Сбой сети/токена — None: гейт на
        это сообщение выключен (прежнее поведение), повторная попытка
        на следующем групповом сообщении."""
        if self._bot_names_cache is not None:
            return self._bot_names_cache
        try:
            me = self.api.get_me() or {}
        except Exception as e:
            self.log.warning('harness: getMe не удался — гейт адресации '
                             'в группах выключен: %s', e)
            return None
        names = set()
        for key in ('username', 'first_name'):
            n = str(me.get(key) or '').strip().lower()
            if n:
                names.add(n)
                names.add('@' + n)
        self._bot_names_cache = frozenset(names)
        return self._bot_names_cache

    def _bot_identity(self):
        """Id + отображаемое имя бота (автор исходящих в истории
        чата, фаза 3): getMe при первом вызове, результат кешируется.
        Сбой — (None, None): запись истории без автора (конвейер
        жив), повторная попытка на следующей отправке."""
        if self._bot_me is None:
            try:
                self._bot_me = self.api.get_me() or {}
            except Exception:
                return None, None
        me = self._bot_me
        name = (str(me.get('first_name') or '').strip()
                or str(me.get('username') or '').strip())
        return me.get('id'), (name or None)

    def _group_addressed(self, d):
        """Групповой чат — харнес только на сообщения, адресованные
        боту: текст начинается с имени бота (п68, решение владельца
        2026-12-19). Личный чат — всегда True (гейт не применяется).
        Флаг group_address_only=false или сбой getMe — прежнее
        поведение (True). Имя — токен: после префикса не должен идти
        символ имени («@botпроверка» — не адресация, это другой
        username)."""
        if d.get('chat_type') not in ('group', 'supergroup'):
            return True
        if not self.cfg.harness_group_address_only:
            return True
        names = self._bot_names()
        if not names:
            return True
        text = str(d.get('text') or '').strip().lower()
        if not text:
            return False
        for n in names:
            if text.startswith(n):
                rest = text[len(n):]
                if not rest or rest[0] not in (
                        'abcdefghijklmnopqrstuvwxyz0123456789_+-'):
                    return True
        return False

    def _harness_loop(self):
        """Worker: очередь → окно объединения (п64) → ход с steering
        (_harness_turn: сообщения, пришедшие во время хода, — в
        steer-inbox чата, HARNESS.md «Steering»). Обработка
        последовательная: порядок сообщений чата важен; сообщения
        того же чата/автора, пришедшие близкими, сливаются в один
        ход (_merge_burst). Любой сбой внутри _harness_answer
        логируется и не убивает worker."""
        while not self.stop_event.is_set():
            try:
                item = self._harness_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            cid, d = item
            # busy — для дренажа перезапуска (оп restart): старый демон
            # не останавливается, пока ответ не доехал в чат (ожидание
            # окна объединения — тоже busy: рестарт не уходит посреди
            # пачки)
            self._harness_busy = True
            try:
                mgr = getattr(self, '_mcp', None)
                if mgr is not None:
                    # MCP grace (HARNESS.md «MCP: план поддержки», фаза 4):
                    # ждем первую попытку подключения нового сервера
                    # (до 2 с от старта демона) — тулы медленного
                    # сервера попадут в схемы первого хода; на
                    # backoff-повторах не ждем
                    mgr.wait_grace()
                self._harness_turn(cid, self._merge_burst(cid, d))
            except Exception as e:
                self.log.error('harness: сбой обработки чата=%s: %s', cid, e)
            finally:
                self._harness_busy = False

    def _harness_enqueue(self, cid_s, d):
        """Сообщение → харнес: обычная очередь ИЛИ steer-inbox.

        Пока ход этого чата активен (воркер внутри _harness_answer),
        сообщение уходит в steer-inbox чата — харнес внедряет его в
        текущий ход на границе следующего шага (opencode; HARNESS.md
        «Steering»). Фильтр v1: только текст (text/транскрипт) —
        медиа и слэш-команды ждут хода в обычной очереди (внедрение
        медиа посреди хода требует механизма _with_images, команды
        обрабатываются на входе handle — отдельный ход). Флаг и
        inbox под self.lock — гонки с воркером нет; промах гонки
        harmless: сообщение уходит в очередь и обрабатывается
        следующим ходом (не теряется)."""
        if (self.cfg.harness_steer and self._steerable(d)
                and self._harness_turn_chat == cid_s):
            with self.lock:
                if self._harness_turn_chat == cid_s:
                    self._harness_steer.setdefault(cid_s, deque()).append(d)
                    self.log.info('harness: steering чат=%s сообщение=%s '
                                  '— в текущий ход', cid_s,
                                  d.get('message_id'))
                    return
        self._harness_q.put((cid_s, d))

    @staticmethod
    def _steerable(d):
        """Фильтр steering v1: текст (или расшифровка голосового),
        без медиа, не слэш-команда. Медиа/команды — обычная
        очередь (см. _harness_enqueue)."""
        text = (d.get('transcript') or d.get('text') or '').strip()
        if not text or d.get('media') or text.startswith('/'):
            return False
        return True

    def _steer_take(self, cid):
        """Steer-inbox → список записей (потреблены; под lock)."""
        out = []
        while True:
            with self.lock:
                dq = self._harness_steer.get(cid)
                if not dq:
                    break
                out.append(dq.popleft())
                if not dq:
                    self._harness_steer.pop(cid, None)
        return out

    def _steer_put_front(self, cid, records):
        """Записи обратно в голову steer-inbox (откат хода —
        LLMError; опencode: «Resume steering input...»). Пустой
        список — no-op (не создаём пустой deque: restore вызывается
        и когда box пуст — LLMError до первой границы шага)."""
        if not records:
            return
        with self.lock:
            dq = self._harness_steer.setdefault(cid, deque())
            for r in reversed(records):
                dq.appendleft(r)

    def _harness_turn(self, cid, d):
        """Ход сообщения + steer-остаток (HARNESS.md «Steering»).

        Ход идёт с steer-inbox чата (воркер-колбэки _harness_answer);
        после хода остаток — сообщения, пришедшие во время финальной
        генерации LLM (тулов уже не было — границ шага не наступит) —
        становится НЕМЕДЛЕННЫМ новым ходом (аналог doorbell opencode:
        pending между ходами запускает следующий drain). Цикл
        завершается: каждый ход потребляет inbox на границах;
        новые сообщения во время остаточного хода — снова steer.
        Аномальный крах хода (не LLMError): остаток не обрабатывается
        и не возвращается в очередь (петля падений) — warning в лог;
        сами сообщения переживают в истории чата (аудит)."""
        while True:
            with self.lock:
                self._harness_turn_chat = cid
            # п50: сброс жёсткого прерывания — событие и ручка
            # разрыва живут только текущий ход (после установки
            # чата хода: /stop между здесь и чекпоинтами поймаётся)
            self._harness_stop.clear()
            _abort = self._harness_abort
            if _abort is not None:
                _abort.reset()
            crashed = False
            try:
                self._harness_answer(cid, d)
            except Exception:
                # аномальный сбой хода (LLMError _harness_answer гасит
                # сам — сюда не доходит): остаток не переживёт падение
                crashed = True
                raise
            finally:
                with self.lock:
                    self._harness_turn_chat = None
                    leftover = self._harness_steer.pop(cid, None)
                if crashed and leftover:
                    # обратно в очередь НЕ кладём: падение детерминиро-
                    # вано — остаток зациклил бы воркер; фиксируем
                    # честно (сообщение в истории чата — аудит)
                    self.log.warning('harness: steering чат=%s остаток=%s '
                                     '— ход упал, остаток не обработан',
                                     cid, len(leftover))
            if not leftover:
                return
            self.log.info('harness: steering чат=%s остаток=%s — '
                          'новый ход', cid, len(leftover))
            d = (self._merge_records(list(leftover))
                 if len(leftover) > 1 else leftover[0])

    def _merge_burst(self, cid, d):
        """Окно объединения сообщений (п64): сообщения того же чата и
        автора, пришедшие в течение harness.merge_window после первого,
        сливаются в один ход.

        Зачем ожидание, а не группировка на приёме: long-polling
        Bot API возвращается на ПЕРВОМ апдейте, поэтому пачка («сохрани
        этот файл» + картинка в одну секунду) попадает в РАЗНЫЕ батчи
        опроса; простаивающий воркер хватает первое сообщение раньше,
        чем второе ляжет в очередь. Индикатор «печатает…» в фазе
        ожидания НЕ поднимается (_harness_typing стартует в
        _harness_answer — когда ход реально начался; решение
        владельца 2026-12-19). Чужие чаты не ждут: их записи
        возвращаются в очередь (порядок внутри чата сохранён — он
        важен; перекрёстный порядок чатов не важен: сессии
        независимы)."""
        win = self._merge_window
        if win <= 0:
            return d
        deadline = time.time() + min(win, HARNESS_MERGE_HARD_CAP)
        sources = [d]
        held = []
        while (len(sources) < HARNESS_MERGE_MAX
               and not self.stop_event.is_set()):
            remain = deadline - time.time()
            if remain <= 0:
                break
            try:
                nxt = self._harness_q.get(timeout=min(remain, 0.5))
            except queue.Empty:
                continue
            if nxt is None:            # сигнал остановки — не теряем
                self._harness_q.put(nxt)
                break
            ncid, nd = nxt
            if (ncid == cid
                    and nd.get('author_id') == d.get('author_id')):
                sources.append(nd)
            else:
                held.append(nxt)
        for h in held:
            self._harness_q.put(h)
        if len(sources) == 1:
            return d
        self.log.info('harness: слитно чат=%s сообщений=%s',
                      cid, len(sources))
        return self._merge_records(sources)

    @staticmethod
    def _merge_records(sources):
        """Склейка пачки в одну запись хода (п64).

        Текст и картинки берутся из ВСЕХ сообщений (_harness_input_text
        и _harness_images работают по sources — порядок прихода
        сохранён). Осевой — последнее сообщение: message_id/reply_to/
        медиа-поля указывают на самое свежее (save_media «текущее
        сообщение» п58.2-п58.3 и контекст ответа — про него).
        ask_slot — у каждого ask-сообщения свой: собираем в ask_slots
        (ответ уйдёт всем CLI-клиентам пачки)."""
        merged = dict(sources[-1])
        merged.pop('ask_slot', None)
        slots = [s['ask_slot'] for s in sources if s.get('ask_slot')]
        if slots:
            merged['ask_slots'] = slots
        merged['sources'] = sources
        return merged

    def _send_answer(self, cid, text):
        """Доставка ответа харнеса в чат с ретраями (сетевые сбои Telegram
        transient): при TelegramError повтор через HARNESS_SEND_RETRY_DELAY,
        всего HARNESS_SEND_RETRIES попыток. Если не вышло — ответ не теряется
        молча: кладётся в очередь отложенной отправки (tries уже начислен),
        очередь сама дошлёт через минуту или пометит error в статусе.

        Markdown-политика как у инструмента send (_md_kwargs): конфиг
        send_md по умолчанию true — ответ модели конвертируется в HTML
        с parse_mode=HTML, иначе Telegram показывает разметку как есть."""
        kwargs, need_md = self._md_kwargs({})
        orig_text = text      # для журнала — оригинал до md-конвертации
        text = self._md_text(text, need_md)
        delay = HARNESS_SEND_RETRY_DELAY
        for attempt in range(1, HARNESS_SEND_RETRIES + 1):
            try:
                msg = self.api.send_message(cid, text, **kwargs)
                self._log_sent(cid, msg, orig_text, 'answer')
                return True
            except TelegramError as e:
                self.log.error('harness: не отправлен ответ чат=%s (попытка %s/%s): %s',
                               cid, attempt, HARNESS_SEND_RETRIES, e)
                if attempt < HARNESS_SEND_RETRIES:
                    # 429: серверная пауза (п73.3) — не жать, уважать её
                    ra = getattr(e, 'retry_after', None)
                    if ra and ra > delay:
                        delay = ra
                    time.sleep(delay)
                    delay *= 2
        # Все попытки исчерпаны — страховка через очередь отложенной отправки
        with self.lock:
            self.queue.append({
                'send_at': time.time() + 60,
                'chat': cid, 'text': text, 'kwargs': dict(kwargs),
                'tries': 2
            })
        self.log.warning('harness: ответ чат=%s не доставлен, передан в '
                         'очередь отложенной отправки', cid)
        return False

    def _harness_images(self, cid, d):
        """Картинка сообщения → (images, notes) для харнеса (п58).

        Слитный ход п64 (sources): картинка каждого сообщения пачки —
        сбой/пропуск одного не мешает другим.

        images: [{'name', 'mime', 'url'}] — url data-URL base64;
        notes: честные пометки о пропуске/сбое (нет file_id, потолок
        размера, ошибка скачивания) — текст уходит модели, ответ
        остаётся честным, а не молчанием. Не-картинка → ([], []).

        Скачивание ТОЛЬКО В ПАМЯТЬ (п58.1): bytes → base64 → data-URL,
        на диск ничего не пишется (чувствительные образы не должны
        оставлять следов; уборка temp-каталога при жёстком убийстве
        процесса — best effort). bot: fetch_file по file_id;
        user-режим (MTProto) — fetch_message (чат, message_id);
        дисковые download_file/download_message не трогаем (agent
        download, транскрипция голосовых — движку нужен путь файла).
        Потолок размера — HARNESS_VISION_MAX_BYTES (data-URL
        раздувает payload и повторяется каждый раунд хода);
        mime — по расширению записи (photo — JPEG от Telegram,
        документ — расширение file_name).

        п58.2: байты успешно скачанных картинок копятся в
        self._harness_media (сброс в начале каждого хода) — для
        инструмента save_media: модель может записать картинку
        текущего сообщения на диск по явному запросу (автоматически
        на диск ничего не пишется — privacy п58.1 сохраняется).
        """
        self._harness_media = []   # п58.2: байты только текущего хода
        images, notes = [], []
        for s in (d.get('sources') or [d]):
            info = _agent_image_info(s)
            if info is None:
                continue
            name, ext = info
            try:
                if hasattr(self.api, 'download_message'):   # user-режим
                    data = self.api.fetch_message(s['chat_id'],
                                                  s['message_id'])
                elif s.get('file_id'):                      # bot: file_id
                    data = self.api.fetch_file(s['file_id'])
                else:
                    data = None
                if data is None:
                    notes.append(f'изображение {name}: нет file_id — '
                                 'модели не отправлено')
                    continue
                size = len(data)
                if size > HARNESS_VISION_MAX_BYTES:
                    mib = 1024 * 1024
                    notes.append(f'изображение {name}: {size // mib} МБ — '
                                 f'потолок {HARNESS_VISION_MAX_BYTES // mib} '
                                 'МБ, модели не отправлено')
                    self.log.warning('harness: изображение пропущено '
                                     'чат=%s сообщение=%s: размер %s байт',
                                     cid, s.get('message_id'), size)
                    continue
                mime = HARNESS_VISION_MIME.get(ext, 'image/jpeg')
                images.append({'name': name, 'mime': mime,
                               'url': 'data:%s;base64,%s' % (
                                   mime,
                                   base64.b64encode(data).decode('ascii'))})
                self._harness_media.append(
                    {'name': name, 'mime': mime, 'data': data,
                     'message_id': s.get('message_id')})   # п58.2: save_media
                self.log.info('harness: изображение чат=%s сообщение=%s '
                              'имя=%s mime=%s байт=%s',
                              cid, s.get('message_id'), name, mime, size)
            except Exception as e:   # noqa: BLE001 — сбой скачивания сессию не рвёт
                notes.append(f'изображение {name}: не удалось скачать '
                             f'({type(e).__name__}: {e})')
                self.log.warning('harness: изображение пропущено чат=%s '
                                 'сообщение=%s: %s',
                                 cid, s.get('message_id'), e)
        return images, notes

    def _forward_marker(self, d):
        """Маркер пересылки для модели (запрос владельца 2026-12-22):
        «[переслано: ...]». С источником — «[переслано: оригинал —
        чат C, сообщение #M, от <имя>]» (forward_chat/forward_mid — из
        Bot API для каналов, из зеркала для личного чата — фикс
        v1.48.180; автор — решение владельца 2026-12-22: из записи
        зеркала, автор ОРИГИНАЛА); без источника — честное
        «[переслано: источник оригинала не определён]» — модель не
        спутает копию с оригиналом."""
        if not d.get('forwarded'):
            return ''
        if (d.get('forward_chat') is not None
                and d.get('forward_mid') is not None):
            src = (f'[переслано: оригинал — чат {d["forward_chat"]}, '
                   f'сообщение #{d["forward_mid"]}')
            author = d.get('forward_author')
            if author:
                src += f', от {author}'
            return src + '] '
        return '[переслано: источник оригинала не определён] '

    def _media_label(self, d):
        """Метка медиа без текста («[видео: IMG_1885.mp4]») — для
        пересланных медиа-сообщений: модель должна видеть, что за
        сообщение (запрос владельца 2026-12-22). Ключи — как в
        записи (Bot API); метки русские (как _REPLY_TYPE_LABELS,
        п63); неизвестный тип — сырое значение."""
        media = d.get('media')
        if not media:
            return ''
        labels = {'photo': 'изображение', 'document': 'документ',
                  'video_note': 'голосовое сообщение',
                  'voice': 'голосовое сообщение', 'audio': 'аудио',
                  'animation': 'анимация', 'video': 'видео',
                  'sticker': 'стикер'}
        label = labels.get(media, media)
        name = d.get('file_name')
        return f'[{label}: {name}]' if name else f'[{label}]'

    def _harness_input_text(self, d):
        """Текст сообщения для харнеса: расшифровка голосового, иначе
        текст; метка номера сообщения «[сообщение #N]» (решение
        владельца 2026-12-20: mid для react модель берёт сразу, без
        поиска по истории; для слитного хода — по одной на каждый
        source); маркер пересылки «[переслано: ...]» с источником
        оригинала (запрос владельца 2026-12-22); если админ ответил на
        сообщение — префикс с номером и цитатой (reply_to/reply_text
        есть в записи inbox), чтобы модель видела, на что указал
        админ. Медиа без текста — '' (молча пропускаем); исключение —
        пересылка: маркер + метка медиа (модель должна видеть
        пересланное сообщение). Слитный ход п64 (sources): текст
        каждого сообщения — своей строкой в порядке прихода
        (маркеры/расшифровки — как у одиночного); для пачки > 1 —
        заголовок «[пачка: ...]» (решение владельца 2026-12-22:
        демон сам связывает склеенные сообщения; выбор модели через
        agent ask — ссылки вперёд/назад дублировали бы порядок
        прихода и засоряли строки; заголовок даёт факт пачки +
        установку «одно непрерывное сообщение» для ссылок вида
        «это/то сообщение»)."""
        srcs = d.get('sources')
        if srcs:
            lines = [p for p in (self._harness_input_text(s)
                                 for s in srcs) if p]
            if not lines:
                return ''          # пачка без текста (всё медиа) — пусто
            if len(srcs) > 1:
                n = len(srcs)
                ids = ', '.join(f'#{s["message_id"]}'
                                for s in srcs
                                if s.get('message_id') is not None)
                seg = f'{n} {_msg_plural(n)} пришли слитно'
                if ids:
                    seg += f', порядок: {ids}'
                head = (f'[пачка: {seg} — воспринимай как одно '
                        'непрерывное сообщение]')
                return '\n'.join([head] + lines)
            return '\n'.join(lines)
        text = (d.get('transcript') or d.get('text') or '').strip()
        fwd = self._forward_marker(d)
        if not text:
            if fwd:
                # пересланное медиа без текста — строка с маркером и
                # меткой (молчаливый пропуск скрыл бы сообщение от
                # модели — запрос владельца 2026-12-22)
                mid0 = d.get('message_id')
                head0 = (f'[сообщение #{mid0}] '
                         if mid0 is not None else '')
                return head0 + fwd + self._media_label(d)
            return ''
        mid = d.get('message_id')
        head = f'[сообщение #{mid}] ' if mid is not None else ''
        head += fwd
        if d.get('reply_to'):
            frag = d.get('reply_text') or ''
            head += (f'[ответ на #{d["reply_to"]}: «{frag}»] ' if frag
                     else f'[ответ на #{d["reply_to"]}] ')
        return head + text

    def _harness_answer(self, cid, d):
        """Сообщение → LLM → ответ в чат. «Печатает…» держится всё
        время хода (решение владельца 2026-12-18); ошибка модели —
        честный ответ в чат (детали — в client.log, провайдер в чат не
        светится).

        Текст сообщения: _harness_input_text (расшифровка голосового /
        текст + контекст ответа). Картинка (п58): _harness_images —
        частями запроса модели; пометки о пропуске/сбое (потолок
        размера, скачивание) — честный текст для модели. Медиа без
        текста, кроме картинок, — не на что отвечать (молча
        пропускаем, как раньше). Слитный ход п64 (sources): текст и
        картинки всех сообщений пачки — один ход модели.
        """
        text = self._harness_input_text(d)
        images, notes = self._harness_images(cid, d)
        if notes:
            text = (text + '\n' if text else '') + '\n'.join(notes)
        if not text and images:
            # картинка без текста: метка вложения — модель видит
            # изображение частями запроса, в истории остаётся метка;
            # метка номера сообщения — как у текста (mid для react)
            mid = d.get('message_id')
            mark = f'[сообщение #{mid}] ' if mid is not None else ''
            text = mark + '[приложено изображение: ' + ', '.join(
                im['name'] for im in images) + ']'
        if not text:
            return
        # п91: /status — квитанция демона (гейт admin — как у /stop):
        # строгое совпадение после strip и ведущей метки «[сообщение
        # #N]» (как у команд харнеса); не-админу — обычный текст модели
        raw_cmd = text.strip()
        if raw_cmd.startswith('[сообщение #') and '] ' in raw_cmd:
            raw_cmd = raw_cmd.split('] ', 1)[1].strip()
        status_cmd = raw_cmd == '/status' and bool(d.get('admin'))
        self._harness_chat = cid    # контекст для shell (TGCLI_CHAT_ID)
        self._harness_is_admin = bool(d.get('admin'))    # п56: cd только админу
        self._harness_msg = d       # п58.3: reply_to для save_media
        n_src = len(d.get('sources') or ())
        self.log.info('harness: запрос чат=%s сообщение=%s админ=%s%s',
                      cid, d.get('message_id'), bool(d.get('admin')),
                      f' слитно={n_src}' if n_src else '')
        done = threading.Event()
        threading.Thread(target=self._harness_typing, args=(cid, done),
                         daemon=True).start()
        r = None
        # п64: ask-слот у каждого сообщения пачки свой — ответ уйдёт всем
        ask_slots = (d.get('ask_slots')
                     or ([d['ask_slot']] if d.get('ask_slot') else []))
        # Steering (HARNESS.md «Steering»): колбэки steer-inbox для
        # границ шага хода (harness._loop). box — потреблённые записи
        # хода: при откате LLMError restore кладёт их обратно в голову
        # inbox (следующий ход повторит); при успехе box просто
        # умирает вместе с вызовом
        steer_box = []

        def _steer_drain():
            items = self._steer_take(cid)
            if not items:
                return []
            steer_box.extend(items)
            parts = [t for t in (self._harness_input_text(x)
                                 for x in items) if t]
            # несколько сообщений — одна user-строка (стиль п64)
            return ['\n'.join(parts)] if parts else []

        def _steer_restore():
            self._steer_put_front(cid, steer_box)
            steer_box.clear()

        err = False
        try:
            if status_cmd:
                # п91: /status — LLM не вызывается: сводка демона и
                # проба статуса модели (system: доставка всегда,
                # токенов ноль; история сессии не затрагивается)
                r = {'text': self._status_summary(cid),
                     'iterations': 0,
                     'usage': {'prompt_tokens': 0,
                               'completion_tokens': 0,
                               'total_tokens': 0, 'cached_tokens': 0},
                     'limited': False, 'sent': False, 'system': True}
                answer = r['text']
            else:
                r = self.harness.handle(
                    cid, text, is_admin=bool(d.get('admin')),
                    author_id=d.get('author_id'),
                    images=images or None,
                    chat_title=d.get('chat'),
                    steer_drain=_steer_drain,
                    steer_restore=_steer_restore)
                answer = r.get('text') or ''
        except LLMError as e:
            self.log.error('harness: ошибка модели чат=%s: %s', cid, e)
            answer = HARNESS_ERROR_TEXT
            err = True    # п66/п84: сбой модели — системное уведомление,
                          # доставляется всегда
        except TurnInterrupted as e:
            # п50: страховка — handle сам гасит прерывание и
            # возвращает квитанцию; сюда доходит лишь фаза вне
            # чекпоинтов цикла. Квитанция — системная (доставка
            # всегда); история уже откачена внутри handle
            self.log.info('harness: ход прерван чат=%s: %s', cid, e)
            answer = interrupt_text(e)
            err = True
        finally:
            done.set()
            self._harness_media = []   # п58.2: байты не держим после хода
            self._harness_msg = None   # п58.3: запись хода тоже
        for slot in ask_slots:
            # ask (п42): результат уходит сокет-клиенту (CLI). done.set()
            # ДО _send_answer — CLI не блокируется ретраями доставки в
            # чат; ход при этом обычный (вариант А: ответ доедет и в
            # чат). Ветка LLMError: CLI получает ту же ошибку, что чат.
            # Аномальные сбои (не LLMError) слот не заполняют — CLI
            # получит timed_out (безопасно by design, п42).
            slot['result'] = {
                'text': answer,
                'iterations': (r or {}).get('iterations'),
                'usage': (r or {}).get('usage')}
            slot['done'].set()
        if not answer:
            return
        # Доставка (п84, решение владельца 2026-12-21; п85 — стиль):
        # системные ответы (сбой модели, квитанция /wipe, потолок
        # токенов) доставляются всегда — модель их не видела и не
        # отправит тулом. Ход модели: если в последнем тул-раунде был
        # успешный доставочный вызов (r['sent']), финальный текст
        # внутренний (единый канал, без дублей); иначе демон
        # доставляет финальный текст сам — п85: это обычный путь
        # админ-хода (просто текст), send остаётся для контроля
        # (другой чат, цитата, account, квитанция). У user-роли
        # тулов нет — их финал демон доставляет всегда.
        is_admin_turn = bool(d.get('admin'))
        r_sent = bool((r or {}).get('sent'))
        system_answer = err or (r or {}).get('system')
        if system_answer or not r_sent:
            self._send_answer(cid, answer)
            # доставка демоном в админском чате — наблюдаемое
            # событие в логе (п85: обычный путь финала без send;
            # п87: маркер переименован — «доставка=страховка» →
            # «доставка=демон»: после п85 это норма, не страховка;
            # старые записи client.log остаются со старым именем)
            mark = (' доставка=демон' if is_admin_turn and not r_sent
                    and not system_answer else '')
        else:
            # п69: итог доставлен send-тулом — финальный текст
            # внутренний (единый канал, без дублей)
            mark = ' доставка=тул'
        # п71: токены — нетто (вал минус кэш-чтения), кэш отдельно
        u = (r or {}).get('usage') or {}
        cached = u.get('cached_tokens') or 0
        net = max(0, (u.get('total_tokens') or 0) - cached)
        self.log.info('harness: ответ чат=%s длина=%s итераций=%s токенов=%s (кэш=%s)%s',
                      cid, len(answer), (r or {}).get('iterations'),
                      net, cached, mark)

    def _harness_typing(self, cid, done, cap=None):
        """Поддержание «печатает…» на всё время жизни хода (решение
        владельца 2026-12-18): первый вызов сразу (задача взята в
        работу), затем продление раз в AGENT_TYPING_REFRESH секунд —
        пока ход жив (событие done), а не wall-clock потолок.
        HARNESS_TYPING_SAFETY_CAP — страховка от аномального зависания.
        Команды «стоп печатает» у Telegram нет: после прекращения
        продлений индикатор естественно угасает за ~5 секунд."""
        if cap is None:
            cap = HARNESS_TYPING_SAFETY_CAP
        try:
            self.api.send_chat_action(cid)
        except TelegramError:
            pass
        deadline = time.time() + cap
        while not done.wait(AGENT_TYPING_REFRESH):
            if time.time() >= deadline:
                return
            try:
                self.api.send_chat_action(cid)
            except TelegramError:
                pass

    # ---- сокет: accept и обработчик соединения ---------------------------------

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                conn, _addr = self._server.accept()
            except OSError:
                break   # сокет закрыт — демон останавливается
            threading.Thread(target=self._handle_conn, args=(conn,),
                             daemon=True).start()

    def _handle_conn(self, conn):
        """Одно соединение: запрос → операция → ответ (один JSON-строкой)."""
        try:
            conn.settimeout(30)
            req = _recv_line(conn)
        except (OSError, ValueError, CommandError):
            conn.close()
            return
        try:
            if not isinstance(req, dict) or req.get('auth') != self.cfg.agent_auth:
                resp = {'ok': False, 'error': 'неверный auth-токен'}
            else:
                op = str(req.get('op') or '')
                fn = (getattr(self, 'op_' + op, None)
                      if op and all(c.isalnum() or c == '_' for c in op)
                      else None)
                if fn is None:
                    resp = {'ok': False, 'error': f'неизвестная операция: {op}'}
                else:
                    resp = dict(fn(req))
                    resp.setdefault('ok', True)
        except CommandError as e:
            resp = {'ok': False, 'error': str(e)}
        except TelegramError as e:
            resp = {'ok': False, 'error': str(e)}
        except Exception as e:   # сбой одного запроса не роняет демон
            resp = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
        try:
            _send_line(conn, resp)
        except OSError:
            pass
        finally:
            conn.close()

    # ---- операции сокета (JSON-протокол) ----------------------------------------

    def op_status(self, req):
        with self.lock:
            unread = max(0, len(self.inbox)
                         - min(self.cursor, len(self.inbox)))
            out = {'pid': os.getpid(),
                   'started': self.started,
                   'received': self.received, 'unread': unread,
                   'mode': self.mode,
                   'strangers': len(self.strangers),
                   'stranger_ok': sorted(self.stranger_ok),
                   'fails': self.fails, 'last_error': self.last_error,
                   'dropped': self.dropped,
                   'queued': sum(1 for r in self.queue if not r.get('error')),
                   'queued_failed': sum(1 for r in self.queue
                                        if r.get('error'))}
            if self.filt_allow:
                out['allow'] = sorted(self.filt_allow)
            if self.scheduler is not None:
                try:
                    out['schedule'] = self.scheduler.status_summary()
                except Exception:
                    pass
            if self.admins:
                out['admins'] = self.admins
            if self.banned:
                out['banned'] = sorted(self.banned)
            if self.hacks:
                out['hacks'] = dict(self.hacks)
            if self.spam_drops:
                out['spam_drops'] = dict(self.spam_drops)   # п20
            if self.interrupt_info:
                det = dict(self.interrupt_info)
                det['flag'] = self.interrupt   # ещё не потреблён poll/wait
                out['interrupt'] = det
            if self.harness is not None:
                # Состояние харнеса: модель, сессии, токены за день.
                # п71: пользовательские и служебные — нетто (вал минус
                # кэш-чтения); кэш-чтения — отдельными полями
                # (cached_today / service_cached)
                svc = self.harness.service_usage
                svc_cached = svc.get('cached_tokens') or 0
                out['harness'] = {
                    'enabled': True,
                    'model': self.cfg.harness_model,
                    'sessions': len(self.harness.sessions.chats()),
                    'tokens_today': self.harness.budget.total_today(),
                    'cached_today': self.harness.budget.cached_today(),
                    'service_tokens': max(
                        0, (svc.get('total_tokens') or 0) - svc_cached),
                    'service_cached': svc_cached,
                }
                # Заполненность контекста по сессиям (решение владельца
                # 2026-12-20): оценка запроса против потолка
                # компактификации (pct); роль — последнего хода
                # (session.role, после рестарта — 'user'). context_max_pct
                # — самая заполненная сессия
                contexts = {}
                max_pct = 0.0
                for cid in self.harness.sessions.chats():
                    u = self.harness.context_usage(cid)
                    if u is None:
                        continue
                    contexts[str(cid)] = u
                    if u['pct'] > max_pct:
                        max_pct = u['pct']
                out['harness']['contexts'] = contexts
                out['harness']['context_max_pct'] = max_pct
            if self.cfg.user_login_enabled:
                # Dual-режим (USER_ASISTANCE.md §9): состояние user-клиента.
                # awaiting_login — сессии нет/невалидна (логин: agent stop →
                # user login → agent start); error — сбой подключения
                # (повтор каждые USER_LOGIN_RETRY_SEC). Телефон сюда не
                # попадает — только id/имя
                ul = {'enabled': True, 'state': self._user_state}
                if self._user_error:
                    ul['error'] = self._user_error
                if self._user_info:
                    ul['user'] = self._user_info
                ul['drained'] = self._user_drained
                out['user_login'] = ul
            mcp = getattr(self, '_mcp', None)
            if mcp is not None:
                # MCP-блок (HARNESS.md «MCP: план поддержки», фаза 4):
                # состояние на сервер {status, tools}
                out['mcp'] = mcp.status()
        return out

    # ---- команда чата /status (п91) ------------------------------------------

    def _status_summary(self, cid):
        """Человеческая сводка статуса для /status (п91, владелец
        2026-12-22): поля демона (как op_status — без очереди/банов/
        расписания) + живая проба статуса модели. Проба — вне lock
        (сеть может висеть до STATUS_MODEL_PROBE_SEC)."""
        with self.lock:
            pid = os.getpid()
            started = self.started
            received = self.received
            mode = self.mode
            unread = max(0, len(self.inbox)
                         - min(self.cursor, len(self.inbox)))
        lines = [f'Статус v{__version__} (pid {pid}, '
                 f'аптайм {_fmt_uptime(time.time() - started)})',
                 f'Режим: {mode}, inbox: принято {received}, '
                 f'непрочитанных {unread}']
        if self.harness is not None:
            h = self.harness
            svc = h.service_usage
            svc_cached = svc.get('cached_tokens') or 0
            svc_net = max(0, (svc.get('total_tokens') or 0) - svc_cached)
            lines.append(f'Харнес: {self.cfg.harness_model}, '
                         f'сессий: {len(h.sessions.chats())}')
            if h.budget is not None:
                lines.append(f'Токены сегодня: {h.budget.total_today()} '
                             f'(кэш {h.budget.cached_today()}), '
                             f'служебные: {svc_net} (кэш {svc_cached})')
            # заполненность контекста: этот чат + максимум по сессиям
            max_pct = 0.0
            for c in h.sessions.chats():
                cu = h.context_usage(c)
                if cu is not None and cu['pct'] > max_pct:
                    max_pct = cu['pct']
            u = h.context_usage(cid)
            if u is not None:
                lines.append(f'Контекст: этот чат {u["pct"]}% '
                             f'({u["est"]}/{u["ceiling"]}), '
                             f'макс {max_pct}%')
            elif max_pct:
                lines.append(f'Контекст: макс {max_pct}%')
            lines.append('Модель: ' + self._model_status_line())
        else:
            lines.append('Харнес: выключен')
        if self.cfg.user_login_enabled:
            state = _USER_STATE_RU.get(self._user_state, self._user_state)
            name = (self._user_info or {}).get('first_name')
            lines.append('Пользователь-клиент: ' + state
                         + (f' ({name})' if name else ''))
        return '\n'.join(lines)

    def _model_status_line(self):
        """Живая проба статуса модели для /status (п91): GET
        {base_url}/models — стандартный метод OpenAI API (список
        моделей). Сервер basalt (на базе llama.cpp) отдаёт развёрнутую
        статистику: status/asleep/gpus/slots/context_length —
        показываем что есть; таймаут/ошибка — честная «недоступна».
        Возвращает строку без префикса «Модель: »."""
        base = (self.cfg.harness_base_url or '').rstrip('/')
        if not base:
            return 'недоступна (base_url не задан)'
        key = (self.cfg.harness_api_key or '').strip()
        req = urllib.request.Request(base + '/models')
        if key:
            req.add_header('Authorization', f'Bearer {key}')
        t0 = time.time()
        try:
            with urllib.request.urlopen(
                    req, timeout=STATUS_MODEL_PROBE_SEC) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
        except Exception as e:
            return f'недоступна (проба: {type(e).__name__})'
        dt = int((time.time() - t0) * 1000)
        if not isinstance(data, dict):
            data = {}
        items = [x for x in (data.get('data') or data.get('models') or [])
                 if isinstance(x, dict)]
        model = self.cfg.harness_model
        m = next((x for x in items if x.get('id') == model), None)
        if m is None:
            return (f'модель «{model}» не в списке endpoint\'а '
                    f'(в списке: {len(items)}, {dt} мс)')
        parts = [(m.get('status') or {}).get('value') or 'доступна']
        if m.get('asleep'):
            parts.append('asleep')
        b = m.get('basalt') or {}
        if b.get('gpus') is not None:
            parts.append(f'GPU {b["gpus"]}')
        if b.get('slots') is not None:
            parts.append(f'слоты {b["slots"]}')
        ctx = m.get('context_length') or (m.get('meta') or {}).get('n_ctx')
        if ctx:
            parts.append(f'ctx {ctx}')
        return ', '.join(parts) + f' ({dt} мс)'

    def op_doctor(self, req):
        """Снимок демона для agent doctor: живость + токен + inbox.

        Демон возвращает то, что знает только он (счётчики, очередь,
        размер inbox) и проверку токена через getMe; остальное
        (диск, лог, PyAV, voice-модель, версия) клиент собирает
        сам. Токен отозван/невалиден — отдельный чек с ошибкой.
        """
        with self.lock:
            snap = {'pid': os.getpid(),
                    'uptime': int(time.time() - self.started),
                    'mode': self.mode, 'received': self.received,
                    'dropped': self.dropped, 'fails': self.fails,
                    'last_error': self.last_error,
                    'inbox_count': len(self.inbox),
                    'inbox_bytes': self.inbox_bytes,
                    'queued': sum(1 for r in self.queue
                                  if not r.get('error'))}
        try:
            me = self.api.get_me() or {}
            snap['token'] = {'ok': True, 'username': me.get('username'),
                             'id': me.get('id')}
        except TelegramError as e:
            snap['token'] = {'ok': False, 'error': str(e)}
        return snap

    def op_tail(self, req):
        """Хвост кольца сырых апдейтов: диагностика «почему не дошло».

        Демон — единственный потребитель потока токена; ring держит
        последние RAW_RING апдейтов как их прислал Telegram (до фильтров
        демона). limit — сколько последних (1..RAW_RING, по умолчанию 20).
        """
        try:
            limit = int(req.get('limit') or 20)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, RAW_RING))
        with self.lock:
            ring = list(self.raw_ring)[-limit:]
        return {'count': len(ring), 'capacity': RAW_RING,
                'updates': ring}

    def op_download(self, req):
        """Скачивание входящего медиа на диск (agent download).

        file_id медиа-записей демон держит в индексе памяти
        (MEDIA_INDEX_CAP) — запись inbox могла быть уже прочитана
        poll/wait, файл по требованию доступен. bot-режим: getFile +
        download_file по file_id; user-режим: download_message
        (chat, message_id). Папка — req['dest'] или системная
        Downloads. Квитанция: {ok, path, size}.
        """
        chat, mid = req.get('chat'), req.get('mid')
        if chat is None or mid is None:
            raise CommandError('Не указаны аргументы: chat / message_id')
        key = f'{chat}:{mid}'
        with self.lock:
            fid = self.media_index.get(key)
        if fid is None:
            raise CommandError(
                'медиа нет в памяти сессии: запись отброшена (потолок '
                'inbox) или сессия перезапускалась (индекс в ОЗУ)')
        dest = req.get('dest')
        dest = Path(dest) if dest else Path(default_download_dir())
        dest.mkdir(parents=True, exist_ok=True)
        if hasattr(self.api, 'download_message'):   # user-режим (MTProto)
            path, _info = self.api.download_message(chat, mid, str(dest))
        else:                                       # bot: по file_id
            path, _info = self.api.download_file(fid, str(dest))
        # str(): api возвращает Path — json.dumps его не сериализует
        return {'ok': True, 'path': str(path),
                'size': os.path.getsize(path)}

    def op_search(self, req):
        """Поиск по inbox: регистронезависимое вхождение подстроки.

        query — искомая подстрока; фильтры chat/author (ID — целое или
        строка, сравнение через str — п45, устойчивость к batch/
        сокет-клиентам); limit — сколько результатов (1..200, по
        умолчанию 20); total — всего совпадений. Ищется по тексту
        записей (включая прочитанные); в пределах жизни сессии демона
        (inbox — ОЗУ).
        """
        q = str(req.get('query') or '').strip().lower()
        if not q:
            raise CommandError('search: пустой запрос')
        try:
            limit = int(req.get('limit') or 20)
        except (TypeError, ValueError):
            raise CommandError('search: limit — целое число') from None
        limit = max(1, min(limit, 200))
        chat, author = req.get('chat'), req.get('author')
        with self.lock:
            inbox = list(self.inbox)
        total = 0
        matches = []
        for r in inbox:
            # п45: сравнение через str (как op_wait/op_sent) — строковый
            # chat/author из batch/сокет-клиента не даёт молчий ноль
            if chat is not None and str(r.get('chat_id')) != str(chat):
                continue
            if author is not None and (str(r.get('author_id'))
                                       != str(author)):
                continue
            if q not in (r.get('text') or '').lower():
                continue
            total += 1
            if len(matches) < limit:
                matches.append({'message_id': r.get('message_id'),
                                'chat_id': r.get('chat_id'),
                                'date': r.get('date'),
                                'author': r.get('author'),
                                'text': (r.get('text') or '')[:120]})
        return {'count': len(matches), 'total': total,
                'matches': matches}

    def op_batch(self, req):
        """Пакетный режим: N операций одним соединением (agent batch).

        req['ops'] — массив объектов {op, ...параметры}. Операции
        исполняются подряд; ошибка не фатальна: в квитанции сбойной
        операции будет error, остальные исполнятся. Потолок —
        BATCH_CAP; блокирующие операции запрещены (BATCH_OPS).
        """
        ops = req.get('ops')
        if not isinstance(ops, list) or not ops:
            raise CommandError('batch: нужен массив операций')
        if len(ops) > BATCH_CAP:
            raise CommandError(
                f'batch: слишком много операций (потолок {BATCH_CAP})')
        results = []
        for o in ops:
            if not isinstance(o, dict):
                results.append({'ok': False,
                                'error': 'операция — JSON-объект'})
                continue
            name = str(o.get('op') or '')
            params = {k: v for k, v in o.items() if k != 'op'}
            fn = getattr(self, 'op_' + name, None) if name in BATCH_OPS \
                else None
            if fn is None:
                results.append({'op': name, 'ok': False,
                                'error':
                                    f'операция недоступна в batch: {name}'})
                continue
            try:
                r = dict(fn(params))
                r.setdefault('ok', True)
            except CommandError as e:
                r = {'ok': False, 'error': str(e)}
            except TelegramError as e:
                r = {'ok': False, 'error': str(e)}
            except Exception as e:   # сбой операции не роняет пачку
                r = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
            r['op'] = name
            results.append(r)
        return {'count': len(results), 'results': results}

    def op_poll(self, req):
        with self.lock:
            read = min(self.cursor, len(self.inbox))
            fresh = self.inbox[read:]
            if fresh:
                self.cursor = len(self.inbox)
        out = {'count': len(fresh), 'messages': fresh}
        with self.lock:
            # флаг прерывания: доезжает квитанцией и потребляется здесь
            if self.interrupt:
                self.interrupt = False
                out['interrupt'] = True
                if self.interrupt_info:
                    out['interrupt_detail'] = dict(self.interrupt_info)
        if req.get('typing') and fresh:
            out['typing'] = self._typing_raise(fresh)
        return out

    def op_wait(self, req):
        """wait: блокировка до новых сообщений или таймаута.

        chat — условие ПРОБУЖДЕНИЯ, а не фильтр выдачи (п45): если есть
        непрочитанные, подходящие под chat, просыпаемся сразу; при
        пробуждении/таймауте возвращаются ВСЕ непрочитанные от cursor
        (включая другие чаты), и cursor движется через всё — сообщения
        других чатов потребляются этим вызовом (не теряются). Сравнение
        chat строк-безопасно (как op_search).
        """
        try:
            timeout = float(req.get('timeout', 60))
        except (TypeError, ValueError):
            timeout = 60.0
        chat = req.get('chat')
        deadline = time.time() + timeout
        with self.cond:
            start = min(self.cursor, len(self.inbox))
            timed_out = True
            while True:
                if len(self.inbox) > start and (
                        chat is None
                        or any(str(m.get('chat_id')) == str(chat)
                               for m in self.inbox[start:])):
                    timed_out = False
                    break
                if self.stop_event.is_set() or time.time() >= deadline:
                    break
                self.cond.wait(min(0.3, max(0.05, deadline - time.time())))
            fresh = self.inbox[start:]
            if fresh:
                self.cursor = len(self.inbox)
        out = {'timed_out': timed_out, 'count': len(fresh),
               'messages': fresh}
        with self.lock:
            # флаг прерывания: доезжает квитанцией и потребляется здесь
            if self.interrupt:
                self.interrupt = False
                out['interrupt'] = True
                if self.interrupt_info:
                    out['interrupt_detail'] = dict(self.interrupt_info)
        if req.get('typing') and fresh:
            out['typing'] = self._typing_raise(fresh)
        return out

    def op_ask(self, req):
        """ask (п42, решение владельца 2026-12-18): прямой запрос к LLM
        харнеса чата с данным id — отладка без Telegram.

        Текст уходит в харнес ровно как настоящее сообщение:
        _harness_q → _harness_answer → handle (та же сессия, промпт,
        инструменты); флаг admin вычисляется автоматически (id в
        списке админов). В inbox НЕ кладём: inbox — аудит ПОЛУЧЕННЫХ
        от Telegram сообщений и feed внешних агентов (poll/wait); ask
        — инъекция через сокет, не приём; аудит покрыт лог-строкой и
        историей сессии (текст остаётся в истории — модель помнит).

        Ожидание ответа хода до таймаута (дедлайн + stop_event —
        паттерн op_wait: демон остановился, не висим вечно). Таймаут
        НЕ отменяет ход: ход доедет, ответ придёт в чат по обычным
        правилам, CLI просто получит timed_out.
        """
        if self.harness is None:
            raise CommandError('харнес выключен — ask недоступен '
                               '(конфиг: harness.enabled)')
        chat = req.get('chat')
        if chat is None or not str(chat).strip():
            raise CommandError('Использование: agent ask <id> <текст...> '
                               '[--timeout N] (см. help agent)')
        try:
            chat_id = int(str(chat).strip())
        except ValueError:
            raise CommandError(f'id должен быть целым числом: {chat!r}'
                               ) from None
        text = str(req.get('text') or '').strip()
        if not text:
            raise CommandError('пустой текст ask-запроса')
        try:
            timeout = float(req.get('timeout', ASK_TIMEOUT_DEFAULT))
        except (TypeError, ValueError):
            timeout = ASK_TIMEOUT_DEFAULT
        if not 0 < timeout <= ASK_TIMEOUT_MAX:
            raise CommandError(f'таймаут должен быть от 0 до '
                               f'{ASK_TIMEOUT_MAX:g} секунд: {timeout}')
        slot = {'done': threading.Event(), 'result': None}
        is_admin = str(chat_id) in self.admins_set
        self.log.info('harness: ask-запрос чат=%s длина=%s админ=%s',
                      chat_id, len(text), is_admin)
        self._harness_q.put((str(chat_id), {
            'text': text,
            'admin': is_admin,
            'author_id': str(chat_id),   # ID — строки (2026-12-19)
            'message_id': None,
            'ask_slot': slot}))
        deadline = time.time() + timeout
        while (not slot['done'].is_set()
               and not self.stop_event.is_set()
               and time.time() < deadline):
            slot['done'].wait(min(0.3, max(0.05, deadline - time.time())))
        if not slot['done'].is_set():
            return {'chat_id': str(chat_id), 'timed_out': True, 'text': None,
                    'iterations': None, 'usage': None,
                    'note': 'ход не уложился в таймаут — он доработает, '
                            'ответ придёт в чат по обычным правилам'}
        result = slot['result'] or {}
        return {'chat_id': str(chat_id), 'timed_out': False,
                'text': result.get('text'),
                'iterations': result.get('iterations'),
                'usage': result.get('usage')}

    def _md_kwargs(self, kwargs):
        """Markdown по умолчанию для текстовых инструментов харнеса
        (send/edit/_send_answer): та же политика, что у CLI agent send
        (конфиг send_md, default true — решение владельца, 2026-12-17):
        текст конвертируется md_to_html, API получает parse_mode=HTML.
        Иначе модель шлёт markdown как plain — звёздочки и бэктики
        видны в чате (инцидент: неотрендеренный markdown).

        Возвращает (kwargs, need_md): need_md — надо ли конвертировать
        текст (конвертация включена и вызывающий не задал свой
        parse_mode)."""
        if not self.cfg.send_md or kwargs.get('parse_mode'):
            return kwargs, False
        return {**kwargs, 'parse_mode': 'HTML'}, True

    def _md_text(self, text, need_md):
        """markdown → HTML, если конвертация нужна (первый элемент
        кортежа _md_kwargs)."""
        return md_to_html(text) if need_md else text

    # ---- авто-маршрутизация: бот → аккаунт владельца -------------------------
    # Решение владельца 2026-12-20 (USER_ASISTANCE.md §5.2 rev): одни и
    # те же тулзы для одних и тех же действий — аккаунт выбирает демон.
    # Бот — всегда первый; фолбэк на аккаунт — только когда бот ТОЧНО не
    # может выполнить действие (_bot_cannot: 400/403 — сообщение не
    # отправлено, повтор безопасен). Сеть/таймаут/429 — фолбэка нет
    # (состояние неизвестно — риск двойной отправки).

    def _route_user_api(self):
        """User-клиент для фолбэка: подключён → UserApi; иначе None."""
        api = getattr(self, 'user_api', None)
        if (api is not None
                and getattr(self, '_user_state', '') == 'connected'):
            return api
        return None

    @staticmethod
    def _account_pref(req, tool):
        """Параметр «account» тула → 'bot'|'user'|None (None — auto,
        авто-маршрутизация демоном). Неверное значение — CommandError
        (§5.2 rev, решение владельца 2026-12-20)."""
        pref = req.get('account')
        if pref is None:
            return None
        pref = str(pref).strip().lower()
        if pref in ('', 'auto'):
            return None
        if pref in ('bot', 'user'):
            return pref
        raise CommandError(f'{tool}: account должен быть "auto", "bot" '
                           f'или "user" (получено {pref!r})')

    def _bot_else_user(self, tool, bot_call, user_call, chat=None,
                       account_pref=None):
        """Бот-первым + фолбэк на аккаунт владельца. Возврат:
        (результат, account: 'bot'|'user').

        bot_call() — вызов Bot API; user_call(uapi) — вызов UserApi.
        account_pref (§5.2 rev): 'user' — только аккаунт (не подключён
        — честная ошибка); 'bot' — только бот (ошибка финальна, без
        фолбэка); None/'auto' — бот первый, фолбэк по _bot_cannot.
        Аудит — client.log."""
        if account_pref == 'user':
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    f'{tool}: только от аккаунта владельца; user-клиент '
                    'не подключён (agent status → user_login)')
            return user_call(uapi), 'user'
        if account_pref == 'bot':
            return bot_call(), 'bot'
        try:
            return bot_call(), 'bot'
        except TelegramError as e:
            if not _bot_cannot(e):
                raise
            uapi = self._route_user_api()
            if uapi is None:
                raise
            self.log.info('%s: маршрутизация — бот не может (%s) — '
                          'аккаунт владельца', tool, str(e)[:120])
            return user_call(uapi), 'user'

    @staticmethod
    def _user_peer(chat):
        """Получатель, который Bot API не адресует: @username или
        +телефон — только аккаунт владельца (пред-маршрутизация)."""
        s = str(chat or '').strip()
        return s.startswith('@') or s.startswith('+')

    def op_send(self, req):
        chat = req['chat']
        account_pref = self._account_pref(req, 'send')
        # reply_to: плоский параметр схемы тула (модель шлёт плоско)
        # ИЛИ внутри kwargs (CLI --reply-to кладёт туда); API
        # sendMessage его поддерживает (прецедент send_media)
        kwargs = dict(req.get('kwargs') or {})
        reply_to = req.get('reply_to')
        if reply_to is not None:
            kwargs['reply_to'] = reply_to
        kwargs, need_md = self._md_kwargs(kwargs)
        text = self._md_text(req['text'], need_md)
        if account_pref == 'bot' and self._user_peer(chat):
            raise CommandError(
                'send: получатель @username/+телефон — так бот не '
                'адресует; нужен аккаунт владельца (account="user")')
        if self._user_peer(chat):
            # @username/+телефон — Bot API так не адресует: аккаунт
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'send: получатель @username/+телефон — только от '
                    'аккаунта владельца; user-клиент не подключён '
                    '(agent status → user_login)')
            msg = uapi.send_message(chat, text, **kwargs)
            account = 'user'
        else:
            msg, account = self._bot_else_user(
                'send',
                lambda: self.api.send_message(chat, text, **kwargs),
                # UserApi: parse_mode 'HTML' маппится, лишние kwargs
                # (reply_markup и пр.) поглощаются — без кнопок
                lambda u: u.send_message(chat, text, **kwargs),
                chat=chat, account_pref=account_pref)
        self._mark_sent()
        self._log_sent(chat, msg, req['text'], 'send',
                       kwargs.get('reply_to'), account=account)
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                # эхо: текст из ответа API (фолбэк — отправленный);
                # клиент сверяет его со своим — искажения пути видны
                'text': (msg or {}).get('text') or req['text'],
                # кто отправил (авто-маршрутизация §5.2 rev): модель
                # честно доводит это владельцу
                'account': account}

    def op_forward(self, req):
        """Пересылка (forwardMessage) или копия (copyMessage, без шапки).

        Параметры: mode (forward|copy), to — куда, from — откуда,
        mid — номер сообщения-источника.

        Авто-маршрутизация (§5.2 rev): forward — бот первый, 400/403
        (нет доступа/прав) — фолбэк на аккаунт владельца; to —
        @username/+телефон — сразу аккаунт (Bot API так не адресует).
        copy — только бот: copyMessage это метод Bot API, у аккаунта
        аналога нет (UserApi.copy_message честно отказывает), поэтому
        username/телефон-получатель для copy — ошибка без попыток.
        """
        mode = str(req.get('mode') or 'forward')
        to, frm, mid = req.get('to'), req.get('from'), req.get('mid')
        if to is None or frm is None or mid is None:
            raise CommandError('forward: нужны to (куда), from (откуда), '
                               'mid (номер сообщения)')
        account_pref = self._account_pref(req, 'forward')
        if account_pref == 'bot' and self._user_peer(to):
            raise CommandError(
                'forward: получатель @username/+телефон — так бот не '
                'адресует; нужен аккаунт владельца (account="user")')
        if mode == 'copy' and account_pref == 'user':
            raise CommandError(
                'forward copy: copyMessage — метод Bot API; у аккаунта '
                'владельца аналога нет — mode=forward или account=bot')
        if self._user_peer(to):
            if mode == 'copy':
                raise CommandError(
                    'forward copy: получатель @username/+телефон — '
                    'copyMessage это метод Bot API (только id); '
                    'перешли через forward')
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'forward: получатель @username/+телефон — только от '
                    'аккаунта владельца; user-клиент не подключён '
                    '(agent status → user_login)')
            resp = uapi.forward_message(frm, to, mid)
            account = 'user'
        else:
            def bot_call():
                if mode == 'copy':
                    return self.api.copy_message(frm, to, mid)
                return self.api.forward_message(frm, to, mid)

            def user_call(u):
                return u.forward_message(frm, to, mid)

            resp, account = self._bot_else_user('forward', bot_call,
                                                user_call, chat=to,
                                                account_pref=account_pref)
        resp = resp if isinstance(resp, dict) else {}
        self._log_sent(to, resp, f'({mode} {frm}:{mid})', 'forward',
                       account=account)
        return {'mode': mode, 'chat_id': to,
                'message_id': resp.get('message_id'),
                'date': resp.get('date'),
                'account': account}

    def op_pin(self, req):
        """Закрепить сообщение.

        Bot: pinChatMessage (с silent). Личка: закрепление работает
        без прав (проверено живьём 2026-12-19); группа/supergroup:
        нужны права админа «закрепление сообщений» (can_pin_messages) —
        без них Telegram отвечает «not enough rights»; 400/403 —
        фолбэк на аккаунт владельца (silent у аккаунта не передаётся).
        Квитанция: {chat_id, message_id, account}.
        """
        chat, mid = req.get('chat'), req.get('mid')
        if chat is None or mid is None:
            raise CommandError('pin: нужны chat и mid (номер сообщения)')
        _, account = self._bot_else_user(
            'pin',
            lambda: self.api.pin_chat_message(chat, mid,
                                              silent=bool(req.get('silent'))),
            lambda u: u.pin_chat_message(chat, mid),
            chat=chat)
        return {'chat_id': chat, 'message_id': mid, 'account': account}

    def op_unpin(self, req):
        """Открепить: mid — конкретное сообщение, all — все
        (unpinAllChatMessages — метод Bot API, у аккаунта аналога нет).
        Личка: работает без прав (проверено живьём 2026-12-19); группа —
        как у pin; 400/403 — фолбэк на аккаунт владельца.
        Квитанция: {chat_id, message_id, account} или {chat_id, all}."""
        chat = req.get('chat')
        if chat is None:
            raise CommandError('unpin: нужен chat')
        if req.get('all'):
            if not hasattr(self.api, 'unpin_all_chat_messages'):
                raise CommandError('unpin --all: unpinAllChatMessages — '
                                   'метод Bot API; укажи mid')
            self.api.unpin_all_chat_messages(chat)
            return {'chat_id': chat, 'all': True}
        mid = req.get('mid')
        if mid is None:
            raise CommandError('unpin: нужен mid (номер сообщения) '
                               'или all=true')
        _, account = self._bot_else_user(
            'unpin',
            lambda: self.api.unpin_chat_message(chat, mid),
            lambda u: u.unpin_chat_message(chat, mid),
            chat=chat)
        return {'chat_id': chat, 'message_id': mid, 'account': account}

    def op_pinned(self, req):
        """Самое свежее закреплённое сообщение чата (getChat →
        chat.pinned_message).

        Bot API не отдаёт полный список закреплённых — только
        самое свежее (поле Chat.pinned_message); pinned=null —
        ничего не закреплено. User-режим: chat_to_dict закреплений
        не содержит — честная ошибка (полный список возможен через
        MTProto channels.getPinnedMessages — не реализован).
        Квитанция: {ok, chat_id, pinned: {message_id, date, text,
        media, author} | null}."""
        chat = req.get('chat')
        if chat is None:
            raise CommandError('pinned: нужен chat')
        if not hasattr(self.api, 'unpin_all_chat_messages'):
            raise CommandError('pinned: только bot-режим '
                               '(getChat.pinned_message); user-режим '
                               'не реализован')
        data = self.api.get_chat(chat) or {}
        pinned = data.get('pinned_message')
        if not isinstance(pinned, dict):
            return {'chat_id': chat, 'pinned': None}
        d = _agent_msg({'update_id': 0, 'message': pinned}) or {}
        return {'chat_id': chat,
                'pinned': {'message_id': pinned.get('message_id'),
                           'date': pinned.get('date'),
                           'text': (d.get('text') or '')[:500],
                           'media': d.get('media'),
                           'author': d.get('author')}}

    def op_send_later(self, req):
        rec = {'send_at': req['send_at'], 'chat': req['chat'],
               'text': req['text'], 'kwargs': req.get('kwargs') or {},
               'tries': 0}
        with self.lock:
            self.queue.append(rec)
        return {'chat_id': rec['chat'], 'send_at': rec['send_at']}

    def op_schedule(self, req):
        """Инструмент schedule (п54 v2): задания планировщика —
        задача для харнеса (автономный ход). Только админ (явная
        проверка, как у cd/MCP: неадмин и так получает промпт без
        инструментов, но создавать задания должен только админ —
        решение владельца 2026-12-18).

        add: текст-инструкция + ровно одно расписание (in/at/every);
        chat — строковый id чата (решение 2026-12-21: хранимый ключ);
        пропущен — текущий чат хода (инъекция в сессию чата
        создания). del — отмена по id; list — активные задания.
        Квитанции list/add содержат when_str — человекочитаемую
        дату срабатывания (решение 2026-12-21). Ошибки —
        CommandError: харнес превратит в строку для модели, цикл не
        падает."""
        if not getattr(self, '_harness_is_admin', False):
            raise CommandError('schedule доступен только '
                               'администратору')
        sch = self.scheduler
        if sch is None:
            raise CommandError('планировщик недоступен: расписание не '
                               'строилось (демон без харнеса?)')
        action = str(req.get('action') or '').strip().lower()
        if action == 'list':
            jobs = sch.list_jobs()
            now = time.time()
            return {'ok': True, 'count': len(jobs),
                    'jobs': [{'id': j['id'], 'chat': j['chat'],
                              'type': j['type'], 'kind': j['kind'],
                              'text': j['text'], 'when': j.get('when'),
                              'name': j.get('name'),
                              'when_str': scheduler_mod.format_when(
                                  j.get('when')),
                              'in_str': scheduler_mod.format_delta(
                                  j.get('when'), now=now),
                              'recur_str': scheduler_mod.format_recur(
                                  j.get('recur')),
                              'interval_sec': j.get('interval_sec')}
                             for j in jobs]}
        if action == 'del':
            job_id = str(req.get('id') or '').strip()
            name = str(req.get('name') or '').strip()
            if not job_id and not name:
                raise CommandError('для del нужен id задания или имя')
            if name and not job_id:
                job = sch.delete_by_name(name)
                target = name
            else:
                job = sch.delete(job_id)
                target = job_id
            if job is None:
                raise CommandError(f'задание {target!r} не найдено')
            return {'ok': True, 'deleted': job}
        if action != 'add':
            raise CommandError(f'неизвестное действие schedule: '
                               f'{action!r} (add|del|list)')
        text = str(req.get('text') or '').strip()
        if not text:
            raise CommandError('для add нужен текст-инструкция задания')
        chat = str(req.get('chat') or '').strip()
        if not chat:
            # пропущен chat — текущий чат хода (решение 2026-12-21:
            # событие внедряется в сессию чата создания)
            chat = str(getattr(self, '_harness_chat', None) or '').strip()
        if not chat:
            raise CommandError('не указан чат: укажи chat (id чата — '
                               'строка)')
        given = [s for s in ('in', 'at', 'every')
                 if req.get(s) is not None and str(req[s]).strip()]
        if len(given) != 1:
            raise CommandError('нужно ровно одно расписание: in '
                               '(N + s/m/h/d, любое целое: 30m, 90m, '
                               '2h) | at (HH:MM | ДД.ММ.ГГГГ ЧЧ:ММ | '
                               'день недели «понедельник 09:30») | '
                               'every (интервал N + s/m/h/d ИЛИ '
                               'якорный повтор: «daily 09:00» / '
                               '«будни 09:00» / «пн 09:30»)')
        name = str(req.get('name') or '').strip() or None
        try:
            if given[0] == 'in':
                job = sch.add(chat, text, 'task', name=name,
                              when=time.time()
                              + scheduler_mod.parse_duration(req['in']))
            elif given[0] == 'at':
                job = sch.add(chat, text, 'task', name=name,
                              when=scheduler_mod.parse_at(req['at']))
            else:
                job = sch.add(chat, text, 'task', name=name,
                              **scheduler_mod.parse_every(req['every']))
        except scheduler_mod.ScheduleError as e:
            raise CommandError(str(e))
        # when_str + recur_str рядом с when — человекочитаемая дата и
        # расписание повтора (решение владельца 2026-12-21: модель не
        # конвертирует unix-ts в голове)
        job['when_str'] = scheduler_mod.format_when(job.get('when'))
        job['recur_str'] = scheduler_mod.format_recur(job.get('recur'))
        return {'ok': True, 'job': job}

    def op_skip(self, req):
        self._mark_sent()
        return {}

    def op_typing(self, req):
        chat = req['chat']
        self.api.send_chat_action(chat)
        return {'chat_id': chat, 'action': 'typing'}

    def op_send_media(self, req):
        kind = req.get('kind')
        chat = req['chat']
        src = req['source']
        caption = req.get('caption')
        reply_id = req.get('reply_to')
        silent = bool(req.get('silent'))
        # Подпись не трогаем: send_photo/document/voice не принимают
        # parse_mode ни в Bot API, ни в UserApi — markdown в подписи
        # остался бы plain (как и было); честнее не заявлять разметку
        if kind not in ('photo', 'document', 'voice', 'sticker'):
            raise CommandError(f'неизвестный тип медиа: {kind!r}')
        account_pref = self._account_pref(req, 'send_media')

        def bot_call():
            if kind == 'photo':
                return self.api.send_photo(chat, src, caption,
                                           reply_id, silent)
            if kind == 'document':
                return self.api.send_document(chat, src, caption,
                                              reply_id, silent)
            if kind == 'voice':
                return self.api.send_voice(chat, src, caption,
                                           reply_id, silent)
            return self.api.send_sticker(chat, src, reply_id, silent)

        def user_call(u):
            if kind == 'photo':
                return u.send_photo(chat, src, caption, reply_id, silent)
            if kind == 'document':
                return u.send_document(chat, src, caption, reply_id, silent)
            if kind == 'voice':
                return u.send_voice(chat, src, caption, reply_id, silent)
            return u.send_sticker(chat, src, reply_id, silent)

        if account_pref == 'bot' and self._user_peer(chat):
            raise CommandError(
                'send_media: получатель @username/+телефон — так бот не '
                'адресует; нужен аккаунт владельца (account="user")')
        if self._user_peer(chat):
            # @username/+телефон — Bot API так не адресует: аккаунт
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'send_media: получатель @username/+телефон — только '
                    'от аккаунта владельца; user-клиент не подключён '
                    '(agent status → user_login)')
            msg, account = user_call(uapi), 'user'
        else:
            msg, account = self._bot_else_user(
                'send_media', bot_call, user_call, chat=chat,
                account_pref=account_pref)
        self._mark_sent()
        self._log_sent(chat, msg, caption or f'[{kind}]', 'media',
                       reply_id, media=kind, account=account)
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                'account': account}

    def op_edit(self, req):
        """Правка отправленного: текст — editMessageText; медиа-сообщение
        (фото/видео/документ с подписью) Telegram не даёт править как
        текст («message can't be edited») — фолбэк на editMessageCaption
        (править подпись). Прочие ошибки проходят наверх как есть.

        Авто-маршрутизация (§5.2 rev): бот правит только свои сообщения;
        400/403 (не его сообщение / нет прав) — фолбэк на аккаунт
        владельца (правит свои в любом чате)."""
        chat, mid = req['chat'], req['mid']
        kwargs, need_md = self._md_kwargs(req.get('kwargs') or {})
        text = self._md_text(req['text'], need_md)

        def bot_call():
            try:
                return self.api.edit_message_text(chat, mid, text,
                                                  **kwargs)
            except TelegramError as e:
                if not _looks_like_caption_error(e):
                    raise
                cap_kwargs = {k: v for k, v in kwargs.items()
                              if k != 'reply_markup'}
                return self.api.edit_message_caption(chat, mid, text,
                                                     **cap_kwargs)

        def user_call(u):
            try:
                return u.edit_message_text(chat, mid, text, **kwargs)
            except UserApiError:
                return u.edit_message_caption(chat, mid, text, **kwargs)

        msg, account = self._bot_else_user('edit', bot_call, user_call,
                                           chat=chat)
        self._log_sent(chat, msg, req['text'], 'edit', account=account)
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id', mid),
                'date': (msg or {}).get('date'),
                'account': account}

    def op_delete(self, req):
        chat, mid = req['chat'], req['mid']
        # Авто-маршрутизация (§5.2 rev): нет прав бота (400/403 — чужое
        # сообщение в группе без админки) — фолбэк на аккаунт владельца
        _, account = self._bot_else_user(
            'delete',
            lambda: self.api.delete_message(chat, mid),
            lambda u: u.delete_message(chat, mid),
            chat=chat)
        # Метка в истории чата (решение владельца 2026-12-19, пункт 5):
        # удаление БОТОМ помечается deleted_at — запись ФИЗИЧЕСКИ не
        # удаляется и остаётся в поиске с меткой «[удалено: время]».
        # Bot API событий об удалениях чужих сообщений не передаёт
        # (сверено с чейнджлогом) — хук покрывает удаления самого бота;
        # внешние удаления в bot-режиме не обнаружимы (ограничение
        # принято владельцем 2026-12-19). Харнес выключен — стора нет.
        if self._chathistory is not None:
            self._chathistory.mark_deleted(chat, mid)
        return {'chat_id': chat, 'message_id': mid, 'account': account}

    def op_react(self, req):
        chat, mid, emoji = req['chat'], req['mid'], req['emoji']
        # Авто-маршрутизация (§5.2 rev): 400/403 — фолбэк на аккаунт
        _, account = self._bot_else_user(
            'react',
            lambda: self.api.set_message_reaction(chat, mid, emoji),
            lambda u: u.set_message_reaction(chat, mid, emoji),
            chat=chat)
        # Аудит (запрос владельца 2026-12-22): до этого в client.log
        # попадала только фолбэк-маршрутизация — успешная реакция
        # ботом не оставляла следа (у send есть _log_sent). Строка —
        # при КАЖДОЙ реакции, независимо от пути (бот/аккаунт)
        self.log.info('react: чат=%s сообщение=%s эмодзи=%s '
                      'аккаунт=%s', chat, mid, emoji, account)
        return {'chat_id': chat, 'message_id': mid, 'reaction': emoji,
                'account': account}

    def op_flag(self, req):
        """Регистрация попытки промпт-хака: счётчик + бан при превышении."""
        author = str(req.get('author') or '').strip()
        if not author:
            raise CommandError('не указан автор')
        if author in self.admins_set:
            raise CommandError(f'{author} — администратор: флаг не ставится')
        reason = req.get('reason')
        self.log.info('промпт-хак: флаг author=%s причина=%r', author, reason)
        thr = self.cfg.hack_ban_threshold
        with self.lock:
            self.hacks[author] = self.hacks.get(author, 0) + 1
            if thr is not None and self.hacks[author] > thr \
                    and author not in self.banned:
                self.banned.add(author)
                # Событие бана в общий лог: строка бана + хвост
                # последних сообщений автора (обрезаны до 500 симв.)
                self.log.warning('промпт-хак: бан author=%s порог=%s',
                                 author, thr)
                tail_limit = self.cfg.ban_log_messages
                if tail_limit > 0:
                    tail = [m for m in reversed(self.inbox)
                            if str(m.get('author_id')) == author
                            ][:tail_limit]
                    for m in reversed(tail):
                        text = str(m.get('text') or '')[:500]
                        self.log.warning('бан хвост: author=%s mid=%s '
                                         'текст=%r',
                                         author, m.get('message_id'), text)
        return {'flagged': author, 'reason': reason}

    def op_allow_stranger(self, req):
        author = str(req.get('author') or '').strip()
        if not author:
            raise CommandError('не указан автор')
        with self.lock:
            if author not in self.stranger_ok:
                self.stranger_ok.add(author)
        self.log.info('незнакомец разрешён: author=%s', author)
        return {'allowed': author}

    def op_whitelist(self, req):
        """Белый список на лету (PROPOSALS.md п19): add/del ID автора в
        filt_allow памяти демона. Конфиг пишет клиент (agent
        whitelist-add/del) — демон только память, перечитывания конфига
        на лету нет (решение владельца 2026-12-18). Режим open:
        список не используется — отказ."""
        action = str(req.get('action') or '').strip().lower()
        author = str(req.get('id') or '').strip()
        if action not in ('add', 'del'):
            raise CommandError('whitelist: action — add или del')
        if not author:
            raise CommandError('whitelist: не указан id')
        if self.mode == 'open':
            raise CommandError(
                'whitelist: список не используется (режим open — '
                'белый список не задан)')
        with self.lock:
            if action == 'add':
                if author in self.filt_allow:
                    return {'ok': True, 'action': 'add', 'id': author,
                            'noop': True}
                self.filt_allow.add(author)
                added = True
            else:
                if author not in self.filt_allow:
                    raise CommandError(f'whitelist: id {author} не в '
                                       'списке')
                self.filt_allow.discard(author)
                added = False
            snapshot = sorted(self.filt_allow)
        self.log.info('белый список на лету: %s id=%s → %s',
                      'добавлен' if added else 'удалён', author, snapshot)
        return {'ok': True, 'action': action, 'id': author,
                'allow': snapshot}

    def op_strangers(self, req):
        with self.lock:
            return {'strangers': [{'author_id': a, 'name': e['name'],
                                   'first_seen': e['first_seen']}
                                  for a, e in self.strangers.items()],
                    'allowed': sorted(self.stranger_ok)}

    def op_chats(self, req):
        """Чаты: бот-стор (inbox) + диалоги аккаунта владельца.

        Dual-режим (§5.2 rev): chats — одна тулза на оба источника.
        chats — чаты бот-потока (стор inbox: всего/непрочитанных);
        dialogs — диалоги аккаунта владельца (UserApi.get_dialogs:
        id/название/тип/непрочитанные), поле есть только при
        подключённом user-клиенте. total_unread — по бот-потоку.
        """
        with self.lock:
            lines = list(self.inbox)
            read = min(self.cursor, len(lines))
        by_chat = {}
        for i, d in enumerate(lines):
            cid = d.get('chat_id')
            e = by_chat.setdefault(str(cid), {'chat_id': cid,
                                              'title': d.get('chat') or '',
                                              'total': 0, 'unread': 0})
            e['total'] += 1
            if not e['title'] and d.get('chat'):
                e['title'] = d['chat']
            if i >= read:
                e['unread'] += 1
        chats_list = sorted(by_chat.values(),
                            key=lambda e: (-e['unread'], str(e['chat_id'])))
        out = {'total_unread': sum(e['unread'] for e in chats_list),
               'chats': chats_list}
        uapi = self._route_user_api()
        if uapi is not None:
            try:
                out['dialogs'] = uapi.get_dialogs(limit=CHATS_DIALOGS_CAP)
            except Exception:
                # аккаунт недоступен (сеть/FloodWait исчерпан) — бот-
                # часть остаётся честной, dialogs опускаем
                self.log.warning('chats: диалоги аккаунта не получены',
                                 exc_info=True)
        return out

    def op_contacts(self, req):
        """Адресная книга аккаунта владельца (срез «контакты»,
        одобрение владельца 2026-12-20): UserApi.get_contacts (MTProto
        contacts.GetContacts) — гибрид: кеш в демоне с TTL
        (CONTACTS_CACHE_TTL) + fresh=true (живой вызов), поиск по
        релевантности (_rank_contacts).

        fresh=true или кеш протух — живой запрос к Telegram (кеш
        обновляется); иначе — кеш (сеть не трогается). query — поиск
        по релевантности. Только админ (персональные данные третьих
        лиц — явный страж, как у cd/save_media). Аккаунт не
        подключён — честная ошибка; сбой живого вызова — наверх
        (устаревший кеш при ошибке не отдаём)."""
        if not getattr(self, '_harness_is_admin', False):
            raise CommandError('contacts доступен только '
                               'администратору')
        uapi = self._route_user_api()
        if uapi is None:
            raise CommandError(
                'contacts: только аккаунт владельца; user-клиент не '
                'подключён (agent status → user_login)')
        fresh = bool(req.get('fresh'))
        now = time.time()
        cache = getattr(self, '_contacts_cache', None)
        if (not fresh and cache is not None
                and now - cache['at'] < CONTACTS_CACHE_TTL):
            items = cache['items']
            cached = True
            age = now - cache['at']
        else:
            items = uapi.get_contacts()
            self._contacts_cache = {'at': time.time(), 'items': items}
            cached = False
            age = 0.0
        try:
            limit = (int(req['limit']) if req.get('limit') is not None
                     else CONTACTS_LIMIT_DEFAULT)
        except (TypeError, ValueError):
            raise CommandError(
                'contacts: limit должен быть целым числом') from None
        limit = max(1, min(limit, CONTACTS_LIMIT_CAP))
        query = str(req.get('query') or '').strip()
        out = {'total': len(items), 'cached': cached,
               'cache_age_sec': int(age), 'limit': limit}
        if query:
            hits = _rank_contacts(items, query, limit)
            out['query'] = query
            out['matched'] = len(hits)
            out['items'] = hits
        else:
            out['items'] = items[:limit]
        return out

    def op_export_records(self, req):
        chat = str(req.get('chat'))
        with self.lock:
            recs = [d for d in self.inbox
                    if str(d.get('chat_id')) == chat]
        return {'records': recs}

    def op_sent(self, req):
        """Журнал исходящих (п43): хвост sent_log — что демон
        отправлял в чаты (диагностика доставки).

        limit — сколько последних записей (1..200, по умолчанию 50);
        chat — фильтр по ID чата (сравнение через str — устойчиво к
        batch/сокет-клиентам, как у op_wait); origin — фильтр по пути
        отправки (SENT_ORIGINS; неизвестный — ошибка с перечнем).
        Квитанция: {count, messages} — новые сверху. Журнал в ОЗУ:
        стирается при рестарте демона.
        """
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError('sent: limit — целое число') from None
        limit = max(1, min(limit, 200))
        chat = req.get('chat')
        origin = req.get('origin')
        if origin is not None:
            origin = str(origin)
            if origin not in SENT_ORIGINS:
                raise CommandError(
                    f'sent: неизвестный origin: {origin!r} (допустимы: '
                    + ', '.join(sorted(SENT_ORIGINS)) + ')')
        with self.lock:
            log = list(self.sent_log)
        if chat is not None:
            cs = str(chat)
            log = [r for r in log if str(r.get('chat_id')) == cs]
        if origin is not None:
            log = [r for r in log if r.get('origin') == origin]
        tail = log[-limit:]
        return {'count': len(tail), 'messages': list(reversed(tail))}

    def op_history(self, req):
        """История чата (персистентный аудит chat_history.db) —
        чтение для CLI (agent chat-history). В отличие от тула
        chat_history (форматированная строка для LLM), квитанция —
        структура: {count, total, messages} — новые сверху; total —
        всего совпадений под фильтрами (диагностика: «count ==
        limit» иначе неоднозначно). Поля записи: id (внутренний —
        курсор before_id), date, chat_id, message_id, author,
        author_id, out (исходящее ли — Telegram не отдаёт боту его
        собственные сообщения, их пишет демон), origin (путь
        отправки), deleted_at, text — ПОЛНЫЙ текст (аудит; кап
        1000 — только выдача тула), фолбэк на транскрипт
        голосовых. Фильтры (LLM-ревью 2026-12-20): reply_to — номер
        сообщения, на который был ответ; media — тип медиа или
        'any'; before_id — курсор пагинации (id < before_id);
        regex — query как регулярное выражение (регистр не важен,
        битый паттерн — CommandError; слишком сложный паттерн —
        отказ до запуска матча → CommandError, ReDoS-страховка).
        Харнес выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        query = req.get('query')
        query = str(query) if query is not None else None
        author = req.get('author')
        author = str(author) if author is not None else None
        since = self._chathistory_arg_time(req, 'since', prefix='history')
        until = self._chathistory_arg_time(req, 'until', prefix='history')
        reply_to = self._chathistory_arg_int(req, 'reply_to',
                                             prefix='history')
        before_id = self._chathistory_arg_int(req, 'before_id',
                                              prefix='history')
        media = self._chathistory_arg_media(req, prefix='history')
        regex = bool(req.get('regex'))
        if regex and query:
            try:
                re.compile(query)
            except re.error as e:
                raise CommandError(
                    f'history: regex — битый паттерн: {e}') from None
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError(
                'history: limit — целое число') from None
        limit = max(1, min(limit, chathistory.SEARCH_LIMIT_CAP))
        try:
            rows = self._chathistory.search(
                query=query, chat=req.get('chat'), author=author,
                since=since, until=until, limit=limit, reply_to=reply_to,
                media=media, before_id=before_id, regex=regex)
            total = self._chathistory.count(
                query=query, chat=req.get('chat'), author=author,
                since=since, until=until, reply_to=reply_to,
                media=media, before_id=before_id, regex=regex)
        except (chathistory.RegexTimeout,
                chathistory.RegexTooComplex):
            # ReDoS-страховка: модель/CLI видят отказ (тайм-аут или
            # предрегуляную отсечку сложного паттерна), а не пустую
            # выдачу (решение владельца 2026-12-20; сообщение —
            # решение владельца 2026-12-21: достаточно тайм-аутного)
            raise CommandError(
                f'history: regex — тайм-аут '
                f'({chathistory.REGEX_TIMEOUT_SEC:g} с): паттерн '
                'слишком сложный — упрости его или сузь фильтры '
                '(chat/since/until)') from None
        messages = []
        for date, cid, mid, auth, deleted_at, raw, rid in rows:
            try:
                rec = json.loads(raw)
            except (ValueError, TypeError):
                rec = {}
            aid = rec.get('author_id')
            messages.append({
                # id — внутренний (курсор before_id для пагинации;
                # решение 2026-12-20 — курсор по внутреннему id,
                # message_id уникален только внутри чата)
                'id': rid,
                'date': date, 'chat_id': cid, 'message_id': mid,
                'author': auth,
                # ID строкой в обоих направлениях: входящие приходят
                # строкой (_agent_msg), исходящие — число из getMe;
                # диагностика сравнивает/фильтрует — типы равны
                'author_id': str(aid) if aid is not None else None,
                'out': bool(rec.get('out')),
                'origin': rec.get('origin'),
                'deleted_at': deleted_at,
                'text': str(rec.get('text') or rec.get('transcript')
                            or '')})
        return {'count': len(messages), 'total': total,
                'messages': messages}

    def op_sessions(self, req):
        """Сессии харнеса: у каких чатов есть диалог (число сообщений
        истории). Харнес выключен — честная ошибка."""
        if self.harness is None:
            raise CommandError('харнес не запущен (harness.enabled=false)')
        sessions = self.harness.sessions.chats()
        return {'sessions': [{'chat_id': cid, 'messages': len(s.history)}
                             for cid, s in sorted(sessions.items(),
                                                  key=lambda kv: str(kv[0]))]}

    def op_session_history(self, req):
        """История сессии харнеса: чтение чужого диалога («админу все
        сообщения и все истории»). limit — хвост истории (1..500, по
        умолчанию 50). Ключ сессии — chat_id строкой."""
        if self.harness is None:
            raise CommandError('харнес не запущен (harness.enabled=false)')
        cid = req.get('chat')
        if cid is None:
            raise CommandError('session_history: нужен chat')
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 500))
        sessions = self.harness.sessions.chats()
        s = sessions.get(str(cid))
        if s is None:
            raise CommandError(f'сессии для чата {cid} нет')
        hist = [dict(m) for m in s.history]
        return {'chat': cid, 'count': len(hist), 'messages': hist[-limit:]}

    def op_chat_history(self, req):
        """Поиск по персистентной истории чата (chat_history.db).

        HARNESS.md «Персистентная история чата» (решение владельца
        2026-12-19). В отличие от export_records (inbox — ОЗУ, горячее
        окно внешнего агента), история переживает рестарт демона
        и /wipe. Тулз только админский (гейт harness.handle:
        tools=None у неадмина), поэтому chat не указан — поиск по
        всем чатам (аудит «админу все», как session_history).

        Аргументы: query — подстрока в сообщениях (регистр не важен,
        включая кириллицу); chat — фильтр по чату (id); author —
        фильтр по автору: имя (регистр не важен) или ID (решение
        владельца 2026-12-20); since/until —
        unix-время (date >= since, date <= until); limit — потолок
        выдачи (1..200, по умолчанию 50). Фильтры пагинации и
        медиа (LLM-ревью 2026-12-20): reply_to — номер сообщения,
        на который был ответ; media — тип медиа или 'any';
        before_id — курсор: записи старше внутреннего id (в
        выдаче упёрся в limit — футер с курсором следующей
        страницы); regex — query как регулярное выражение (регистр
        не важен; в выдаче помечается, какое поле сматчилось; битый
        паттерн — CommandError; слишком сложный паттерн — отказ до
        запуска матча → CommandError, ReDoS-страховка). Выдача —
        построчно: дата, чат,
        автор, message_id, текст (кап CHATHISTORY_TEXT_CAP
        символов); удалённым сообщениям — метка «[удалено: время]»
        (запись физически НЕ удалена); исходящим (ответы бота —
        Telegram не отдаёт их в getUpdates, их пишет демон) —
        «[исх.]» у автора. Явный chat и ноль записей (стор и live) —
        подсказка CHATHISTORY_NO_MATCH_HINT: поиск без chat (по всем
        чатам). Харнес выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        query = req.get('query')
        query = str(query) if query is not None else None
        author = req.get('author')
        author = str(author) if author is not None else None
        since = self._chathistory_arg_time(req, 'since')
        until = self._chathistory_arg_time(req, 'until')
        reply_to = self._chathistory_arg_int(req, 'reply_to')
        before_id = self._chathistory_arg_int(req, 'before_id')
        media = self._chathistory_arg_media(req)
        regex = bool(req.get('regex'))
        if regex and query:
            try:
                re.compile(query)
            except re.error as e:
                raise CommandError(
                    f'chat_history: regex — битый паттерн: {e}') from None
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError(
                'chat_history: limit — целое число') from None
        limit = max(1, min(limit, chathistory.SEARCH_LIMIT_CAP))
        try:
            rows = self._chathistory.search(
                query=query, chat=req.get('chat'), author=author,
                since=since, until=until, limit=limit, reply_to=reply_to,
                media=media, before_id=before_id, regex=regex)
        except (chathistory.RegexTimeout,
                chathistory.RegexTooComplex):
            # ReDoS-страховка: модель видит отказ (тайм-аут или
            # предрегуляную отсечку сложного паттерна), а не пустую
            # выдачу (решение владельца 2026-12-20; сообщение —
            # решение владельца 2026-12-21: достаточно тайм-аутного)
            raise CommandError(
                f'chat_history: regex — тайм-аут '
                f'({chathistory.REGEX_TIMEOUT_SEC:g} с): паттерн '
                'слишком сложный — упрости его или сузь фильтры '
                '(chat/since/until)') from None
        # Live-ветка (§5.2 rev): явный чат без записей в сторе бота —
        # выгрузка истории с аккаунта владельца. Воспроизводимы
        # клиентски только базовые фильтры (query/author/since/
        # until): пагинация (before_id), медиа и regex — концепции
        # персистентного стора, при них live не подключаем.
        if (not rows and req.get('chat') is not None
                and not regex and before_id is None and reply_to is None
                and media is None):
            live = self._chat_history_live(req.get('chat'), query,
                                           author, since, until, limit)
            if live is not None:
                return live
        return self._format_chathistory(rows, query, req.get('chat'),
                                        author, limit,
                                        reply_to=reply_to, media=media,
                                        before_id=before_id,
                                        regex=query if regex else None)

    def _chat_history_live(self, chat, query, author, since, until,
                           limit):
        """Live-ветка chat_history: история с аккаунта владельца
        (UserApi.export_history, §5.2 rev — одни тулзы, источник
        выбирает демон).

        Активируется вызывающим: явный чат, в сторе бота записей нет.
        user-клиент не подключён — None (вернётся пустой стор-
        результат как есть). Ошибка выгрузки (чат не найден/сеть) →
        CommandError честным текстом. Фильтры повторяются
        клиентски: query (подстрока, регистр не важен), author
        (имя или ID), since/until (unix-время). При фильтрах
        выгружаем окно limit*4 (свежие сообщения могли не сматчиться)
        и обрезаем до limit."""
        uapi = self._route_user_api()
        if uapi is None:
            return None
        filtered = bool(query or author or since is not None
                        or until is not None)
        fetch = limit * 4 if filtered else limit
        try:
            msgs = uapi.export_history(chat, limit=fetch)
        except UserApiError as e:
            raise CommandError(f'chat_history: {e}') from None
        q = str(query).lower() if query else None
        a = str(author).lower() if author else None
        rows = []
        for m in msgs:
            text = str(m.get('text') or '')
            if q and q not in text.lower():
                continue
            if a:
                who = str(m.get('author') or '').lower()
                aid = str(m.get('author_id') or '')
                if a not in who and a != aid:
                    continue
            try:
                date = float(m.get('date') or 0)
            except (TypeError, ValueError):
                date = 0.0
            if since is not None and date < float(since):
                continue
            if until is not None and date > float(until):
                continue
            rows.append(m)
            if len(rows) >= limit:
                break
        return self._format_account_history(rows, query, author, chat,
                                            limit, filtered)

    def _format_account_history(self, rows, query, author, chat, limit,
                                truncated_window=False):
        """Live-история → текст построчно; формат как у
        _format_chathistory (дата | чат | автор | #mid, затем текст),
        заголовок честно помечает источник (аккаунт владельца, не
        стор). truncated_window — фильтры сужали окно выгрузки:
        футер предупреждает, что старое не проверялось. Пустая
        выдача — подсказка про поиск без chat (чат всегда явный)."""
        head = (f'chat_history: записей {len(rows)} '
                '(источник: аккаунт владельца — live-выгрузка)')
        filters = []
        if query:
            filters.append(f'query="{query}"')
        if author:
            filters.append(f'author="{author}"')
        filters.append(f'chat={chat}')
        head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not rows:
            lines.append('Ничего не найдено.')
            lines.append(CHATHISTORY_NO_MATCH_HINT)
        else:
            for m in rows:
                who = str(m.get('author') or m.get('author_id') or '?')
                if m.get('out'):
                    who += ' [исх.]'
                lines.append(f'{_fmt_unix(m.get("date"))} | чат {chat} | '
                             f'{who} | #{m.get("message_id")}')
                text = str(m.get('text') or '')
                media = m.get('media')
                if media:
                    text = f'[{media}]' + (f' {text}' if text else '')
                if text:
                    lines.append(text)
            if truncated_window:
                lines.append('(фильтры сужали окно выгрузки — более '
                             'старые сообщения не проверялись)')
        return '\n'.join(lines)

    def op_stats(self, req):
        """Агрегаты истории чата (сокет-оп — CLI agent chat-stats):
        GROUP BY автор/день + фильтры chat/since/until. Квитанция —
        структура: {group_by, total_records, groups:[{key, count,
        chars, words}]}. Харнес выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        group_by, chat, since, until, limit = \
            self._stats_args(req, 'stats')
        groups = self._chathistory.stats(group_by=group_by, chat=chat,
                                         since=since, until=until,
                                         limit=limit)
        total = self._chathistory.count(chat=chat, since=since,
                                        until=until)
        return {'group_by': group_by, 'total_records': total,
                'groups': groups}

    def op_chat_stats(self, req):
        """Агрегаты истории чата (тулз chat_stats — для модели):
        таблица построчно «ключ: N записей, X симв., Y слов» +
        заголовок с группировкой и фильтрами. В отличие от
        chat_history (список записей) — сводные данные. Харнес
        выключен — честная ошибка."""
        if self._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        group_by, chat, since, until, limit = \
            self._stats_args(req, 'chat_stats')
        groups = self._chathistory.stats(group_by=group_by, chat=chat,
                                         since=since, until=until,
                                         limit=limit)
        return self._format_chathistory_stats(groups, group_by, chat,
                                              since, until, limit)

    def _stats_args(self, req, prefix):
        """Разбор и валидация аргументов агрегатов: group_by
        (author/day), chat, since/until, limit. Мусор — CommandError
        (конвенция ясного отказа)."""
        group_by = req.get('group_by')
        group_by = str(group_by) if group_by is not None else 'author'
        if group_by not in ('author', 'day'):
            raise CommandError(
                f'{prefix}: group_by — author или day')
        chat = req.get('chat')
        since = self._chathistory_arg_time(req, 'since', prefix=prefix)
        until = self._chathistory_arg_time(req, 'until', prefix=prefix)
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            raise CommandError(
                f'{prefix}: limit — целое число') from None
        return group_by, chat, since, until, max(1, limit)

    def _format_chathistory_stats(self, groups, group_by, chat, since,
                                  until, limit):
        """Агрегаты → таблица построчно (для модели). Заголовок —
        группировка и фильтры; на группу — «ключ: N записей, X
        симв., Y слов»; при упоре в limit — намёк сузить фильтр."""
        head = f'chat_stats: групп {len(groups)} ({group_by})'
        filters = []
        if chat is not None and str(chat) != '':
            filters.append(f'chat={chat}')
        if since is not None:
            filters.append(f'since={since}')
        if until is not None:
            filters.append(f'until={until}')
        if filters:
            head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not groups:
            lines.append('Нет записей под фильтрами.')
            return '\n'.join(lines)
        for g in groups:
            lines.append(f"{g['key']}: {g['count']} записей, "
                         f"{g['chars']} симв., {g['words']} слов")
        if len(groups) >= limit:
            lines.append('Групп может быть больше — сузь фильтр '
                         '(chat/since/until) или увеличь limit')
        return '\n'.join(lines)

    @staticmethod
    def _chathistory_arg_time(req, key, prefix='chat_history'):
        """Числовой аргумент (unix-время) или None; мусор —
        CommandError (модели/CLI ясный отказ, а не тихий игнор)."""
        v = req.get(key)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            raise CommandError(
                f'{prefix}: {key} — unix-время (число)') from None

    @staticmethod
    def _chathistory_arg_int(req, key, prefix='chat_history'):
        """Целочисленный аргумент (reply_to/before_id) или None;
        мусор — CommandError (конвенция ясного отказа)."""
        v = req.get(key)
        if v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            raise CommandError(
                f'{prefix}: {key} — целое число') from None

    @staticmethod
    def _chathistory_arg_media(req, prefix='chat_history'):
        """Аргумент media: тип из CHAT_HISTORY_MEDIA_TYPES или
        'any' (любое медиа); мусор — CommandError со списком
        типов (конвенция ясного отказа, LLM-ревью 2026-12-20)."""
        v = req.get('media')
        if v is None or str(v) == '':
            return None
        mv = str(v)
        if mv not in CHAT_HISTORY_MEDIA_TYPES:
            raise CommandError(
                f'{prefix}: media — тип из списка: '
                + ', '.join(CHAT_HISTORY_MEDIA_TYPES))
        return mv

    def _format_chathistory(self, rows, query, chat, author, limit,
                            reply_to=None, media=None, before_id=None,
                            regex=None):
        """Результаты поиска → текст построчно (для модели). Заголовок:
        число записей и фильтры; на запись — «дата | чат | автор |
        #mid», затем текст (усечён), удалённым — «[удалено: время]».
        Выдача упёрлась в limit — футер с курсором следующей
        страницы: before_id = внутренний id самой старой записи
        выдачи (пагинация по внутреннему id, LLM-ревью 2026-12-20 —
        message_id уникален только внутри чата). regex — паттерн
        (не None): режим регулярного выражения; на записи — метка
        «[match→поля]», какие значимые поля сматчил regex (LLM-
        ревью #1082 — иначе тихий матч по автору/цитате был бы
        unexpected)."""
        head = f'chat_history: записей {len(rows)}'
        if len(rows) >= limit:
            head += f' (показано {limit} — возможно, есть ещё)'
        filters = []
        if query:
            filters.append(f'query="{query}"')
        if regex:
            filters.append('regex')
        if chat is not None and str(chat) != '':
            filters.append(f'chat={chat}')
        if author:
            filters.append(f'author="{author}"')
        if reply_to is not None:
            filters.append(f'reply_to={reply_to}')
        if media:
            filters.append(f'media={media}')
        if before_id is not None:
            filters.append(f'before_id={before_id}')
        if filters:
            head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not rows:
            lines.append('Ничего не найдено.')
            if chat is not None and str(chat) != '':
                lines.append(CHATHISTORY_NO_MATCH_HINT)
            return '\n'.join(lines)
        for date, cid, mid, auth, deleted_at, raw, rid in rows:
            try:
                rec = json.loads(raw)
            except (ValueError, TypeError):
                rec = {}
            who = auth or rec.get('author') or '?'
            if rec.get('out'):
                who += ' [исх.]'
            line = (f'{_fmt_unix(date)} | чат {cid} | {who} | '
                    f'#{mid}')
            if regex:
                fields = _regex_matched_fields(rec, regex)
                if fields:
                    line += f' [match→{",".join(fields)}]'
            lines.append(line)
            text = _chathistory_text(rec)
            if text:
                lines.append(text)
            if deleted_at is not None:
                lines.append(f'[удалено: {_fmt_unix(deleted_at)}]')
        if len(rows) >= limit:
            lines.append(f'Следующая страница (старее): '
                         f'before_id={rows[-1][6]}')
        return '\n'.join(lines)

    def op_stop(self, req):
        self.stop_event.set()
        return {'stopping': True, 'pid': os.getpid()}

    def op_restart(self, req):
        """Перезапуск без гонки (фаза 16).

        Прямой «stop + serve» гонится: agent stop асинхронна (старый
        демон живёт ~2 с), serve сразу после получает «сессия уже
        работает» — и замена не поднимается. Здесь: квитанция уходит
        сразу, спавним detached-дочку с флагом ожидания (она ждёт
        освобождения порта и поднимает serve), этот демон
        останавливается после дренажа очереди харнеса — модель успевает
        доехать ответом-подтверждением в чат.
        """
        # Оп получает весь запрос (сокет: params + op/auth; харнес:
        # аргументы инструмента) — «нет аргументов» = всё кроме op/auth
        extra = sorted(k for k in (req or {}) if k not in ('op', 'auth'))
        if extra:
            raise CommandError('у restart нет аргументов (см. help agent)')
        with self.lock:
            if self._restarting:
                # п46: информативный отказ — что держит дренаж и сколько
                # осталось до форс-стопа (сухое «уже выполняется»
                # модель принимала за вечное зависание)
                raise CommandError(self._restart_busy_hint())
            self._restarting = True
            self._restart_deadline = time.time() + self._drain_timeout
        try:
            # п46: значение флага — секунды ожидания порта для дочки
            # (дренаж + запас): дочка не сдаётся раньше, чем старый
            # демон гарантированно мёртв (координация потолков).
            # RESTART_REPORT_ENV: pid старого демона для отчёта замены
            # (фича 2026-12-22: отчёт на ЛЮБОЙ перезапуск — вызов
            # инструмента и CLI agent restart сходятся здесь)
            proc = spawn_detached(
                [], self.ctx,
                extra_env={RESTART_WAIT_ENV:
                           str(self._drain_timeout + RESTART_PORT_MARGIN),
                           RESTART_REPORT_ENV: str(os.getpid())})
        except OSError as e:
            with self.lock:
                self._restarting = False
            raise CommandError(
                f'не удалось запустить замену демона: {e}') from e
        self.log.info('демон: перезапуск запрошен pid=%s — замена pid=%s '
                      'ждёт порт; стоп после дренажа харнеса',
                      os.getpid(), proc.pid)
        threading.Thread(target=self._restart_stop, daemon=True).start()
        return {'restarting': True, 'pid': os.getpid(),
                'child_pid': proc.pid, 'port': self.cfg.agent_port,
                'drain_sec': self._drain_timeout}

    def _report_restart(self):
        """Отчёт о перезапуске демона в чат бота (фича, решение
        владельца 2026-12-22: демон перезапущен — замена подаёт отчёт;
        охват — ЛЮБОЙ перезапуск: вызов инструмента restart и CLI
        agent restart сходятся в op_restart, который ставит флаг
        RESTART_REPORT_ENV). Канал — _confirm_chat() (личка первого
        админа, тот же канал, что у задач на подтверждение). Вызывается
        из run() в фоне. Сбой отправки — warning в лог (отчёт
        декоративен, демон от него не падает)."""
        if not self._restart_report_from:
            return    # обычный старт — отчёт не нужен
        chat = self._confirm_chat()
        if chat is None:
            self.log.warning('отчёт о перезапуске: админы не настроены '
                             '— отчёт пропущен')
            return
        note = (f'🔄 Демон перезапущен: pid {self._restart_report_from}'
                f' → pid {os.getpid()}, версия v{__version__}')
        try:
            self.api.send_message(chat, note)
            self.log.info('отчёт о перезапуске: отправлен в чат %s', chat)
        except Exception as e:
            self.log.warning('отчёт о перезапуске: сбой отправки: %s', e)

    def _push_bot_menu(self):
        """Пуш меню команд бота на старте (решение владельца
        2026-12-22: ручной setcommands удалён — меню пушится само).
        Админ-список (start/status/stop/wipe), только личные чаты
        (scope=all_private_chats — в группах админ-меню не светим),
        описания по-русски. Best-effort: сбой вызова — warning в лог,
        демон жив (меню не критично для конвейера). Идемпотентно —
        перезапуск перезатирает меню тем же списком. Вызывается из
        run() в фоне (прецедент _report_restart)."""
        try:
            self.api.set_my_commands([dict(c) for c in BOT_ADMIN_COMMANDS],
                                     scope='all_private_chats',
                                     language_code='ru')
            names = ', '.join('/' + c['command'] for c in BOT_ADMIN_COMMANDS)
            self.log.info('демон: меню бота запушено: %s (личные чаты)',
                          names)
        except Exception as e:
            self.log.warning('демон: меню бота не запушено: %s', e)

    def _restart_busy_hint(self):
        """Подсказка при повторном restart (п46): что держит дренаж
        (занятый ход / размер очереди) и сколько до форс-стопа.
        Вызывается под lock не обязана — состояния берёт под lock."""
        with self.lock:
            busy = self._harness_busy
            pending = (self._harness_q.qsize()
                       if self._harness_q is not None else 0)
            deadline = self._restart_deadline
        hold = []
        if busy:
            hold.append('занят ход харнеса')
        if pending:
            hold.append(f'очередь: {pending}')
        left = (deadline - time.time()) if deadline else 0.0
        if left > 0:
            return ('перезапуск уже выполняется: демон дренирует харнес'
                    + (f' ({", ".join(hold)})' if hold else '')
                    + f' — форс-стоп через ~{left:.0f} с')
        return ('перезапуск уже выполняется: потолок дренажа превышен — '
                'демон завершается (форс-стоп)')

    def _restart_stop(self):
        """Стоп после дренажа: пока worker отвечает или очередь не пуста
        — ждём (ответ-подтверждение должен доехать в чат); потолок
        self._drain_timeout (п46: конфиг harness.restart_drain_timeout;
        п50 ч.2: эффективный потолок = max(конфиг, SHELL_MAX_TIMEOUT) —
        «при остановке демон выбирает больший таймаут», решение
        владельца 2026-12-22) — потом форс-стоп (демон не висит вечно).
        """
        deadline = time.time() + self._drain_timeout
        while time.time() < deadline:
            with self.lock:
                busy = self._harness_busy
                pending = (self._harness_q.qsize()
                           if self._harness_q is not None else 0)
            if not busy and not pending:
                break
            time.sleep(0.2)
        else:
            self.log.warning('демон: перезапуск — харнес не опустел за '
                             '%g с — форс-стоп', self._drain_timeout)
        self.stop_event.set()

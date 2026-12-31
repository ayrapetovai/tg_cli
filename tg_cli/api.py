"""Клиент Telegram Bot API на чистой стандартной библиотеке (urllib).

Плюс MockApi — офлайн-симуляция для demo-режима (работает без токена
и без сети, возвращает правдоподобные фейковые данные).
"""

import http.client
import json
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

API_BASE = 'https://api.telegram.org'
USER_AGENT = 'tg-cli/1.0 (console client)'


class TelegramError(Exception):
    """Ошибка Telegram API или проблемы сети."""

    def __init__(self, description, error_code=None):
        super().__init__(description)
        self.description = str(description)
        self.error_code = error_code
        self.is_timeout = False  # сетевой таймаут (не ошибка API)
        # 429 Too Many Requests: серверная пауза до повтора, сек
        # (parameters.retry_after; п73.3 — ретраи её уважают)
        self.retry_after = None


# Остатки ввода секрета в терминале (баг-репорт установки, Linux,
# Python 3.14): вставка буфера посылает терминал маркерами bracketed
# paste (ESC[200~ … ESC[201~), кроме них — прочие CSI-
# последовательности, управляющие символы и пробелы (переносы строк
# при вставке). Токен/api_hash/api_id/телефон/код легально только из
# печатных символов без пробелов: strip() убирает лишь края, а мусор
# внутри попадает в URL запроса и роняет вызов (http.client
# InvalidURL «URL can't contain control characters» — установщик
# падал на login вместо понятной ошибки).
_CSI_RE = re.compile('\x1b\\[[0-?]*[ -/]*[@-~]')


def sanitize_secret(raw, keep_ws=False):
    """Очистка секрета от остатков ввода в терминале.

    Убирает CSI-последовательности (маркеры bracketed paste и прочие),
    управляющие символы и пробелы (краевые и внутренние). keep_ws=True
    (облачный пароль 2FA — пробелы в нём легальны) — пробелы
    сохраняются. None/'' → ''."""
    if not raw:
        return ''
    text = _CSI_RE.sub('', raw)
    out = []
    for ch in text:
        if ch.isspace():
            if keep_ws:
                out.append(ch)
            continue
        if ch.isprintable():
            out.append(ch)
    return ''.join(out)


def _guess_type(filename):
    ctype, _ = mimetypes.guess_type(str(filename))
    return ctype or 'application/octet-stream'


def _retry_after(payload):
    """429 Too Many Requests: серверная пауза parameters.retry_after
    (сек, float) или None — нет/мусор (п73.3)."""
    if not isinstance(payload, dict):
        return None
    params = payload.get('parameters')
    ra = params.get('retry_after') if isinstance(params, dict) else None
    if isinstance(ra, (int, float)) and ra > 0:
        return float(ra)
    return None


class MediaOpts:
    """Опции отправки медиа (п155 R0917): caption — подпись, reply_to —
    номер сообщения-ответа, silent — без уведомления. Группировка
    хвостовых аргументов _send_media (обёртки send_photo/send_
    document/send_voice/send_sticker)."""

    def __init__(self, caption=None, reply_to=None, silent=False):
        self.caption = caption
        self.reply_to = reply_to
        self.silent = silent


@dataclass
class PollConfig:
    """Флаги опроса send_poll (п155 R0917): is_anonymous — анонимно,
    quiz — викторина (correct_option_ids — 0-based индексы
    правильных), multiple — несколько ответов, shuffle — перемешивание
    вариантов, hide_results — результаты только после закрытия,
    revote — повторное голосование (None — не задан). dataclass —
    полей больше пяти, __init__ генерируемый (прецедент — Command в
    commands_core). Группировка хвоста send_poll в один объект;
    время/доставка/тексты — PollExtra (второй объект пары)."""

    is_anonymous: bool = True
    quiz: bool = False
    correct_option_ids: object = None
    multiple: bool = False
    shuffle: bool = False
    hide_results: bool = False
    revote: object = None


@dataclass
class PollExtra:
    """Дополнительные параметры опроса send_poll (п155 R0917):
    open_period/close_date — время жизни (секунды/epoch; лимиты
    5–2628000 — валидация на вызывающем), reply_to — сообщение-
    ответ, silent — без уведомления, explanation — пояснение
    викторины, description — описание опроса. Второй объект пары
    (флаги — PollConfig)."""

    open_period: object = None
    close_date: object = None
    reply_to: object = None
    silent: bool = False
    explanation: object = None
    description: object = None


class ApiTransportMixin:
    """Транспорт: вызовы методов API (form-data/multipart) и скачивание файлов.

    Перенос из TelegramApi (R0904 — п150)."""

    # ---- транспорт ---------------------------------------------------------
    def call(self, method, socket_timeout=None, **params):
        """POST form-data вызов метода API.

        socket_timeout — таймаут сокета отдельно от self.timeout (нужен
        watch для коротких чанков поллинга).
        """
        params = {k: value for k, value in params.items() if value is not None}
        body = urllib.parse.urlencode(params).encode('utf-8')
        req = urllib.request.Request(f'{self.base_url}/{method}', data=body)
        req.add_header('User-Agent', USER_AGENT)
        return self._parse(self._open(req, socket_timeout))

    def call_multipart(self, method, fields, files):
        """POST multipart/form-data (загрузка файлов).

        files: {имя_поля: (имя_файла, bytes, content_type)}
        """
        boundary = '----tgcliboundary' + os.urandom(8).hex()
        body = bytearray()
        for name, value in fields.items():
            if value is None:
                continue
            body += (f'--{boundary}\r\n'
                     f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                     f'{value}\r\n').encode('utf-8')
        for name, (filename, content, ctype) in files.items():
            body += (f'--{boundary}\r\n'
                     f'Content-Disposition: form-data; name="{name}"; '
                     f'filename="{filename}"\r\n'
                     f'Content-Type: {ctype}\r\n\r\n').encode('utf-8')
            body += content
            body += b'\r\n'
        body += f'--{boundary}--\r\n'.encode('utf-8')

        req = urllib.request.Request(f'{self.base_url}/{method}',
                                     data=bytes(body))
        req.add_header('Content-Type', f'multipart/form-data; boundary={boundary}')
        req.add_header('User-Agent', USER_AGENT)
        return self._parse(self._open(req))

    def get_file(self, file_id):
        """getFile: метаданные файла по file_id."""
        return self.call('getFile', file_id=file_id)

    def download_file(self, file_id, dest_dir='.'):
        """getFile + скачивание по file_path. Возвращает (Path, info)."""
        info = self.get_file(file_id)
        url = f"{API_BASE}/file/bot{self.token}/{info['file_path']}"
        req = urllib.request.Request(url)
        req.add_header('User-Agent', USER_AGENT)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout * 2) as resp:
                content = resp.read()
        except urllib.error.HTTPError as e:
            raise TelegramError(f'Не удалось скачать файл: HTTP {e.code}') from None
        except urllib.error.URLError as e:
            raise TelegramError(f'Ошибка сети: {e.reason}') from None
        dest = Path(dest_dir) / Path(info['file_path']).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        return dest, info

    def fetch_file(self, file_id):
        """getFile + скачивание В ПАМЯТЬ (без диска): bytes по file_id.

        Для vision харнеса (п58.1): картинка уходит модели data-URL —
        файл на диске не нужен (чувствительные образы не должны
        оставлять следов; уборка temp-каталога при жёстком убийстве
        процесса — best effort). download_file оставлен для случаев,
        когда файл на диске нужен (agent download, транскрипция
        голосовых — движку нужен путь). Ошибки — TelegramError, как у
        download_file."""
        info = self.get_file(file_id)
        url = f"{API_BASE}/file/bot{self.token}/{info['file_path']}"
        req = urllib.request.Request(url)
        req.add_header('User-Agent', USER_AGENT)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout * 2) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            raise TelegramError(f'Не удалось скачать файл: HTTP {e.code}') from None
        except urllib.error.URLError as e:
            raise TelegramError(f'Ошибка сети: {e.reason}') from None


class ApiSendMixin:
    """Отправка (текст/опрос/действие), правка, удаление, закрепление,
    реакции, пересылка сообщений. Медиа-отправка — в ApiMediaSendMixin.

    Перенос из TelegramApi (R0904 — п150); медиа-методы вынесены в
    ApiMediaSendMixin (R0904 — п179)."""

    def send_message(self, chat_id, text, reply_to=None, silent=False, **extra):
        """sendMessage: отправка текстового сообщения."""
        return self.call('sendMessage', chat_id=chat_id, text=text,
                         reply_to_message_id=reply_to,
                         disable_notification=silent or None, **extra)

    def send_chat_action(self, chat_id, action='typing'):
        # sendChatAction: индикатор «печатает…» виден ~5 секунд;
        # обновление — повторным вызовом (команда agent typing)
        """sendChatAction: индикатор действия («печатает…» и т.п.)."""
        return self.call('sendChatAction', chat_id=chat_id, action=action)

    def answer_callback_query(self, callback_query_id, text=None):
        # Нажатие inline-кнопки «погашается» (убирается крутилка);
        # text — всплывающее уведомление нажатому (необязательно)
        """answerCallbackQuery: погасить нажатие inline-кнопки."""
        return self.call('answerCallbackQuery',
                         callback_query_id=callback_query_id, text=text)

    def send_poll(self, chat_id, question, options, poll=None, extra=None):
        # Нативный опрос Telegram (п138; п140 — актуализация под Bot API
        # 10.5): poll — PollConfig (флаги опроса), extra — PollExtra
        # (время/доставка/тексты); options — формат InputPollOption ({"text": ...};
        # JSON-строка — транспорт call urlencode, как reply_markup); лимиты:
        # вопрос ≤300, опций 1–12 по ≤100 символов, open_period/close_date
        # 5–2628000 с (валидация — на вызывающем: демон op_send_poll, CLI).
        # Пустые значения НЕ шлём (urlencode превращает None в «None» —
        # сервер терпел, но это мусор в запросе).
        """sendPoll: нативный опрос Telegram (PollConfig/PollExtra)."""
        cfg = poll or PollConfig()
        ext = extra or PollExtra()
        params = {'chat_id': chat_id, 'question': question,
                  'options': json.dumps([{'text': str(o)} for o in options],
                                        ensure_ascii=False),
                  'is_anonymous': bool(cfg.is_anonymous),
                  'type': 'quiz' if cfg.quiz else 'regular'}
        if ext.reply_to is not None:
            params['reply_parameters'] = json.dumps(
                {'message_id': int(ext.reply_to)})
        if ext.silent:
            params['disable_notification'] = True
        if cfg.correct_option_ids:
            params['correct_option_ids'] = json.dumps(
                sorted(int(i) for i in cfg.correct_option_ids))
        if ext.open_period is not None:
            params['open_period'] = int(ext.open_period)
        if ext.close_date is not None:
            params['close_date'] = int(ext.close_date)
        if cfg.multiple:
            params['allows_multiple_answers'] = True
        if cfg.shuffle:
            params['shuffle_options'] = True
        if cfg.hide_results:
            params['hide_results_until_closes'] = True
        if cfg.revote is not None:
            params['allows_revoting'] = bool(cfg.revote)
        if ext.explanation:
            params['explanation'] = str(ext.explanation)
        if ext.description:
            params['description'] = str(ext.description)
        return self.call('sendPoll', **params)

    def edit_message_text(self, chat_id, message_id, text, **extra):
        # extra: parse_mode (Bot API) — для разметки markdown-редактора
        """editMessageText: правка текста сообщения."""
        return self.call('editMessageText', chat_id=chat_id,
                         message_id=message_id, text=text, **extra)

    def edit_message_caption(self, chat_id, message_id, caption, **extra):
        # подпись медиа-сообщения (фото/видео/документ); extra: parse_mode
        """editMessageCaption: правка подписи медиа-сообщения."""
        return self.call('editMessageCaption', chat_id=chat_id,
                         message_id=message_id, caption=caption, **extra)

    def delete_message(self, chat_id, message_id):
        """deleteMessage: удаление сообщения."""
        return self.call('deleteMessage', chat_id=chat_id, message_id=message_id)

    def edit_message_reply_markup(self, chat_id, message_id):
        # Снятие inline-кнопок: пустая клавиатура убирает кнопки с
        # сообщения, текст остаётся (запрос владельца 2026-12-22:
        # кнопки запроса на подтверждение исчезают после нажатия
        # текстом/кнопкой и по таймауту)
        """editMessageReplyMarkup: снять inline-кнопки (пустая клавиатура)."""
        return self.call('editMessageReplyMarkup', chat_id=chat_id,
                         message_id=message_id,
                         reply_markup='{"inline_keyboard": []}')

    def set_message_reaction(self, chat_id, message_id, emoji):
        # ReactionType emoji: [{"type":"emoji","emoji":"👍"}]. Установка
        # — живой тест 2026-12-20 в личном чате (True; старый комментарий
        # «бот в личном чате поставить не может» — неверен). Снятие —
        # пустой список reaction принят API (тоже True, там же тест) —
        # в тулз react пока не выведено. Ошибки Bot API (права,
        # удалённое сообщение) — наверх как есть.
        """set_message_reaction: реакция-эмодзи на сообщение."""
        reaction = json.dumps([{'type': 'emoji', 'emoji': str(emoji)}],
                              ensure_ascii=False)
        return self.call('setMessageReaction', chat_id=chat_id,
                         message_id=message_id, reaction=reaction)

    def forward_message(self, from_chat_id, chat_id, message_id):
        """forwardMessage: пересылка сообщения из чата в чат."""
        return self.call('forwardMessage', from_chat_id=from_chat_id,
                         chat_id=chat_id, message_id=message_id)

    def copy_message(self, from_chat_id, chat_id, message_id,
                     silent=False):
        """Копия без шапки пересылки (copyMessage): сообщение выглядит
        заново отправленным ботом, дата — текущая."""
        return self.call('copyMessage', from_chat_id=from_chat_id,
                         chat_id=chat_id, message_id=message_id,
                         disable_notification=bool(silent) or None)

    def pin_chat_message(self, chat_id, message_id, silent=False):
        # личка: закрепление без прав (проверено живьём 2026-12-19);
        # группа/supergroup: нужны права «закрепление сообщений»
        """pinChatMessage: закрепить сообщение."""
        return self.call('pinChatMessage', chat_id=chat_id,
                         message_id=message_id,
                         disable_notification=bool(silent) or None)

    def unpin_chat_message(self, chat_id, message_id=None):
        """unpinChatMessage: снять закрепление сообщения."""
        params = {'chat_id': chat_id}
        if message_id is not None:
            params['message_id'] = message_id
        return self.call('unpinChatMessage', **params)

    def unpin_all_chat_messages(self, chat_id):
        """unpinAllChatMessages: снять все закрепления чата."""
        return self.call('unpinAllChatMessages', chat_id=chat_id)


class ApiMediaSendMixin:
    """Отправка медиа: фото/документ/голосовое/стикер/видео/аудио/
    анимация/видеокружок — тонкие обёртки над _send_media.

    Выделено из ApiSendMixin (R0904 — п179; прецедент п150:
    TelegramApi делился на миксины). _send_media остаётся в
    TelegramApi (как и другие приватные хелперы п150)."""

    def send_photo(self, chat_id, photo, caption=None, reply_to=None,
                   silent=False):
        """sendPhoto: отправка фото."""
        return self._send_media('sendPhoto', 'photo', chat_id, photo,
                                MediaOpts(caption, reply_to, silent))

    def send_document(self, chat_id, doc, caption=None, reply_to=None,
                      silent=False):
        """sendDocument: отправка документа."""
        return self._send_media('sendDocument', 'document', chat_id, doc,
                                MediaOpts(caption, reply_to, silent))

    def send_voice(self, chat_id, voice, caption=None, reply_to=None,
                   silent=False):
        """sendVoice: отправка голосовой заметки."""
        return self._send_media('sendVoice', 'voice', chat_id, voice,
                                MediaOpts(caption, reply_to, silent))

    def send_sticker(self, chat_id, sticker, reply_to=None, silent=False):
        # sticker: file_id или путь к .webp/.tgs/.webm. Эмодзи Bot API НЕ
        # принимает (sticker — только file_id/URL/загрузка): не-ASCII
        # строка — эмодзи, отказываем понятно, а не «wrong remote file
        # identifier» от Telegram.
        """sendSticker: отправка стикера (file_id/URL/локальный .webp)."""
        sticker = str(sticker)
        if not os.path.exists(sticker) and not sticker.isascii():
            raise TelegramError(
                'Bot API не принимает эмодзи как стикер — укажи file_id '
                'или путь к .webp-файлу')
        return self._send_media('sendSticker', 'sticker', chat_id, sticker,
                                MediaOpts(None, reply_to, silent))

    # п175 (решение владельца 2026-12-30): видео/аудио/анимация/
    # видеокружок — тонкие обёртки над _send_media (source: URL/
    # file_id/локальный путь — как у остальных)

    def send_video(self, chat_id, video, caption=None, reply_to=None,
                   silent=False):
        """sendVideo: отправка видео (загрузка ≤50 МБ, по file_id —
        больше)."""
        return self._send_media('sendVideo', 'video', chat_id, video,
                                MediaOpts(caption, reply_to, silent))

    def send_audio(self, chat_id, audio, caption=None, reply_to=None,
                   silent=False):
        """sendAudio: отправка аудио (title/performer — вне объёма
        п175)."""
        return self._send_media('sendAudio', 'audio', chat_id, audio,
                                MediaOpts(caption, reply_to, silent))

    def send_animation(self, chat_id, animation, caption=None,
                       reply_to=None, silent=False):
        """sendAnimation: отправка анимации (GIF/беззвучное видео)."""
        return self._send_media('sendAnimation', 'animation', chat_id,
                                animation,
                                MediaOpts(caption, reply_to, silent))

    def send_video_note(self, chat_id, video_note, reply_to=None,
                        silent=False):
        """sendVideoNote: отправка видеокружка (квадратное видео;
        caption НЕ принимается — Bot API)."""
        return self._send_media('sendVideoNote', 'video_note', chat_id,
                                video_note,
                                MediaOpts(None, reply_to, silent))


class ApiChatsMixin:
    """Аккаунт и чаты: getMe/getUpdates, сведения о чате, меню команд.

    Перенос из TelegramApi (R0904 — п150)."""

    # ---- методы Bot API ------------------------------------------------------
    def get_me(self):
        """getMe: данные бота."""
        return self.call('getMe')

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, allowed_updates=None):
        # allowed_updates: список типов апдейтов (JSON-строкой — Telegram
        # принимает её в form-теле); message_reaction нужен явный список
        """getUpdates: получение апдейтов (long polling, offset/allowed_updates)."""
        if allowed_updates is not None:
            allowed_updates = json.dumps(allowed_updates)
        return self.call('getUpdates', offset=offset,
                         timeout=timeout or None, limit=limit,
                         socket_timeout=socket_timeout,
                         allowed_updates=allowed_updates)

    def get_chat(self, chat_id):
        """getChat: информация о чате."""
        return self.call('getChat', chat_id=chat_id)

    def get_chat_member_count(self, chat_id):
        """getChatMemberCount: число участников чата."""
        return self.call('getChatMemberCount', chat_id=chat_id)

    def leave_chat(self, chat_id):
        """leaveChat: выход из чата."""
        return self.call('leaveChat', chat_id=chat_id)

    def get_user_profile_photos(self, user_id, offset=None, limit=100):
        """getUserProfilePhotos: фотографии профиля пользователя."""
        params = {'user_id': user_id, 'limit': limit}
        if offset is not None:
            params['offset'] = offset
        return self.call('getUserProfilePhotos', **params)

    def set_my_commands(self, commands, scope=None, language_code=None):
        """Меню команд бота (setMyCommands). scope — тип чатов
        ('all_private_chats' и др.; None — дефолт Telegram: везде)
        или готовый BotCommandScope dict ({'type': 'chat',
        'chat_id': ...} — меню конкретного чата, v1.48.193):
        Bot API ждёт BotCommandScope — JSON-объект {'type': ...},
        оборачиваем сами (строковый тип). language_code —
        локализация описаний (п88)."""
        params = {'commands': json.dumps(commands, ensure_ascii=False)}
        if scope:
            if isinstance(scope, dict):
                params['scope'] = json.dumps(scope, ensure_ascii=False)
            else:
                params['scope'] = json.dumps({'type': scope},
                                             ensure_ascii=False)
        if language_code:
            params['language_code'] = language_code
        return self.call('setMyCommands', **params)


class TelegramApi(ApiTransportMixin, ApiSendMixin,
                  ApiMediaSendMixin, ApiChatsMixin):
    """Тонкая обёртка над Bot API: call() + удобные методы."""

    def __init__(self, token, timeout=30.0):
        token = sanitize_secret(token)   # остатки ввода — чистим здесь
        if not token:
            raise TelegramError('Пустой токен бота')
        self.token = token
        self.timeout = timeout
        self.base_url = f'{API_BASE}/bot{token}'

    def _open(self, req, socket_timeout=None):
        timeout = self.timeout if socket_timeout is None else socket_timeout
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except http.client.InvalidURL as e:
            # Страховка: токен чистится в __init__ — URL всегда чистый;
            # ловушка на случай прочих источников битого URL (баг-репорт
            # установки: InvalidURL ронял вызов вместо понятной ошибки)
            raise TelegramError(f'Некорректный URL запроса: {e}') from None
        except urllib.error.HTTPError as e:
            raw = e.read().decode('utf-8', 'replace')
            try:
                payload = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                raise TelegramError(f'HTTP {e.code}: {raw[:200]}') from None
            err = TelegramError(payload.get('description', raw[:200]),
                                payload.get('error_code'))
            # 429: серверная пауза — ретраи её уважают (п73.3)
            err.retry_after = _retry_after(payload)
            raise err from None
        except urllib.error.URLError as e:
            err = TelegramError(f'Ошибка сети: {e.reason}')
            err.is_timeout = isinstance(getattr(e, 'reason', None), TimeoutError)
            raise err from None
        except (TimeoutError, OSError) as e:
            err = TelegramError(f'Таймаут/сбой соединения: {e}')
            err.is_timeout = True
            raise err from None

    def _parse(self, payload):
        if not payload.get('ok'):
            err = TelegramError(payload.get('description', 'Неизвестная ошибка'),
                                payload.get('error_code'))
            # 429 может прийти и с HTTP 200 (ok=false) — паузу тоже
            # читаем (п73.3)
            err.retry_after = _retry_after(payload)
            raise err
        return payload.get('result')

    def _send_media(self, method, field, chat_id, source, opts):
        """source: URL, file_id или локальный путь (тогда загружаем
        байты); opts — MediaOpts (подпись/ответ/тишина)."""
        extra = {'reply_to_message_id': opts.reply_to,
                 'disable_notification': bool(opts.silent) or None}
        source = str(source)
        if os.path.exists(source):
            content = Path(source).read_bytes()
            return self.call_multipart(
                method,
                {'chat_id': chat_id, 'caption': opts.caption, **extra},
                {field: (Path(source).name, content, _guess_type(source))})
        return self.call(method, chat_id=chat_id, **{field: source},
                         caption=opts.caption, **extra)


def _demo_fallback_peer(cid):
    """Фолбэк chat+sender для неизвестного id (демо-моки MockApi и
    MockUserApi): числовой id — int, имя «Чат <cid>»; отправитель —
    обезличенный собеседник."""
    cidv = int(cid) if cid.lstrip('-').isdigit() else cid
    chat = {'id': cidv, 'type': 'private',
            'first_name': f'Чат {cid}'}
    sender = {'id': 999000111, 'first_name': 'Собеседник'}
    return chat, sender


# Группы методов для диспетчера MockApi._fake (рефакторинг R0912:
# длинная цепочка if разбита на под-обработчики по категориям; тела
# перенесены в них дословно)
_FAKE_SEND_METHODS = ('sendMessage', 'sendPhoto', 'sendDocument',
                      'sendVoice', 'sendSticker', 'sendPoll',
                      # п175: видео/аудио/анимация/видеокружок
                      'sendVideo', 'sendAudio', 'sendAnimation',
                      'sendVideoNote')
_FAKE_CHATS_METHODS = ('getChat', 'getChatMemberCount',
                       'getUserProfilePhotos')
_FAKE_EDITS_METHODS = ('editMessageText', 'editMessageCaption',
                       'editMessageReplyMarkup', 'copyMessage',
                       'forwardMessage')
_FAKE_SIMPLE_METHODS = ('getMe', 'getUpdates', 'getFile')
_FAKE_NOOP_METHODS = ('sendChatAction', 'deleteMessage', 'pinChatMessage',
                      'unpinChatMessage', 'leaveChat', 'setMyCommands',
                      'setMessageReaction', 'answerCallbackQuery',
                      'unpinAllChatMessages')


class _MockApiState:
    """Счётчики и очередь демо-апдейтов MockApi (п154 R0902);
    token/base_url/timeout — прямыми (контракт TelegramApi)."""

    def __init__(self):
        self.message_id = 500
        self.reply_id = 1000
        self.update_id = 200
        self.reply_n = 0
        self.pending = []       # демо-апдейты (начальные — в MockApi.__init__)


class MockApi(TelegramApi):
    """Демо-режим: все методы возвращают фейковые данные, сеть не трогается."""

    # Фейковые ответы на отправку (чтобы режим chatting в демо был живым)
    _DEMO_REPLIES = (
        'Как дела? (демо-ответ)',
        'Понятно, продолжай! (демо)',
        'Интересно, расскажи подробнее. (демо)',
        'Согласен! (демо-ответ)',
    )

    def __init__(self):  # pylint: disable=super-init-not-called
        self.token = 'DEMO:123456789:abcdefghijklmnopqrstuvwxyz'
        self.base_url = 'https://demo.invalid'
        self.timeout = 5.0
        # Группировка атрибутов (п154 R0902): счётчики/очередь → _state;
        # token/base_url/timeout — прямыми (контракт TelegramApi).
        self._state = _MockApiState()
        now = int(time.time())
        self._state.pending = [
            {'update_id': 100, 'date': now, 'message': {
                'message_id': 1, 'date': now,
                'chat': {'id': 111111111, 'type': 'private',
                         'first_name': 'Алиса'},
                'from': {'id': 111111111, 'first_name': 'Алиса',
                         'username': 'alice_demo'},
                'text': 'Привет! Это демо-режим tg-cli — сеть не используется.'}},
            {'update_id': 101, 'date': now, 'message': {
                'message_id': 2, 'date': now,
                'chat': {'id': -1001234567890, 'type': 'supergroup',
                         'title': 'Демо-группа'},
                'from': {'id': 222222222, 'first_name': 'Борис'},
                'photo': [{'file_id': 'AgACdemo_pic', 'file_unique_id': 'x',
                           'width': 800, 'height': 600}],
                'caption': 'Смотри фото!'}},
            {'update_id': 102, 'date': now, 'message': {
                'message_id': 3, 'date': now,
                'chat': {'id': -1001234567890, 'type': 'supergroup',
                         'title': 'Демо-группа'},
                'from': {'id': 333333333, 'first_name': 'Сара',
                         'username': 'sara_demo'},
                'document': {'file_id': 'BwACdemo_doc',
                             'file_name': 'notes.txt',
                             'mime_type': 'text/plain'}}},
        ]

    def _schedule_reply(self, chat_id, text):
        """Фейковый входящий ответ в чат (для живого демо-chatting)."""
        self._state.reply_n += 1
        self._state.reply_id += 1
        self._state.update_id += 1
        cid = str(chat_id)
        if cid == '111111111':
            chat = {'id': 111111111, 'type': 'private',
                    'first_name': 'Алиса'}
            sender = {'id': 111111111, 'first_name': 'Алиса',
                      'username': 'alice_demo'}
        elif cid == '-1001234567890':
            # в группе отвечают по очереди Борис и Сара
            boris = self._state.reply_n % 2 == 1
            chat = {'id': -1001234567890, 'type': 'supergroup',
                    'title': 'Демо-группа'}
            sender = ({'id': 222222222, 'first_name': 'Борис'} if boris
                      else {'id': 333333333, 'first_name': 'Сара',
                            'username': 'sara_demo'})
        else:
            chat, sender = _demo_fallback_peer(cid)
        self._state.pending.append({
            'update_id': self._state.update_id, 'date': int(time.time()),
            'message': {
                'message_id': self._state.reply_id, 'date': int(time.time()),
                'chat': chat, 'from': sender,
                'text': f'{self._DEMO_REPLIES[self._state.reply_n % 4]} '
                        f'→ «{str(text)[:40]}»'}})

    def call(self, method, socket_timeout=None, **params):
        return self._fake(method, params)

    def call_multipart(self, method, fields, files):
        return self._fake(method, dict(fields))

    def download_file(self, file_id, dest_dir='.'):
        info = self._fake('getFile', {'file_id': file_id})
        dest = Path(dest_dir) / 'demo_file.txt'
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text('Это демо-файл, созданный MockApi в demo-режиме tg-cli.\n',
                        encoding='utf-8')
        return dest, info

    def fetch_file(self, file_id):
        # демо-режим: байты без сети и диска (п58.1)
        self._fake('getFile', {'file_id': file_id})
        return ('DEMO-IMAGE: файл не скачивался (demo-режим tg-cli).'
                ).encode('utf-8')

    def _fake_send(self, method, params):
        """Методы отправки (sendMessage/sendPhoto/sendDocument/
        sendVoice/sendSticker/sendPoll + п175: sendVideo/sendAudio/
        sendAnimation/sendVideoNote) — перенос дословный из _fake
        (диспетчер гарантирует, что method из _FAKE_SEND_METHODS)."""
        if method == 'sendMessage':
            self._state.message_id += 1
            self._schedule_reply(params.get('chat_id'),
                                 params.get('text', ''))
            return {'message_id': self._state.message_id, 'date': int(time.time()),
                    'chat': {'id': params.get('chat_id'), 'type': 'private',
                             'first_name': f'Чат {params.get("chat_id")}'},
                    'text': params.get('text', '')}

        if method in ('sendPhoto', 'sendDocument', 'sendVoice',
                      'sendSticker', 'sendVideo', 'sendAudio',
                      'sendAnimation', 'sendVideoNote'):
            self._state.message_id += 1
            field = {'sendPhoto': 'photo', 'sendDocument': 'document',
                     'sendVoice': 'voice', 'sendSticker': 'sticker',
                     # п175
                     'sendVideo': 'video', 'sendAudio': 'audio',
                     'sendAnimation': 'animation',
                     'sendVideoNote': 'video_note'}[method]
            if field == 'photo':
                media = [{'file_id': 'DEMOMEDIA', 'file_unique_id': 'demo'}]
            elif field == 'document':
                media = {'file_id': 'DEMOMEDIA', 'file_name': 'demo_file'}
            elif field == 'voice':
                media = {'file_id': 'DEMOMEDIA', 'duration': 3}
            elif field == 'video':
                media = {'file_id': 'DEMOMEDIA', 'duration': 10}
            elif field == 'audio':
                media = {'file_id': 'DEMOMEDIA', 'duration': 3}
            elif field == 'animation':
                media = {'file_id': 'DEMOMEDIA', 'duration': 2}
            elif field == 'video_note':
                media = {'file_id': 'DEMOMEDIA', 'length': 64,
                         'duration': 5}
            else:  # sticker
                media = {'file_id': 'DEMOMEDIA', 'emoji': '😀'}
            cid = params.get('chat_id')
            out = {'message_id': self._state.message_id, 'date': int(time.time()),
                   'chat': {'id': cid, 'type': 'private',
                            'first_name': f'Чат {cid}'},
                   field: media}
            # п175: у стикера и видеокружка caption в Bot API нет
            if field not in ('sticker', 'video_note'):
                out['caption'] = params.get('caption')
            return out

        # sendPoll (остаток группы — дословно)
        # п138/п140: нативный опрос — эхо вопроса/опций (options
        # приходит JSON-строкой — транспорт call; формат
        # InputPollOption — объекты {"text": ...}, строки — legacy)
        self._state.message_id += 1
        try:
            opts = json.loads(params.get('options') or '[]')
        except (TypeError, ValueError):
            opts = []
        cid = params.get('chat_id')
        texts = [o.get('text') if isinstance(o, dict) else str(o)
                 for o in opts]
        return {'message_id': self._state.message_id, 'date': int(time.time()),
                'chat': {'id': cid, 'type': 'private',
                         'first_name': f'Чат {cid}'},
                'poll': {'question': params.get('question'),
                         'options': [{'text': text, 'vote_count': 0}
                                     for text in texts],
                         'total_voter_count': 0,
                         'is_anonymous': True,
                         'type': params.get('type') or 'regular'}}

    def _fake_chats(self, method, params):
        """Чаты/профили (getChat/getChatMemberCount/
        getUserProfilePhotos) — перенос дословный из _fake."""
        if method == 'getChat':
            cid = params.get('chat_id')
            known = {
                111111111: {'id': 111111111, 'type': 'private',
                            'first_name': 'Алиса',
                            # как в реальном Bot API: getChat -> ChatPhoto
                            'photo': {'small_file_id': 'AQADdemo_alice_s',
                                      'small_photo_file_id':
                                          'AQADdemo_alice_b'}},
                -1001234567890: {'id': -1001234567890, 'type': 'supergroup',
                                 'title': 'Демо-группа'},
            }
            chat = str(cid)
            if chat.lstrip('-').isdigit() and int(chat) in known:
                return dict(known[int(chat)])
            if chat.startswith('@'):
                return {'id': 0, 'type': 'private', 'username': chat.lstrip('@'),
                        'first_name': f'Чат {chat}'}
            return {'id': cid, 'type': 'private',
                    'first_name': f'Чат {cid}'}

        if method == 'getChatMemberCount':
            return 42

        # getUserProfilePhotos (остаток группы — дословно)
        if str(params.get('user_id')) == '111111111':
            return {'total_count': 1, 'photos': [[{
                'file_id': 'AQADdemo_profile_alice',
                'file_unique_id': 'demo', 'width': 640, 'height': 640}]]}
        return {'total_count': 0, 'photos': []}

    def _fake_edits(self, method, params):
        """Редактирование/копирование/пересылка (editMessageText/
        editMessageCaption/editMessageReplyMarkup/copyMessage/
        forwardMessage) — перенос дословный из _fake."""
        if method == 'editMessageText':
            return {'message_id': params.get('message_id'),
                    'date': int(time.time()),
                    'chat': {'id': params.get('chat_id')},
                    'text': params.get('text')}

        # Хвост п55.6 (решение владельца 2026-12-26): методы, ранее
        # проваливавшиеся в хвостовой return True — явные (хвост стал
        # шумным отказом)
        if method == 'editMessageCaption':
            return {'message_id': params.get('message_id'),
                    'date': int(time.time()),
                    'chat': {'id': params.get('chat_id')},
                    'caption': params.get('caption')}

        if method == 'editMessageReplyMarkup':
            return {'message_id': params.get('message_id'),
                    'date': int(time.time()),
                    'chat': {'id': params.get('chat_id')}}

        if method == 'copyMessage':
            self._state.message_id += 1
            return {'message_id': self._state.message_id,
                    'date': int(time.time()),
                    'chat': {'id': params.get('chat_id')},
                    'text': '(демо)'}

        # forwardMessage (остаток группы — дословно)
        self._state.message_id += 1
        return {'message_id': self._state.message_id, 'date': int(time.time()),
                'forward_origin': {'type': 'hidden_user'},
                'chat': {'id': params.get('chat_id')}, 'text': '(демо)'}

    def _fake_simple(self, method, params):
        """Простые одиночные методы (getMe/getUpdates/getFile) —
        перенос дословный из _fake."""
        if method == 'getMe':
            return {'id': 777000111, 'is_bot': True,
                    'first_name': 'Демо-бот', 'username': 'demo_bot',
                    'can_join_groups': True,
                    'can_read_all_group_messages': False,
                    'supports_inline_queries': False}

        if method == 'getUpdates':
            # Дренаж накопившихся апдейтов (начальные + автоответы)
            out, self._state.pending = self._state.pending, []
            return out

        # getFile (остаток группы — дословно)
        return {'file_id': params.get('file_id'),
                'file_unique_id': 'demofile', 'file_size': 57,
                'file_path': 'documents/demo_file.txt'}

    def _fake(self, method, params):
        """Демо-ответ на метод Bot API: диспетчер по группам методов —
        под-обработчики _fake_send/_fake_chats/_fake_edits/_fake_simple
        (тела перенесены дословно); неизвестный метод — шумный отказ
        (хвост п55.6)."""
        if method in _FAKE_SEND_METHODS:
            return self._fake_send(method, params)
        if method in _FAKE_CHATS_METHODS:
            return self._fake_chats(method, params)
        if method in _FAKE_EDITS_METHODS:
            return self._fake_edits(method, params)
        if method in _FAKE_SIMPLE_METHODS:
            return self._fake_simple(method, params)
        if method in _FAKE_NOOP_METHODS:
            return True

        # Хвост п55.6 (решение владельца 2026-12-26): ШУМНЫЙ отказ —
        # неизвестный метод (опечатка сценария или метод Bot API без
        # демо-покрытия) — ошибка, а не молчаливый «успех» True. Все
        # методы обёрток TelegramApi покрыты выше явно
        raise TelegramError(
            f'MockApi: неизвестный метод {method} — демо-сценарий его '
            'не покрывает (расширь _fake)')

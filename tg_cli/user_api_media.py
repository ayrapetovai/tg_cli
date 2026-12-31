"""UserApiMediaMixin — медиа (отправка/скачивание),
опросы (создание п180/результаты), экспорт истории, меню
команд, очередь апдейтов.

Перенос дословно из user_api.py (п152, C0302 — размер
модуля); ре-экспорт через фасад user_api.py."""
import os
import queue
import random
import time
from datetime import datetime, timezone
from pathlib import Path

from .api import MediaOpts, PollConfig, PollExtra
from .user_api_base import (UserApiError, _telethon, _tl_text,
                            message_to_dict)


def _poll_diag(resp, mid):
    """Отказ с диагностикой: что реально вернул Telegram (тип
    ответа + длины/состав векторов). Бросает UserApiError.
    Перенос дословный из poll_results (п156 R0914; чистая функция —
    без self, принцип п152 батч 3)."""
    bits = [type(resp).__name__]
    ups = getattr(resp, 'updates', None)
    if ups is not None:
        names = ', '.join(type(x).__name__ for x in ups[:5])
        bits.append(f'updates={len(ups)}'
                    + (f' [{names}]' if names else ''))
    rmsg = getattr(resp, 'messages', None)
    if rmsg is not None:
        bits.append(f'messages={len(rmsg)}')
    raise UserApiError(
        f'Telegram не вернул сообщение с результатами '
        f'опроса #{mid} (ответ: {"; ".join(bits)})')


class UserApiMediaMixin:
    """Медиа (отправка/скачивание), опросы (создание п180,
    результаты), экспорт истории, меню команд, очередь апдейтов.

    Перенос из UserApi (R0904 — п150)."""

    def send_photo(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        """send_photo: отправить фото (user-режим)."""
        return self._send_media(chat_id, source, False,
                                MediaOpts(caption, reply_to, silent))

    def send_document(self, chat_id, doc, caption=None, reply_to=None,
                      silent=False):
        """send_document: отправить документ (user-режим)."""
        return self._send_media(chat_id, doc, True,
                                MediaOpts(caption, reply_to, silent))

    def send_voice(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        # user-режим: аудиофайл (Telethon сам определит тип; настоящая
        # голосовая-заметка в MTProto — отдельная тонкость, вне текущего
        # объёма)
        """send_voice: отправить аудио (Telethon определит тип)."""
        return self._send_media(chat_id, source, False,
                                MediaOpts(caption, reply_to, silent))

    def send_sticker(self, chat_id, sticker, reply_to=None, silent=False):
        # user-режим: только локальный .webp-файл; эмодзи/file_id — Bot API
        """send_sticker: отправить .webp-стикер (локальный файл)."""
        sticker = str(sticker)
        if not os.path.exists(sticker):
            raise UserApiError(
                'стикер по эмодзи/file_id в user-режиме недоступен — '
                'укажи путь к .webp-файлу')
        return self._send_media(chat_id, sticker, False,
                                MediaOpts(None, reply_to, silent))

    # п175 (решение владельца 2026-12-30): видео/аудио/анимация/
    # видеокружок — Telethon 1.46 send_file нативно: тип определяется
    # по файлу; nosound_video/video_note — явные MTProto-флаги

    def send_video(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        """send_video: отправить видео (user-режим)."""
        return self._send_media(chat_id, source, False,
                                MediaOpts(caption, reply_to, silent))

    def send_audio(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        """send_audio: отправить аудио (user-режим; title/performer —
        вне объёма п175)."""
        return self._send_media(chat_id, source, False,
                                MediaOpts(caption, reply_to, silent))

    def send_animation(self, chat_id, source, caption=None,
                       reply_to=None, silent=False):
        """send_animation: отправить анимацию (GIF/беззвучное видео,
        user-режим): nosound_video — MTProto-флаг анимации."""
        return self._send_media(chat_id, source, False,
                                MediaOpts(caption, reply_to, silent),
                                extra={'nosound_video': True})

    def send_video_note(self, chat_id, source, reply_to=None,
                        silent=False):
        """send_video_note: отправить видеокружок (user-режим):
        video_note=True — MTProto-флаг кружка."""
        return self._send_media(chat_id, source, False,
                                MediaOpts(None, reply_to, silent),
                                extra={'video_note': True})

    def download_message(self, chat_id, message_id, dest_dir='.'):
        """Скачать медиа из сообщения чата (filemsg)."""
        entity = self._entity(chat_id)
        msg = self._tl_call(lambda: self._rt.client.get_messages(
            entity, ids=int(message_id)))
        if msg is None:
            raise UserApiError(f'Сообщение {message_id} не найдено')
        # Telethon не создаёт папку назначения сам
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        dest = self._tl_call(lambda: self._rt.client.download_media(
            msg, file=dest_dir), timeout=self._cfg.timeout * 4)
        path = Path(str(dest))
        info = {'file_id': str(message_id),
                'file_size': path.stat().st_size if path.exists() else 0}
        return path, info

    def fetch_message(self, chat_id, message_id):
        """Скачать медиа из сообщения чата В ПАМЯТЬ (без диска): bytes.

        Для vision харнеса (п58.1): байтовый режим Telethon
        (download_media(msg, bytes) — in-memory download; докстринг
        Telethon 1.46). download_message оставлен для случаев, когда
        файл на диске нужен (agent download, транскрипция голосовых).
        """
        entity = self._entity(chat_id)
        msg = self._tl_call(lambda: self._rt.client.get_messages(
            entity, ids=int(message_id)))
        if msg is None:
            raise UserApiError(f'Сообщение {message_id} не найдено')
        data = self._tl_call(lambda: self._rt.client.download_media(
            msg, bytes), timeout=self._cfg.timeout * 4)
        if data is None:
            raise UserApiError('В сообщении нет медиа для скачивания')
        return data

    def send_poll(self, chat_id, question, options, poll=None,
                  extra=None):
        """send_poll: нативный опрос от аккаунта (MTProto, п180).

        Рецепт (проверен живьём 2026-12-30, п180): messages.
        sendMedia + inputMediaPoll, Poll(id=0, hash=0) — сервер
        трактует нулевые id/hash как «создать новый» и сам
        присваивает настоящие poll_id/hash (вывод schema-анализа
        «Poll требует id/hash — создание невозможно» опровергнут
        живьём; v2-гипотеза п138 была права). PollAnswer.option —
        UTF-8 байты текста варианта (конвенция подтверждена
        PollAnswerVoters.option в poll_results — голоса
        сопоставляются по байтам опции). Маппинг параметров Bot
        API (PollConfig/PollExtra): is_anonymous=False →
        public_voters, quiz/multiple/shuffle/hide_results → флаги
        Poll, open_period → close_period, close_date (epoch) →
        close_date (datetime UTC), correct_option_ids →
        InputMediaPoll.correct_answers, explanation → solution,
        reply_to → InputReplyToMessage, silent → флаг
        SendMediaRequest. allows_revoting: только False
        гарантирован (revoting_disabled=True); True/None —
        дефолт сервера (Telethon не ставит флаг со значением
        False). description — не применяется: у MTProto Poll нет
        поля описания (только бот-режим). Квитанция: {message_id,
        date, chat}; message_id — из ответа (семейство Updates:
        updates[].message / id самого UpdateShortMessage),
        фолбэк — скан свежих сообщений (маркер вопроса); не
        найден — None (опрос уже создан, квитанция честна)."""
        _, _, functions, types, _ = _telethon()
        cfg = poll or PollConfig()
        ext = extra or PollExtra()
        entity = self._entity(chat_id)
        self._throttle()
        mt_poll = types.Poll(
            id=0, question=types.TextWithEntities(str(question), []),
            answers=[types.PollAnswer(
                text=types.TextWithEntities(str(o), []),
                option=str(o).encode('utf-8')) for o in options],
            hash=0,
            public_voters=None if cfg.is_anonymous else True,
            multiple_choice=cfg.multiple or None,
            quiz=cfg.quiz or None,
            shuffle_answers=cfg.shuffle or None,
            hide_results_until_close=cfg.hide_results or None,
            revoting_disabled=None if cfg.revote is None
            else not cfg.revote,
            close_period=ext.open_period or None,
            close_date=self._poll_close_date(ext.close_date))
        req = functions.messages.SendMediaRequest(
            peer=entity,
            media=types.InputMediaPoll(
                poll=mt_poll,
                correct_answers=list(cfg.correct_option_ids)
                if cfg.correct_option_ids else None,
                solution=ext.explanation or None),
            message='',
            silent=ext.silent or None,
            reply_to=types.InputReplyToMessage(
                reply_to_msg_id=int(ext.reply_to))
            if ext.reply_to else None,
            random_id=random.getrandbits(63))
        resp = self._tl_call(lambda: self._rt.client(req),
                             timeout=self._cfg.timeout * 4,
                             retry_on_flood=True)
        mid = self._poll_resp_msg_id(resp)
        if mid is None:
            mid = self._poll_scan_msg_id(entity, str(question))
        return {'message_id': mid, 'date': int(time.time()),
                'chat': {'id': chat_id}}

    @staticmethod
    def _poll_close_date(epoch):
        """epoch-секунды → datetime (UTC) для Poll.close_date
        (Telethon сериализует datetime; tz=utc явный — naive он
        всё равно считает UTC). None/0 — не задано."""
        if not epoch:
            return None
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc)

    def _poll_resp_msg_id(self, resp):
        """message_id созданного сообщения в ответе sendMedia
        (семейство Updates): сообщение приезжает в updates[].
        message (UpdateNewMessage/UpdateEditMessage/...); у
        UpdateShortMessage/UpdateShortChatMessage .id — id
        сообщения самого апдейта (их .message — строка текста).
        None — в ответе не нашли (фолбэк — _poll_scan_msg_id)."""
        _, _, _, types, _ = _telethon()
        for update in (getattr(resp, 'updates', None) or []):
            msg = getattr(update, 'message', None)
            if msg is not None and not isinstance(msg, str):
                mid = getattr(msg, 'id', None)
                if mid:
                    return int(mid)
            if isinstance(update, (types.UpdateShortMessage,
                                   types.UpdateShortChatMessage)):
                mid = getattr(update, 'id', None)
                if mid:
                    return int(mid)
        return None

    def _poll_scan_msg_id(self, entity, question):
        """Фолбэк: в ответе сообщения не было — скан свежих
        сообщений чата (limit 10, новые первыми): опрос с нашим
        вопросом (создан только что — наверху ленты; эмпирика
        п180: ответ sendMedia может не нести сообщение). None —
        не найден (квитанция честна: message_id=None)."""
        try:
            msgs = self._tl_call(lambda: self._rt.client.get_messages(
                entity, limit=10))
        except UserApiError:
            return None
        for msg in (msgs or []):
            media = getattr(msg, 'media', None)
            pl = getattr(media, 'poll', None) \
                if media is not None else None
            if pl is not None and _tl_text(
                    getattr(pl, 'question', None)) == question:
                mid = getattr(msg, 'id', None)
                if mid:
                    return int(mid)
        return None

    def poll_results(self, chat_id, message_id):
        """Результаты опроса через аккаунт (MTProto GetPollResults) — п138.

        Bot API не доставляет боту голоса (опросы односторонние); в
        dual-режиме результаты читает аккаунт владельца:
        get_messages → media.poll (Poll: question/answers/hash) →
        GetPollResultsRequest(peer, msg_id, hash) → ответ — семейство
        Updates (у Telethon Updates НЕ имеет вектора messages):
        обновлённое сообщение приезжает в updates[].message
        (UpdateNewMessage/UpdateEditMessage/...). Фолбэк: если в
        ответе сообщения нет — повторный fetch (сервер мог прикрепить
        results к сообщению после запроса); нет и там — отказ
        с диагностикой формы ответа. Возврат — словарь для LLM:
        question, options, votes (счётчики по опциям), total_voters,
        closed, public_voters, quiz, solution (викторина). Результаты
        ещё недоступны (опрос не закрыт / статистика скрыта) —
        votes=None и note.
        """
        _, _, functions, _, _ = _telethon()
        entity = self._entity(chat_id)
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            raise UserApiError(
                f'message_id — целое число: {message_id!r}') from None
        msg = self._tl_call(lambda: self._rt.client.get_messages(
            entity, ids=mid))
        if msg is None:
            raise UserApiError(f'Сообщение {mid} не найдено')
        media = getattr(msg, 'media', None)
        poll = getattr(media, 'poll', None) if media is not None else None
        if poll is None:
            raise UserApiError(f'Сообщение {mid} — не опрос')
        req = functions.messages.GetPollResultsRequest(entity, mid,
                                                       poll.hash)
        resp = self._tl_call(lambda: self._rt.client(req))
        target = self._poll_find_target(resp, mid, entity)
        if target is None:
            # отказ с диагностикой — _poll_diag (перенос дословный)
            _poll_diag(resp, mid)
        # Результаты опроса в медиа сообщения (None-guard избыточен:
        # getattr(None, 'results', None) = None — п156 R0914:
        # tmedia/tresults инлайн)
        answers = list(getattr(poll, 'answers', None) or [])
        out = {'question': _tl_text(getattr(poll, 'question', None)),
               'options': [_tl_text(getattr(answer, 'text', None))
                           for answer in answers],
               'votes': None,
               'total_voters': None,
               'closed': bool(getattr(poll, 'closed', False)),
               'public_voters': bool(getattr(poll, 'public_voters',
                                              False)),
               'quiz': bool(getattr(poll, 'quiz', False))}
        self._poll_fill_results(
            out, answers,
            getattr(getattr(target, 'media', None), 'results', None))
        return out

    # _poll_find_target/_poll_fill_results — перенесены из UserApi
    # (user_api.py, C0302) к poll_results: вызов через self не меняется
    def _poll_find_target(self, resp, mid, entity):
        """Сообщение с результатами опроса в ответе (перенос дословный
        из poll_results). Ответ — семейство Updates
        (Updates/UpdatesCombined/...): у Telethon Updates НЕ имеет
        вектора messages — обновлённое сообщение приезжает в
        updates[].message (UpdateNewMessage/UpdateEditMessage/
        UpdateNewChannelMessage/...; у UpdateShort* поля message нет —
        строка, отсеивается). Ветка messages — на всякий случай (иные
        формы ответа). Фолбэк: сервер мог прикрепить результаты к
        сообщению после запроса — повторный fetch (media.results).
        None — не найдено."""
        target = None
        for msg in (getattr(resp, 'messages', None) or []):
            if getattr(msg, 'id', None) == mid:
                target = msg
                break
        if target is None:
            for update in (getattr(resp, 'updates', None) or []):
                msg = getattr(update, 'message', None)
                if msg is not None and getattr(msg, 'id', None) == mid:
                    target = msg
                    break
        if target is None:
            # фолбэк: сервер мог прикрепить результаты к сообщению
            # после запроса — повторный fetch (media.results)
            msg2 = self._tl_call(lambda: self._rt.client.get_messages(
                entity, ids=mid))
            m2media = (getattr(msg2, 'media', None)
                       if msg2 is not None else None)
            if (m2media is not None
                    and getattr(m2media, 'results', None) is not None):
                target = msg2
        return target

    def _poll_fill_results(self, out, answers, tresults):
        """Счётчики голосов опроса в out (перенос дословный из
        poll_results): PollAnswerVoters.option — bytes текста опции;
        сопоставление по опции (порядок Telegram не гарантируем).
        Результаты ещё недоступны — note в out."""
        if tresults is not None and getattr(tresults, 'results', None):
            # PollAnswerVoters.option — bytes текста опции; сопоставление
            # по опции (порядок Telegram не гарантируем)
            by_option = {}
            for result in tresults.results:
                key = getattr(result, 'option', None)
                if isinstance(key, str):
                    key = key.encode('utf-8', 'replace')
                by_option[bytes(key or b'')] = int(
                    getattr(result, 'voters', 0) or 0)
            votes = []
            for answer in answers:
                key = getattr(answer, 'option', None)
                if isinstance(key, str):
                    key = key.encode('utf-8', 'replace')
                votes.append(by_option.get(bytes(key or b''), 0))
            out['votes'] = votes
            out['total_voters'] = getattr(tresults, 'total_voters', None)
            solution = getattr(tresults, 'solution', None)
            if solution:
                out['solution'] = str(solution)
        else:
            out['note'] = ('Результаты ещё недоступны: опрос не закрыт '
                           'или статистика скрыта (can_view_stats)')

    def export_history(self, chat_id, limit=None):
        """Полная история чата (user-режим): Telethon iter_messages.

        Возвращает список записей в формате inbox: message_id, date
        (epoch), out, author, author_id, text, media, file_name,
        reply_to. limit=None — вся история (итерация идёт порциями,
        FloodWait при длинной выгрузке отрабатывается как на отправке).
        Вживую не проверено (Telethon в тестовом окружении отсутствует).
        """
        entity = self._entity(chat_id)
        self._throttle()

        async def _gather():
            res = []
            async for msg in self._rt.client.iter_messages(entity, limit=limit):
                res.append(message_to_dict(msg, entity))
            return res

        dicts = self._tl_call(_gather, timeout=self._cfg.timeout * 4,
                              retry_on_flood=True)
        out = []
        for d in dicts:
            sender = d.get('from') or {}
            media = file_name = None
            for key in ('photo', 'document', 'video_note', 'video',
                        'voice', 'audio', 'animation', 'sticker'):
                if key in d:
                    media = key
                    value = d[key]
                    if isinstance(value, dict) and value.get('file_name'):
                        file_name = value['file_name']
                    break
            out.append({
                'message_id': d.get('message_id'),
                'date': d.get('date'),
                'out': bool(d.get('out')),
                'author': (' '.join(x for x in (sender.get('first_name'),
                                                sender.get('last_name'))
                                    if x)
                           or sender.get('username')),
                'author_id': sender.get('id'),
                'text': d.get('text') or d.get('caption') or '',
                'media': media,
                'file_name': file_name,
                'reply_to': (d.get('reply_to_message') or {}).get(
                    'message_id'),
            })
        return out

    def set_my_commands(self, commands):
        """set_my_commands: только Bot API — в user-режиме UserApiError."""
        raise UserApiError('set_my_commands доступен только в режиме '
                           'Bot API')

    def download_file(self, file_id, dest_dir='.'):
        """download_file: file_id — сущность Bot API — в user-режиме ошибка."""
        raise UserApiError('file_id — сущность Bot API. В user-режиме: '
                           'filemsg <chat_id> <message_id>')

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, allowed_updates=None):
        """Забрать апдейты из очереди событий.

        MTProto пушит события сам (реальное время), offset не нужен;
        allowed_updates игнорируется (фильтр на стороне Telegram —
        MTProto отдаёт всё).
        timeout>0 — ждать первое событие не дольше timeout секунд
        (используется watch для отзывчивого Ctrl+C).
        """
        self.connect()
        out = []
        try:
            if timeout:
                out.append(self._rt.queue.get(timeout=timeout))
            else:
                out.append(self._rt.queue.get_nowait())
        except queue.Empty:
            return []
        while len(out) < limit:
            try:
                out.append(self._rt.queue.get_nowait())
            except queue.Empty:
                break
        return out

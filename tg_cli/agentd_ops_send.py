"""op_*-операции отправки демона: send, отложенная отправка
postponed_send (штатное планирование Telegram, п167), forward,
очередь send_later, медиа (SendOpsMixin).

Парсинг опросов (п200, C0302 — перенос дословный из
agentd_ops_main.py): метки/ряды кнопок (п119) и параметры send_poll
(п138/п140) — зовутся через self. у op_send и у OpsDataMixin
._poll_params (единый MRO AgentDaemon).

Вынесено из agentd_ops_agent.py (п167, R0904 — потолок методов
миксина; прецедент п152 — разгрузка модулей). Методы работают с
состоянием демона через self (все миксины — базы одного класса
AgentDaemon)."""
import json
import re
import time

from .agentd_interaction import SentExtra
from .agentd_util import (POSTPONED_MAX_HORIZON_SEC,
                          POSTPONED_MIN_LEAD_SEC)
from .commands import CommandError
from .scheduler import (ScheduleError, format_when, parse_at,
                        parse_duration)

# п175: список типов медиа send_media — единственный источник
# истины валидации и диспетча op_send_media (имена методов
# обёрток бота и аккаунта совпадают)
_SEND_MEDIA_KINDS = ('photo', 'document', 'voice', 'sticker', 'video',
                     'audio', 'animation', 'video_note')


class SendOpsMixin:
    """Миксин AgentDaemon: op_*-операции отправки."""

    # ---- п119: кнопки-опрос send-тула (решение владельца ----------
    # 2026-12-25): метка кнопки — число (1–99) или одна буква
    # (латиница/кириллица); стиль «варианты в тексте, номера в
    # кнопках»; потолок числа кнопок; ряды клавиатуры демон
    # раскладывает сам (дополнение владельца: много кнопок —
    # несколько рядов, поровну; уточнение владельца 2026-12-25:
    # потолок ряда — 5, метки короткие — в ряд влезает больше
    # четырёх); реестр опросных клавиатур — для гашения после
    # ответа (_drop_poll_kbd).
    _POLL_BUTTONS_MAX = 10
    _POLL_ROW_MAX = 5
    _POLL_KB_CAP = 100      # записей реестра (старые вытесняются)
    _POLL_LABEL_RE = re.compile(r'^\d{1,2}$|^[A-Za-zА-Яа-яЁё]$')
    # п138/п140: лимиты Bot API sendPoll (нативный опрос; п140 —
    # актуализация под Bot API 10.5: опций 1–12, период до 2628000 с)
    _POLL_QUESTION_MAX = 300       # символ: вопрос опроса
    _POLL_OPTIONS_MAX = 12         # штук: вариантов ответа (API 1–12;
    # наш минимум 2 — опрос с одним вариантом всегда ошибка)
    _POLL_OPTION_MAX = 100         # символ: один вариант
    _POLL_PERIOD_MIN = 5           # секунд: open_period снизу
    _POLL_PERIOD_MAX = 2628000     # секунд: open_period сверху (~30,4 сут)
    _POLL_EXPLANATION_MAX = 200    # символ: пояснение викторины
    _POLL_DESCRIPTION_MAX = 1024   # символ: описание опроса

    def _poll_buttons(self, req):
        """Кнопки опроса send-тула → нормализованный список меток.

        Жёсткая валидация (решение владельца 2026-12-25): плоский
        массив; каждая метка — число 1–99 (JSON-число приводится)
        или одна буква; дубли и потолок _POLL_BUTTONS_MAX —
        ошибка. Пустой массив — ошибка (кнопок нет — опроса нет).
        Ключа нет (None) — [] (без кнопок)."""
        raw = req.get('buttons')
        if raw is None:
            return []
        if isinstance(raw, (list, tuple)) and not raw:
            raise CommandError(
                'send: buttons — пустой массив (нужны метки '
                'кнопок: числа или буквы)')
        if not isinstance(raw, (list, tuple)):
            raise CommandError(
                'send: buttons — массив меток (числа или буквы), '
                f'получено {type(raw).__name__}')
        labels = []
        for item in raw:
            if isinstance(item, bool):
                raise CommandError(
                    'send: buttons — метка кнопки: число 1–99 или '
                    'одна буква (получено true/false)')
            if isinstance(item, (int, float)):
                label = str(int(item)) if float(item).is_integer() \
                    else str(item)
            else:
                label = str(item or '').strip()
            if not self._POLL_LABEL_RE.match(label):
                raise CommandError(
                    f'send: buttons — метка кнопки «{label}»: число '
                    '1–99 или одна буква (латиница/кириллица); текст '
                    'варианта — в сообщении, не в кнопке')
            if label in labels:
                raise CommandError(
                    f'send: buttons — дубль метки «{label}»')
            labels.append(label)
        if len(labels) > self._POLL_BUTTONS_MAX:
            raise CommandError(
                f'send: buttons — не более {self._POLL_BUTTONS_MAX} '
                f'кнопок (получено {len(labels)})')
        return labels

    @classmethod
    def _poll_rows(cls, labels):
        """Ряды inline-клавиатуры (п119): много кнопок демон раскладывает
        сам — поровну по рядам, потолок _POLL_ROW_MAX в ряду (дополнение
        владельца 2026-12-25). Метка = callback_data (номер варианта)."""
        count = len(labels)
        if not count:
            return []
        rows = -(-count // cls._POLL_ROW_MAX)      # ceil(count / max)
        out = []
        i = 0
        base, extra = divmod(count, rows)
        for idx in range(rows):
            size = base + (1 if idx < extra else 0)
            out.append([{'text': l, 'callback_data': l}
                        for l in labels[i:i + size]])
            i += size
        return out

    def op_send(self, req):
        """op_send: отправка сообщения в чат (команда agent send).

        Аккаунт выбирает демон по чату назначения (_send_route,
        решение владельца 2026-12-28): чат владельца — от аккаунта,
        бот-зона — от бота, незнакомый чат — бот первый с фолбэком.
        Квитанция — поле account (кто реально отправил)."""
        chat = req['chat']
        # п119: кнопки-опрос — валидация + inline-клавиатура; кнопки —
        # только бот: user-аккаунт нажатия кнопок не получает, а
        # фолбэк на аккаунт потерял бы клавиатуру — бот финален
        buttons = self._poll_buttons(req)
        route = self._send_route(chat)
        if buttons and route == 'user':
            raise CommandError(
                'send: кнопки — только от бота; чат назначения уходит '
                'от аккаунта владельца, а user-аккаунт нажатия кнопок '
                'не получает')
        # reply_to: плоский параметр схемы тула (модель шлёт плоско)
        # ИЛИ внутри kwargs (CLI --reply-to кладёт туда); API
        # sendMessage его поддерживает (прецедент send_media)
        kwargs = dict(req.get('kwargs') or {})
        if buttons and 'reply_markup' in kwargs:
            raise CommandError(
                'send: buttons и reply_markup одновременно не бывают '
                '(две клавиатуры не склеиваются)')
        reply_to = req.get('reply_to')
        if reply_to is not None:
            kwargs['reply_to'] = reply_to
        if buttons:
            # reply_markup — JSON-строка (транспорт call — urlencode;
            # стиль confirm-кнопок и CLI --buttons)
            kwargs['reply_markup'] = json.dumps(
                {'inline_keyboard': self._poll_rows(buttons)},
                ensure_ascii=False)
        kwargs, need_md = self._md_kwargs(kwargs)
        text = self._md_text(req['text'], need_md)
        if route == 'user':
            uapi = self._user_send_api('send', chat)
            msg = uapi.send_message(chat, text, **kwargs)
            account = 'user'
        elif buttons:
            # кнопки — бот финален: фолбэк на аккаунт потерял бы
            # клавиатуру
            msg = self.api.send_message(chat, text, **kwargs)
            account = 'bot'
        else:
            msg, account = self._bot_else_user(
                'send',
                lambda: self.api.send_message(chat, text, **kwargs),
                # UserApi: parse_mode 'HTML' маппится, лишние kwargs
                # (reply_markup и пр.) поглощаются — без кнопок
                lambda client: client.send_message(chat, text, **kwargs),
                chat=chat)
        self._mark_sent()
        self._log_sent(chat, msg, req['text'], 'send',
                       SentExtra(reply_to=kwargs.get('reply_to'),
                                 account=account))
        if buttons:
            # п119: реестр опросных клавиатур — нажатие погасит
            # кнопки (_drop_poll_kbd в потоке опроса)
            mid = (msg or {}).get('message_id')
            if mid is not None:
                with self.lock:
                    if len(self._ui._poll_kb) >= self._POLL_KB_CAP:
                        self._ui._poll_kb.pop(next(iter(self._ui._poll_kb)),
                                          None)
                    self._ui._poll_kb[(str(chat), mid)] = True
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                # эхо: текст из ответа API (фолбэк — отправленный);
                # клиент сверяет его со своим — искажения пути видны
                'text': (msg or {}).get('text') or req['text'],
                # кто отправил (авто-маршрутизация §5.2 rev): модель
                # честно доводит это владельцу
                'account': account}

    def _postponed_when(self, req):
        """Время postponed_send (п167): ровно одно из in/at → unix-
        время (форматы как у schedule — parse_duration/parse_at,
        решение владельца 2026-12-28). Guards: минимум запаса
        POSTPONED_MIN_LEAD_SEC (сервер Telegram отклоняет слишком
        близкое время), потолок горизонта POSTPONED_MAX_HORIZON_SEC.
        ScheduleError → CommandError — одна ошибка и в превью
        подтверждения, и в оп."""
        in_spec = str(req.get('in') or '').strip()
        at_spec = str(req.get('at') or '').strip()
        if bool(in_spec) == bool(at_spec):
            raise CommandError('postponed_send: нужно ровно одно из '
                               'in/at (in — через N секунд/минут/часов/'
                               'суток; at — конкретное время)')
        try:
            if in_spec:
                send_at = time.time() + parse_duration(in_spec)
            else:
                send_at = parse_at(at_spec)
        except ScheduleError as e:
            raise CommandError(f'postponed_send: {e}') from None
        now = time.time()
        if send_at < now + POSTPONED_MIN_LEAD_SEC:
            raise CommandError(
                f'postponed_send: время слишком близко — минимум '
                f'{POSTPONED_MIN_LEAD_SEC} секунд вперёд')
        if send_at > now + POSTPONED_MAX_HORIZON_SEC:
            raise CommandError('postponed_send: слишком далеко — '
                               'потолок горизонта Telegram (~366 '
                               'суток)')
        return send_at

    def op_postponed_send(self, req):
        """Штатная отложенная отправка Telegram (п167; решение
        владельца 2026-12-28): ТОЛЬКО аккаунт (UserApi.
        schedule_message — messages.sendMessage schedule_date):
        сообщение отправляет сам Telegram в назначенное время —
        демон в срабатывании не участвует. Bot API метода
        планирования не имеет — аккаунт не подключён, честная
        ошибка. Время — ровно одно из in/at (форматы schedule,
        _postponed_when; оповещение — guards). Кнопки НЕ
        поддерживаются: отправка от аккаунта, а user-аккаунт
        нажатия кнопок не получает (п165). Подтверждение — при
        вызове тула (доставочный список харнеса); в момент
        отправки подтверждения нет по построению (демон не
        участвует). Журнал sent — origin 'postponed' (решение
        владельца 2026-12-28). Квитанция: {chat_id, message_id,
        send_at, when_str, text, account: 'user'}."""
        chat = req.get('chat')
        if chat is None:
            raise CommandError('postponed_send: нужен chat')
        if req.get('buttons'):
            raise CommandError('postponed_send: кнопки не '
                               'поддерживаются — отправка от '
                               'аккаунта, user-аккаунт нажатия '
                               'кнопок не получает')
        text = str(req.get('text') or '')
        if not text.strip():
            raise CommandError('postponed_send: нужен text')
        send_at = self._postponed_when(req)
        uapi = self._route_user_api()
        if uapi is None:
            raise CommandError(
                'postponed_send: только аккаунт владельца (Bot API '
                'метода планирования не имеет); user-клиент не '
                'подключён (agent status → user_login)')
        reply_to = req.get('reply_to')
        # markdown как у send (политика cfg.send_md): md → HTML,
        # parse_mode проксируется в UserApi.schedule_message
        kwargs = {}
        kwargs, need_md = self._md_kwargs(kwargs)
        out_text = self._md_text(text, need_md)
        msg = uapi.schedule_message(chat, out_text, send_at,
                                    reply_to=reply_to,
                                    parse_mode=kwargs.get('parse_mode'))
        self._log_sent(chat, msg, text, 'postponed',
                       SentExtra(reply_to=reply_to, account='user'))
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'send_at': send_at,
                'when_str': format_when(send_at),
                'text': text,
                'account': 'user'}

    def op_forward(self, req):
        """Пересылка (forwardMessage) или копия (copyMessage, без шапки).

        Параметры: mode (forward|copy), to — куда, from — откуда,
        mid — номер сообщения-источника.

        Аккаунт выбирает демон по чату назначения (_send_route,
        решение владельца 2026-12-28): forward — бот-зона от бота,
        зона аккаунта — от аккаунта, незнакомый чат — бот первый с
        фолбэком по _bot_cannot. copy — только бот: copyMessage это
        метод Bot API, у аккаунта аналога нет; to — чат зоны аккаунта
        (или @username/+телефон) для copy — ошибка без попыток.
        """
        mode = str(req.get('mode') or 'forward')
        to, frm, mid = req.get('to'), req.get('from'), req.get('mid')
        if to is None or frm is None or mid is None:
            raise CommandError('forward: нужны to (куда), from (откуда), '
                               'mid (номер сообщения)')
        route = self._send_route(to)
        if mode == 'copy' and route == 'user':
            raise CommandError(
                'forward copy: copyMessage — метод Bot API; чат '
                'назначения уходит от аккаунта владельца, у которого '
                'аналога нет — mode=forward')
        # п172: источник — «Избранное» (from=0): Bot API не видит
        # self-чат владельца — попытка бота заведомо пуста (живой
        # кейс 2026-12-30: фолбэк «chat not found» → аккаунт
        # получал тот же id и пересылал в свой self-чат вместо
        # лички бота с владельцем). Сразу аккаунт; назначение —
        # через перевод в контур аккаунта (_account_dst)
        if self._saved_messages(frm):
            if mode == 'copy':
                raise CommandError(
                    'forward copy: источник «Избранное» (from=0) — '
                    'copyMessage это метод Bot API, у аккаунта '
                    'аналога нет — mode=forward')
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    'forward: «Избранное» (from=0) — источник '
                    'доступен только аккаунту владельца; user-клиент '
                    'не подключён (agent status → user_login)')
            resp = uapi.forward_message(frm, self._account_dst(to,
                                                              'forward'),
                                        mid)
            account = 'user'
        elif route == 'user':
            if mode == 'copy':
                raise CommandError(
                    'forward copy: получатель @username/+телефон — '
                    'copyMessage это метод Bot API (только id); '
                    'перешли через forward')
            uapi = self._user_send_api('forward', to)
            resp = uapi.forward_message(frm, to, mid)
            account = 'user'
        else:
            def bot_call():
                if mode == 'copy':
                    return self.api.copy_message(frm, to, mid)
                return self.api.forward_message(frm, to, mid)

            def user_call(client):
                # п172: фолбэк на аккаунт — назначение переводится
                # в контур аккаунта (_account_dst): личка бота с
                # владельцем для аккаунта — не этот id (self-чат)
                return client.forward_message(frm,
                                              self._account_dst(to, 'forward'),
                                              mid)

            resp, account = self._bot_else_user('forward', bot_call,
                                                user_call, chat=to)
        resp = resp if isinstance(resp, dict) else {}
        self._log_sent(to, resp, f'({mode} {frm}:{mid})', 'forward',
                       SentExtra(account=account))
        return {'mode': mode, 'chat_id': to,
                'message_id': resp.get('message_id'),
                'date': resp.get('date'),
                'account': account}

    def op_send_later(self, req):
        """op_send_later: отложенная отправка (send_at — в расписание)."""
        rec = {'send_at': req['send_at'], 'chat': req['chat'],
               'text': req['text'], 'kwargs': req.get('kwargs') or {},
               'tries': 0}
        with self.lock:
            self._run.queue.append(rec)
            # Реестр (п108.2): обещанная отправка переживает рестарт
            self._rt_save_queue()
        return {'chat_id': rec['chat'], 'send_at': rec['send_at']}

    def op_send_media(self, req):
        """op_send_media: отправка медиа-сообщения (kind — тип медиа:
        photo/document/voice/sticker + п175 video/audio/animation/
        video_note).

        Аккаунт выбирает демон по чату назначения (_send_route,
        решение владельца 2026-12-28): как у op_send."""
        kind = req.get('kind')
        chat = req['chat']
        src = req['source']
        caption = req.get('caption')
        reply_id = req.get('reply_to')
        silent = bool(req.get('silent'))
        # Подпись не трогаем: send_photo/document/voice не принимают
        # parse_mode ни в Bot API, ни в UserApi — markdown в подписи
        # остался бы plain (как и было); честнее не заявлять разметку
        if kind not in _SEND_MEDIA_KINDS:
            raise CommandError(f'неизвестный тип медиа: {kind!r}')
        route = self._send_route(chat)

        def bot_call():
            # п175: sticker/video_note — сигнатура БЕЗ подписи (Bot API
            # caption не принимает); остальные — единая (chat, src,
            # caption, reply, silent)
            if kind in ('sticker', 'video_note'):
                return getattr(self.api, 'send_' + kind)(chat, src,
                                                         reply_id,
                                                         silent)
            return getattr(self.api, 'send_' + kind)(chat, src, caption,
                                                     reply_id, silent)

        def user_call(client):
            if kind in ('sticker', 'video_note'):
                return getattr(client, 'send_' + kind)(chat, src, reply_id,
                                                       silent)
            return getattr(client, 'send_' + kind)(chat, src, caption,
                                                   reply_id, silent)

        if route == 'user':
            uapi = self._user_send_api('send_media', chat)
            msg, account = user_call(uapi), 'user'
        else:
            msg, account = self._bot_else_user(
                'send_media', bot_call, user_call, chat=chat)
        self._mark_sent()
        self._log_sent(chat, msg, caption or f'[{kind}]', 'media',
                       SentExtra(reply_to=reply_id, media=kind,
                                 account=account))
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id'),
                'date': (msg or {}).get('date'),
                'account': account}

    # ---- п138: нативные опросы (survey) --------------------------------------

    def _poll_options(self, req):
        """Варианты опроса — жёсткая валидация (п138/п140): 2–12
        непустых строк, каждая ≤100 символов, без дублей (лимиты Bot
        API sendPoll 10.5 — 1–12; наш минимум 2: опрос с одним
        вариантом всегда ошибка; дубли — почти всегда ошибка
        модели/CLI)."""
        raw = req.get('options')
        if not isinstance(raw, (list, tuple)):
            raise CommandError(
                f'send_poll: options — массив строк (2–12), получено '
                f'{type(raw).__name__}')
        opts = []
        for item in raw:
            if isinstance(item, bool):
                raise CommandError('send_poll: вариант опроса — строка')
            opt = str(item or '').strip()
            if not opt:
                raise CommandError('send_poll: вариант опроса — пустая '
                                   'строка')
            if len(opt) > self._POLL_OPTION_MAX:
                raise CommandError(
                    f'send_poll: вариант «{opt[:40]}…» слишком длинный '
                    f'({len(opt)} симв.; лимит {self._POLL_OPTION_MAX})')
            if opt in opts:
                raise CommandError(f'send_poll: дубль варианта «{opt}»')
            opts.append(opt)
        if len(opts) < 2:
            raise CommandError(
                f'send_poll: нужно 2–12 вариантов (получено {len(opts)})')
        if len(opts) > self._POLL_OPTIONS_MAX:
            raise CommandError(
                f'send_poll: не более {self._POLL_OPTIONS_MAX} вариантов '
                f'(получено {len(opts)})')
        return opts

    def _poll_correct_ids(self, req, quiz, multiple_flag, n_options):
        """Валидация correct_option_ids (п140, Bot API 10.5): массив
        индексов (викторина может иметь несколько правильных
        ответов); legacy correct_option (одиночный индекс) — всё ещё
        принимается. Перенос дословный из op_send_poll. Возврат
        correct_ids (или None)."""
        correct = req.get('correct_option_ids')
        if correct is None and req.get('correct_option') is not None:
            correct = [req.get('correct_option')]
        correct_ids = None
        if quiz:
            if not isinstance(correct, (list, tuple)) or not correct:
                raise CommandError(
                    'send_poll: quiz — нужны correct_option_ids (массив '
                    'индексов правильных вариантов, 0-based)')
            ids = []
            for item in correct:
                if isinstance(item, bool):
                    raise CommandError(
                        'send_poll: correct_option_ids — массив целых '
                        'индексов (0-based)') from None
                try:
                    idx = int(item)
                except (TypeError, ValueError):
                    raise CommandError(
                        'send_poll: correct_option_ids — массив целых '
                        'индексов (0-based)') from None
                if not 0 <= idx < n_options:
                    raise CommandError(
                        f'send_poll: correct_option_ids {idx} — индекс '
                        f'вне диапазона вариантов '
                        f'(0..{n_options - 1})')
                ids.append(idx)
            if len(set(ids)) != len(ids):
                raise CommandError(
                    'send_poll: correct_option_ids — дубли индексов')
            correct_ids = sorted(set(ids))
            # п140 live-наблюдение: сервер отклоняет викторину с
            # несколькими правильными без allows_multiple_answers
            # (QUIZ_CORRECT_ANSWERS_TOO_MUCH) — честная ошибка с
            # подсказкой вместо непрозрачного серверного отказа
            if len(correct_ids) > 1 and not multiple_flag:
                raise CommandError(
                    'send_poll: викторина с несколькими правильными '
                    'ответами требует allows_multiple_answers=true '
                    '(иначе сервер отклоняет QUIZ_CORRECT_ANSWERS_'
                    'TOO_MUCH)')
        elif correct is not None:
            raise CommandError(
                'send_poll: correct_option_ids — только с quiz=true')
        return correct_ids

    def _poll_period(self, req):
        """open_period/close_date (п140): взаимно исключаются;
        close_date — не раньше чем через _POLL_PERIOD_MIN и не позже
        чем через _POLL_PERIOD_MAX секунд от-now (лимиты Bot API
        sendPoll 10.5). Перенос дословный из op_send_poll. Возврат
        (open_period, close_date) — проверенные int или None."""
        open_period = req.get('open_period')
        close_date = req.get('close_date')
        if open_period is not None and close_date is not None:
            raise CommandError(
                'send_poll: open_period и close_date — только одно из '
                '(лимиты Bot API sendPoll)')
        if open_period is not None:
            try:
                open_period = int(open_period)
            except (TypeError, ValueError):
                raise CommandError(
                    'send_poll: open_period — целое число секунд') from None
            if not (self._POLL_PERIOD_MIN <= open_period
                    <= self._POLL_PERIOD_MAX):
                raise CommandError(
                    f'send_poll: open_period {open_period} — лимит '
                    f'{self._POLL_PERIOD_MIN}..'
                    f'{self._POLL_PERIOD_MAX} секунд')
        if close_date is not None:
            try:
                close_date = int(close_date)
            except (TypeError, ValueError):
                raise CommandError(
                    'send_poll: close_date — epoch-время (целое)') from None
            now = int(time.time())
            if not (now + self._POLL_PERIOD_MIN <= close_date
                    <= now + self._POLL_PERIOD_MAX):
                raise CommandError(
                    f'send_poll: close_date {close_date} — время '
                    f'закрытия должно быть через '
                    f'{self._POLL_PERIOD_MIN}..'
                    f'{self._POLL_PERIOD_MAX} секунд от текущего')
        return open_period, close_date

    def _poll_texts(self, req, quiz):
        """п140: пояснение викторины (explanation — только с quiz) и
        описание опроса (description). Перенос дословный из
        op_send_poll. Возврат (explanation, description) — stripped
        или None."""
        explanation = req.get('explanation')
        if explanation is not None:
            explanation = str(explanation).strip()
            if not explanation:
                explanation = None
            else:
                if not quiz:
                    raise CommandError(
                        'send_poll: explanation — только с quiz=true')
                if len(explanation) > self._POLL_EXPLANATION_MAX:
                    raise CommandError(
                        f'send_poll: explanation слишком длинный '
                        f'({len(explanation)} симв.; лимит '
                        f'{self._POLL_EXPLANATION_MAX})')
        description = req.get('description')
        if description is not None:
            description = str(description).strip()
            if not description:
                description = None
            elif len(description) > self._POLL_DESCRIPTION_MAX:
                raise CommandError(
                    f'send_poll: description слишком длинный '
                    f'({len(description)} симв.; лимит '
                    f'{self._POLL_DESCRIPTION_MAX})')
        return explanation, description

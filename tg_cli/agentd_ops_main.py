"""OpsMixin — приватные хелперы op_*-операций и формат выдачи;
базы OpsAgentMixin/OpsDataMixin/SendOpsMixin/UserOpsMixin
импортируются из agentd_ops_agent.py / agentd_ops_data.py /
agentd_ops_send.py / agentd_ops_user.py.

Парсинг опросов (константы _POLL_* + _poll_buttons/_poll_rows +
валидация send_poll _poll_options/_poll_correct_ids/_poll_period/
_poll_texts) — перенесён в SendOpsMixin (п200, C0302; места вызова
через self. не изменились).

Перенос дословно из agentd_ops.py (п152, C0302 — размер
модуля); ре-экспорт через фасад agentd_ops.py."""
import json
import os
import time
import urllib.request

from . import __version__
from . import chathistory
from . import scheduler as scheduler_mod
from .api import TelegramError
from .commands import CommandError, md_to_html
from .user_api import SAVED_MESSAGES_CHAT_ID, UserApiError
from .agentd_chathistory_fmt import (CHAT_HISTORY_MEDIA_TYPES,
                                     CHATHISTORY_NO_MATCH_HINT,
                                     _chathistory_text, _fmt_unix,
                                     _regex_matched_fields)
from .agentd_ops_agent import OpsAgentMixin
from .agentd_ops_data import OpsDataMixin
from .agentd_ops_send import SendOpsMixin
from .agentd_ops_user import UserOpsMixin
from .agentd_util import (STATUS_MODEL_PROBE_SEC, _USER_STATE_RU,
                          _bot_cannot, _fmt_tokens, _fmt_uptime)


def _basalt_parts(basalt):
    """Строки GPU/слоты для пробы модели в /status (п213): номер
    карты — из gpu_ids; gpus — счётчик карт, не номер (квитанция
    печатала счётчик как номер — расхождение с nvidia-smi)."""
    out = []
    gpu_ids = basalt.get('gpu_ids')
    if isinstance(gpu_ids, list) and gpu_ids:
        out.append('GPU ' + ','.join(str(g) for g in gpu_ids))
    elif basalt.get('gpus') is not None:
        out.append(f'GPU×{basalt["gpus"]}')
    if basalt.get('slots') is not None:
        out.append(f'слоты {basalt["slots"]}')
    return out


class OpsMixin(OpsAgentMixin, OpsDataMixin, SendOpsMixin, UserOpsMixin):
    """Миксин AgentDaemon: методы работают с состоянием демона через self."""

    # ---- операции сокета (JSON-протокол) ----------------------------------------

    def _status_harness(self):
        """Блок состояния харнеса для op_status (перенос дословный из
        op_status): модель, сессии, токены за день (нетто),
        заполненность контекста по сессиям.

        п71: пользовательские и служебные — нетто (вал минус
        кэш-чтения); кэш-чтения — отдельными полями
        (cached_today / service_cached). п161: скорости — speed_gen/
        speed_read (ток/с, взвешенное среднее окна) и speed_calls."""
        svc = self._core.harness._usage.service_usage
        svc_cached = svc.get('cached_tokens') or 0
        out = {
            'enabled': True,
            'model': self.cfg.harness_model,
            'sessions': len(self._core.harness.sessions.chats()),
            'tokens_today': self._core.harness._usage.budget.total_today(),
            'cached_today': self._core.harness._usage.budget.cached_today(),
            'service_tokens': max(
                0, (svc.get('total_tokens') or 0) - svc_cached),
            'service_cached': svc_cached,
        }
        # п161: окно скоростей — генерация/чтение (ток/с)
        gen, read_s, speed_n = self._core.harness._usage.speed.summary()
        out['speed_gen'] = gen
        out['speed_read'] = read_s
        out['speed_calls'] = speed_n
        # Заполненность контекста по сессиям (решение владельца
        # 2026-12-20; п196: знаменатель — окно роли из конфига, не
        # потолок компактификации): оценка запроса (pct); роль —
        # последнего хода (session.role, после рестарта — 'user').
        # context_max_pct — самая заполненная сессия
        contexts = {}
        max_pct = 0.0
        for cid in self._core.harness.sessions.chats():
            usage = self._core.harness.context_usage(cid)
            if usage is None:
                continue
            contexts[str(cid)] = usage
            if usage['pct'] > max_pct:
                max_pct = usage['pct']
        out['contexts'] = contexts
        out['context_max_pct'] = max_pct
        return out

    def _status_user_login(self):
        """Dual-режим (USER_ASISTANCE.md §9): состояние user-клиента —
        перенос дословный из op_status. awaiting_login — сессии
        нет/невалидна (логин: agent stop → user login → agent
        start); error — сбой подключения (повтор каждые
        USER_LOGIN_RETRY_SEC). Телефон сюда не попадает — только
        id/имя."""
        ul = {'enabled': True, 'state': self._user._user_state}
        if self._user._user_error:
            ul['error'] = self._user._user_error
        if self._user._user_info:
            ul['user'] = self._user._user_info
        ul['drained'] = self._user._user_drained
        return ul

    # ---- команда чата /status (п91) ------------------------------------------

    def _status_summary(self, cid, author_id=None):
        """Человеческая сводка статуса для /status (п91, владелец
        2026-12-22): поля демона (как op_status — без очереди/банов/
        расписания) + живая проба статуса модели. Проба — вне lock
        (сеть может висеть до STATUS_MODEL_PROBE_SEC).

        Вызывающий с п128 — диспетчер собственных команд демона
        (_daemon_native_command в agentd.py): команда работает при
        ЛЮБОМ состоянии харнеса — при выключенном сводка без секции
        харнеса и пробы («Харнес: выключен»).

        author_id (п101): «Контекст: этот чат» — сессия АВТОРА
        сообщения (в группе ключи «chat_id:author_id»; личный чат —
        chat_id). Нет составного ключа — прежнее поле."""
        with self.lock:
            pid = os.getpid()
            started = self._run.started
            received = self._inbox.received
            mode = self._run.mode
            unread = max(0, len(self._inbox.inbox)
                         - min(self._inbox.cursor, len(self._inbox.inbox)))
        lines = [f'Статус v{__version__} (pid {pid}, '
                 f'аптайм {_fmt_uptime(time.time() - started)})',
                 f'Режим: {mode}, inbox: принято {received}, '
                 f'непрочитанных {unread}']
        if self._core.harness is not None:
            lines.extend(self._status_harness_lines(cid, author_id))
        else:
            lines.append('Харнес: выключен')
        if self.cfg.user_login_enabled:
            lines.append(self._status_user_line())
        return '\n'.join(lines)

    def _status_harness_lines(self, cid, author_id):
        """Харнес-секция сводки /status: модель/сессии, токены,
        скорости, контекст, проба модели. Перенос дословный из
        _status_summary (п156 R0914)."""
        harness = self._core.harness
        svc = harness._usage.service_usage
        svc_cached = svc.get('cached_tokens') or 0
        svc_net = max(0, (svc.get('total_tokens') or 0) - svc_cached)
        lines = [f'Харнес: {self.cfg.harness_model}, '
                 f'сессий: {len(harness.sessions.chats())}']
        if harness._usage.budget is not None:
            lines.append(f'Токены сегодня: {_fmt_tokens(harness._usage.budget.total_today())} '
                         f'(кэш {_fmt_tokens(harness._usage.budget.cached_today())}), '
                         f'служебные: {_fmt_tokens(svc_net)} (кэш {_fmt_tokens(svc_cached)})')
        # п161: окно скоростей — tg/pp (терминология llama.cpp:
        # text generation / prompt processing), т/с
        gen, read_s, speed_n = harness._usage.speed.summary()
        if speed_n:
            lines.append(f'Скорость: tg {gen} т/с, pp {read_s} т/с '
                         f'(вызовов {speed_n})')
        else:
            lines.append('Скорость: нет данных')
        # заполненность контекста: этот чат + максимум по сессиям
        max_pct = 0.0
        for chat in harness.sessions.chats():
            cu = harness.context_usage(chat)
            if cu is not None and cu['pct'] > max_pct:
                max_pct = cu['pct']
        usage = harness.context_usage(f'{cid}:{author_id}'
                                      if author_id is not None else cid)
        if usage is None:
            usage = harness.context_usage(cid)
        if usage is not None:
            lines.append(f'Контекст: этот чат {usage["pct"]}% '
                         f'({_fmt_tokens(usage["est"])}/{_fmt_tokens(usage["window"])}), '
                         f'макс {max_pct}%')
        elif max_pct:
            lines.append(f'Контекст: макс {max_pct}%')
        lines.append('Модель: ' + self._model_status_line())
        return lines

    def _status_user_line(self):
        """Строка «Пользователь-клиент» для сводки /status. Перенос
        дословный из _status_summary (п156 R0914)."""
        state = _USER_STATE_RU.get(self._user._user_state,
                                   self._user._user_state)
        name = (self._user._user_info or {}).get('first_name')
        return ('Пользователь-клиент: ' + state
                + (f' ({name})' if name else ''))

    def _model_status_line(self):
        """Живая проба статуса модели для /status (п91): GET
        {base_url}/models — стандартный метод OpenAI API (список
        моделей). Сервер basalt (на базе llama.cpp) отдаёт развёрнутую
        статистику: status/asleep/gpus/gpu_ids/slots/context_length —
        показываем что есть (п213: номер карты — из gpu_ids; gpus —
        счётчик карт, не номер); таймаут/ошибка — честная «недоступна».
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
        model_item = next((x for x in items if x.get('id') == model), None)
        if model_item is None:
            return (f'модель «{model}» не в списке endpoint\'а '
                    f'(в списке: {len(items)}, {dt} мс)')
        parts = [(model_item.get('status') or {}).get('value') or 'доступна']
        if model_item.get('asleep'):
            parts.append('asleep')
        parts.extend(_basalt_parts(model_item.get('basalt') or {}))
        ctx = model_item.get('context_length') or (model_item.get('meta') or {}).get('n_ctx')
        if ctx:
            parts.append(f'ctx {_fmt_tokens(ctx)}')
        return ', '.join(parts) + f' ({dt} мс)'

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

    # ---- авто-маршрутизация: выбор аккаунта демоном ---------------------------
    # Решение владельца 2026-12-20 (USER_ASISTANCE.md §5.2 rev): одни и
    # те же тулзы для одних и тех же действий — аккаунт выбирает демон.
    # Решение владельца 2026-12-28 (п165): параметр «account» у тулз
    # УБРАН — аккаунт выбирается внутри инструмента по чату назначения:
    # чат владельца с кем-либо (зеркальные записи user-вида) — от
    # аккаунта владельца; чат бота с другим человеком (бот-записи есть,
    # у владельца такого чата нет), личка бота с владельцем и группы,
    # куда бот добавлен — от бота. Знакомых чатов нет — старая
    # авто-маршрутизация (бот первый). Фолбэк на аккаунт — только когда
    # бот ТОЧНО не может выполнить действие (_bot_cannot: 400/403 —
    # сообщение не отправлено, повтор безопасен). Сеть/таймаут/429 —
    # фолбэка нет (состояние неизвестно — риск двойной отправки).

    def _route_user_api(self):
        """User-клиент для фолбэка: подключён → UserApi; иначе None."""
        api = getattr(self._user, 'user_api', None)
        if (api is not None
                and getattr(self._user, '_user_state', '') == 'connected'):
            return api
        return None

    def _user_send_api(self, op, chat):
        """User-клиент для user-зоны отправки (пред-маршрутизация;
        п195 — консолидация guard-дубля R0801 send/send_media/
        send_poll/forward): подключён → UserApi; нет → CommandError.
        Зона аккаунта владельца: @username/+телефон Bot API так не
        адресует; чат назначения — вне бот-зоны; отправка только от
        аккаунта владельца. op — имя операции для текста ошибки."""
        uapi = self._route_user_api()
        if uapi is None:
            why = ('получатель @username/+телефон — так бот не '
                   'адресует' if self._user_peer(chat)
                   else 'чат назначения — не из бот-зоны')
            raise CommandError(
                f'{op}: {why}; отправка только от аккаунта '
                'владельца; user-клиент не подключён (agent '
                'status → user_login)')
        return uapi

    def _send_route(self, chat):
        """Внутренний выбор аккаунта-отправителя по чату назначения
        (решение владельца 2026-12-28, п165). Возвращает:
        'bot' — бот-зона (личка бота с владельцем; чат бота с другим
        человеком; группа/канал, куда бот добавлен); 'user' — зона
        аккаунта владельца (чат владельца с кем-либо; группа не из
        бот-зоны; @username/+телефон — Bot API так не адресует);
        'auto' — демон о чате ничего не знает (старая схема: бот
        первый, фолбэк по _bot_cannot). Знание о чате — стор истории:
        бот-записи (без маркера account) vs зеркальные user-записи
        (account='user'); чат владельца приоритетнее чата бота
        (Prince-кейс: одно число — два разговора)."""
        try:
            cid = int(str(chat).strip())
        except (TypeError, ValueError):
            cid = None
        # п171: @username/+телефон и синтетический 0 («Избранное») —
        # Bot API не адресует, только аккаунт владельца
        if (self._user_peer(chat) or cid is None
                or cid == SAVED_MESSAGES_CHAT_ID):
            return 'user'
        owner = getattr(self._run, 'owner_id', None)
        if owner is not None:
            try:
                if cid == int(str(owner).strip()):
                    return 'bot'      # личка бота с владельцем
            except (TypeError, ValueError):
                pass
        ch = getattr(self._store, '_chathistory', None)
        bot_side, mirror_side = (ch.sides(cid) if ch is not None
                                 else (False, False))
        if cid < 0:
            # группа/канал: бот состоит (бот-записи есть) — от бота;
            # нет — не из бот-зоны, от аккаунта
            return 'bot' if bot_side else 'user'
        # личный чат: чат владельца (зеркало) — от аккаунта; чат бота
        # с человеком — от бота; демон о чате не знает — auto
        if mirror_side:
            return 'user'
        return 'bot' if bot_side else 'auto'

    @staticmethod
    def _route_note(route):
        """Пометка аккаунта для карточки подтверждения (решение
        владельца 2026-12-28: «квитанция на подтверждение должна
        содержать пометку от какого аккаунта будет отправка»)."""
        if route == 'bot':
            return 'от бота'
        if route == 'user':
            return 'от аккаунта владельца'
        return 'от бота (при недоступности бота — от аккаунта ' \
               'владельца)'

    @staticmethod
    def _saved_messages(chat):
        """Чат «Избранное» (п171): синтетический chat_id
        (SAVED_MESSAGES_CHAT_ID). chat приходит из запроса модели —
        строкой или числом; сравнение через строки."""
        return (chat is not None
                and str(chat).strip() == str(SAVED_MESSAGES_CHAT_ID))

    def _account_dst(self, chat, tool):
        """Перевод назначения в контур аккаунта (п172, живой кейс
        2026-12-30): личка бота с владельцем (cid == owner_id) — в
        бот-контуре этот id значит «бот↔владелец», а в контуре
        аккаунта тот же id — self-чат («Избранное»); диалог аккаунта
        с ботом — peer = id бота (getMe, кэш _bot_identity). Прочие
        id одинаковы в обоих контурах (группы/каналы — отрицательные
        MTProto-id; личный чат владельца с кем-либо — id
        собеседника); @username/+телефон — без перевода."""
        try:
            cid = int(str(chat).strip())
        except (TypeError, ValueError):
            return chat
        owner = getattr(self._run, 'owner_id', None)
        if owner is None:
            return chat
        try:
            if cid != int(str(owner).strip()):
                return chat
        except (TypeError, ValueError):
            return chat
        bot_id, _name = self._bot_identity()
        if bot_id is None:
            raise CommandError(
                f'{tool}: не удалось получить id бота (getMe) — '
                'назначение «личка бота с владельцем» не переведено '
                'в контур аккаунта')
        return bot_id

    def _bot_else_user(self, tool, bot_call, user_call, chat=None):
        """Бот-первым + фолбэк на аккаунт владельца. Возврат:
        (результат, account: 'bot'|'user').

        bot_call() — вызов Bot API; user_call(uapi) — вызов UserApi.
        Бот первый; фолбэк по _bot_cannot (400/403 — действие не
        выполнено, повтор безопасен); сеть/таймаут/429 — фолбэка нет
        (состояние неизвестно). Выбор «бот или аккаунт» по чату —
        _send_route (решение владельца 2026-12-28). Аудит —
        logs.jsonl. п172: «Избранное» (chat_id 0) — Bot API не
        адресует (чат вне бота), попытка бота заведомо пуста — без
        round-tripa сразу аккаунт владельца."""
        if self._saved_messages(chat):
            uapi = self._route_user_api()
            if uapi is None:
                raise CommandError(
                    f'{tool}: «Избранное» (chat_id 0) доступно только '
                    'от аккаунта владельца; user-клиент не подключён '
                    '(agent status → user_login)')
            return user_call(uapi), 'user'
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
        peer = str(chat or '').strip()
        return peer.startswith('@') or peer.startswith('+')

    def _schedule_parse(self, req):
        """Параметры расписания in/at/every для add и reschedule
        (п79.3/п80): ровно один параметр; мусор — CommandError со
        списком форматов (модель сама поправится). Возвращает
        ScheduleOpts для Scheduler.add/reschedule (п155 R0917)."""
        given = [key for key in ('in', 'at', 'every')
                 if req.get(key) is not None and str(req[key]).strip()]
        if len(given) != 1:
            raise CommandError('нужно ровно одно расписание: in '
                               '(N + s/m/h/d, любое целое: 30m, 90m, '
                               '2h) | at (HH:MM | ДД.ММ.ГГГГ ЧЧ:ММ | '
                               'день недели «понедельник 09:30») | '
                               'every (интервал N + s/m/h/d ИЛИ '
                               'якорный повтор: «daily 09:00» / '
                               '«будни 09:00» / «пн 09:30»)')
        try:
            if given[0] == 'in':
                return scheduler_mod.ScheduleOpts(
                    when=time.time()
                    + scheduler_mod.parse_duration(req['in']))
            if given[0] == 'at':
                return scheduler_mod.ScheduleOpts(
                    when=scheduler_mod.parse_at(req['at']))
            return scheduler_mod.parse_every(req['every'])
        except scheduler_mod.ScheduleError as e:
            raise CommandError(str(e)) from None

    def _schedule_list(self, sch):
        """list: активные задания (п54 v2) — перенос дословный из
        op_schedule."""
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

    def _schedule_del(self, sch, req):
        """del: отмена по id или имени (п54 v2) — перенос дословный
        из op_schedule."""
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

    def _schedule_edit(self, sch, req, action):
        """reschedule/skip: правка на лету (п79.3/п80, решение
        владельца 2026-12-25): id или имя; задания в окне доставки
        (pending_delivered) и неактивные не видны — «не найдено»
        (решение владельца 2026-12-25). Перенос дословный из
        op_schedule."""
        job_id = str(req.get('id') or '').strip()
        name = str(req.get('name') or '').strip()
        if not job_id and not name:
            raise CommandError(f'для {action} нужен id задания '
                               'или имя')
        try:
            if action == 'skip':
                job = sch.skip(job_id or None, name or None)
            else:
                job = sch.reschedule(job_id or None, name or None,
                                     sched=self._schedule_parse(req))
        except scheduler_mod.ScheduleError as e:
            raise CommandError(str(e)) from None
        # when_str + recur_str — человекочитаемое расписание в
        # квитанции (как у add/list)
        job['when_str'] = scheduler_mod.format_when(job.get('when'))
        job['recur_str'] = scheduler_mod.format_recur(
            job.get('recur'))
        return {'ok': True, 'job': job}

    def _schedule_add(self, sch, req):
        """add: постановка задания (текст-инструкция + расписание) —
        перенос дословный из op_schedule."""
        text = str(req.get('text') or '').strip()
        if not text:
            raise CommandError('для add нужен текст-инструкция задания')
        # п171: chat_id может быть 0 («Избранное») — 0 falsy, `or ''`
        # его съел бы и ошибочно сказал «чат не указан»; разбираем явно
        raw_chat = req.get('chat')
        chat = ('' if raw_chat is None else str(raw_chat).strip())
        if not chat:
            # пропущен chat — текущий чат хода (решение 2026-12-21:
            # событие внедряется в сессию чата создания)
            cur = getattr(self._turn_ctx, '_harness_chat', None)
            chat = ('' if cur is None else str(cur).strip())
        if not chat:
            raise CommandError('не указан чат: укажи chat (id чата — '
                               'строка)')
        name = str(req.get('name') or '').strip() or None
        try:
            job = sch.add(chat, text, 'task', name=name,
                          sched=self._schedule_parse(req))
        except scheduler_mod.ScheduleError as e:
            raise CommandError(str(e)) from None
        # when_str + recur_str рядом с when — человекочитаемая дата и
        # расписание повтора (решение владельца 2026-12-21: модель не
        # конвертирует unix-ts в голове)
        job['when_str'] = scheduler_mod.format_when(job.get('when'))
        job['recur_str'] = scheduler_mod.format_recur(job.get('recur'))
        return {'ok': True, 'job': job}

    def _chat_history_live(self, filt, limit):
        """Live-ветка chat_history: история с аккаунта владельца
        (UserApi.export_history, §5.2 rev — одни тулзы, источник
        выбирает демон).

        Активируется вызывающим: явный чат, в сторе бота записей нет.
        user-клиент не подключён — None (вернётся пустой стор-
        результат как есть). Ошибка выгрузки (чат не найден/сеть) →
        CommandError честным текстом. Фильтры (SearchFilter — п155
        R0917) повторяются клиентски: query (подстрока, регистр не
        важен), author (имя или ID), since/until (unix-время). При
        фильтрах выгружаем окно limit*4 (свежие сообщения могли не
        сматчиться) и обрезаем до limit."""
        uapi = self._route_user_api()
        if uapi is None:
            return None
        filtered = bool(filt.query or filt.author
                        or filt.since is not None or filt.until is not None)
        try:
            # п156 R0914: fetch — инлайн (одноиспользуемая); окно
            # limit*4 при фильтрах — см. докстринг
            msgs = uapi.export_history(
                filt.chat, limit=limit * 4 if filtered else limit)
        except UserApiError as e:
            raise CommandError(f'chat_history: {e}') from None
        q = str(filt.query).lower() if filt.query else None
        author = str(filt.author).lower() if filt.author else None
        rows = []
        for msg in msgs:
            text = str(msg.get('text') or '')
            if q and q not in text.lower():
                continue
            if author:
                who = str(msg.get('author') or '').lower()
                aid = str(msg.get('author_id') or '')
                if author not in who and author != aid:
                    continue
            try:
                date = float(msg.get('date') or 0)
            except (TypeError, ValueError):
                date = 0.0
            if filt.since is not None and date < float(filt.since):
                continue
            if filt.until is not None and date > float(filt.until):
                continue
            rows.append(msg)
            if len(rows) >= limit:
                break
        return self._format_account_history(rows, filt, limit, filtered)

    def _format_account_history(self, rows, filt, limit,
                                truncated_window=False):
        """Live-история → текст построчно; формат как у
        _format_chathistory (дата | чат | автор | #mid |
        deleted=False — п174, затем текст), заголовок честно
        помечает источник (аккаунт владельца, не стор). Фильтры
        заголовка — SearchFilter (п155 R0917).
        truncated_window — фильтры сужали окно выгрузки: футер
        предупреждает, что старое не проверялось. Пустая выдача —
        подсказка про поиск без chat (чат всегда явный)."""
        head = (f'chat_history: записей {len(rows)} '
                '(источник: аккаунт владельца — live-выгрузка)')
        filters = []
        if filt.query:
            filters.append(f'query="{filt.query}"')
        if filt.author:
            filters.append(f'author="{filt.author}"')
        filters.append(f'chat={filt.chat}')
        head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not rows:
            lines.append('Ничего не найдено.')
            lines.append(CHATHISTORY_NO_MATCH_HINT)
        else:
            for msg in rows:
                who = str(msg.get('author') or msg.get('author_id') or '?')
                if msg.get('out'):
                    who += ' [исх.]'
                # п174: флаг deleted=False — live-выгрузка отдаёт
                # только живые сообщения (удалённые Telegram не
                # возвращает); формат единый со стор-веткой
                lines.append(f'{_fmt_unix(msg.get("date"))} | '
                             f'чат {filt.chat} | '
                             f'{who} | #{msg.get("message_id")} | '
                             f'deleted=False')
                text = str(msg.get('text') or '')
                media = msg.get('media')
                if media:
                    text = f'[{media}]' + (f' {text}' if text else '')
                if text:
                    lines.append(text)
            if truncated_window:
                lines.append('(фильтры сужали окно выгрузки — более '
                             'старые сообщения не проверялись)')
        return '\n'.join(lines)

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
        return group_by, chat, since, until, self._limit_arg(req, prefix=prefix)

    def _format_chathistory_stats(self, groups, filt, group_by, limit):
        """Агрегаты → таблица построчно (для модели). Заголовок —
        группировка и фильтры (SearchFilter — п155 R0917); на группу —
        «ключ: N записей, X симв., Y слов»; при упоре в limit —
        намёк сузить фильтр."""
        head = f'chat_stats: групп {len(groups)} ({group_by})'
        filters = []
        if filt.chat is not None and str(filt.chat) != '':
            filters.append(f'chat={filt.chat}')
        if filt.since is not None:
            filters.append(f'since={filt.since}')
        if filt.until is not None:
            filters.append(f'until={filt.until}')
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
        value = req.get(key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            raise CommandError(
                f'{prefix}: {key} — unix-время (число)') from None

    @staticmethod
    def _chathistory_arg_int(req, key, prefix='chat_history'):
        """Целочисленный аргумент (reply_to/before_id) или None;
        мусор — CommandError (конвенция ясного отказа)."""
        raw = req.get(key)
        if raw is None:
            return None
        value = chathistory.to_int(raw)
        if value is None:
            raise CommandError(
                f'{prefix}: {key} — целое число') from None
        return value

    @staticmethod
    def _chathistory_arg_media(req, prefix='chat_history'):
        """Аргумент media: тип из CHAT_HISTORY_MEDIA_TYPES или
        'any' (любое медиа); мусор — CommandError со списком
        типов (конвенция ясного отказа, LLM-ревью 2026-12-20)."""
        value = req.get('media')
        if value is None or str(value) == '':
            return None
        mv = str(value)
        if mv not in CHAT_HISTORY_MEDIA_TYPES:
            raise CommandError(
                f'{prefix}: media — тип из списка: '
                + ', '.join(CHAT_HISTORY_MEDIA_TYPES))
        return mv

    def _format_chathistory(self, rows, filt, extra, limit):
        """Результаты поиска → текст построчно (для модели). Заголовок:
        число записей и фильтры (SearchFilter/SearchExtra — п155
        R0917); на запись — «дата | чат | автор | #mid», затем текст
        (усечён), удалённым — «[удалено: время]». Выдача упёрлась в
        limit — футер с курсором следующей страницы: before_id =
        внутренний id самой старой записи выдачи (пагинация по
        внутреннему id, LLM-ревью 2026-12-20 — message_id уникален
        только внутри чата). regex — флаг (extra.regex): query —
        паттерн (регистр не важен); на записи — метка «[match→поля]»,
        какие значимые поля сматчил regex (LLM-ревью #1082 — иначе
        тихий матч по автору/цитате был бы unexpected)."""
        head = f'chat_history: записей {len(rows)}'
        if len(rows) >= limit:
            head += f' (показано {limit} — возможно, есть ещё)'
        # фильтры — условия перенесены в comprehension-фильтр
        # (ветки if не на считаются); порядок проверок сохранён
        pat = filt.query if extra.regex else None
        filters = [label for cond, label in (
            (filt.query, f'query="{filt.query}"'),
            (pat, 'regex'),
            (filt.chat is not None and str(filt.chat) != '',
             f'chat={filt.chat}'),
            (filt.author, f'author="{filt.author}"'),
            (extra.reply_to is not None, f'reply_to={extra.reply_to}'),
            (extra.media, f'media={extra.media}'),
            (extra.before_id is not None,
             f'before_id={extra.before_id}'),
        ) if cond]
        if filters:
            head += ' [' + ', '.join(filters) + ']'
        lines = [head]
        if not rows:
            lines.append('Ничего не найдено.')
            if filt.chat is not None and str(filt.chat) != '':
                lines.append(CHATHISTORY_NO_MATCH_HINT)
            return '\n'.join(lines)
        for row in rows:
            lines.extend(self._format_chathistory_row(row, pat))
        if len(rows) >= limit:
            lines.append(f'Следующая страница (старее): '
                         f'before_id={rows[-1][6]}')
        return '\n'.join(lines)

    def _format_chathistory_row(self, row, pat):
        """Одна запись поиска → список строк (заголовок + текст +
        «[удалено]»). Перенос дословный из _format_chathistory
        (п156 R0914). п174 (решение владельца 2026-12-30): в
        заголовке — флаг deleted=True/False (признак удалённого
        сообщения; имя и формат — решение владельца)."""
        date, cid, mid, auth, deleted_at, raw = row[:6]
        try:
            rec = json.loads(raw)
        except (ValueError, TypeError):
            rec = {}
        who = auth or rec.get('author') or '?'
        if rec.get('out'):
            who += ' [исх.]'
        line = (f'{_fmt_unix(date)} | чат {cid} | {who} | '
                f'#{mid} | deleted={deleted_at is not None}')
        if pat:
            fields = _regex_matched_fields(rec, pat)
            if fields:
                line += f' [match→{",".join(fields)}]'
        out = [line]
        text = _chathistory_text(rec)
        if text:
            out.append(text)
        if deleted_at is not None:
            out.append(f'[удалено: {_fmt_unix(deleted_at)}]')
        return out

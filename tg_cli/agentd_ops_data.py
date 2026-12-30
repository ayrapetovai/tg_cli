"""op_*-операции контента и аудита демона: медиа, опросы,
правка, модерация, история, статистика (OpsDataMixin).

Перенос дословно из agentd_ops.py (п152, C0302 — размер
модуля); ре-экспорт через фасад agentd_ops.py."""
import json
import re
import time

from . import chathistory
from .agentd_interaction import SentExtra
from .api import PollConfig, PollExtra, TelegramError
from .commands import CommandError
from .user_api import SAVED_MESSAGES_CHAT_ID, UserApiError
from .agentd_util import (CHAT_MEMBERS_LIMIT_CAP,
                          CHAT_MEMBERS_LIMIT_DEFAULT, CHATS_DIALOGS_CAP,
                          CHATS_SAVED_TITLE, CHATS_SORTS, CHATS_TYPES,
                          CONTACTS_CACHE_TTL, CONTACTS_LIMIT_CAP,
                          CONTACTS_LIMIT_DEFAULT, SENT_ORIGINS,
                          _looks_like_caption_error, _rank_contacts)


def _chats_sort_key(obj, sort):
    """Ключ сортировки выдачи chats (п164): unread — непрочитанные
    убыв. (tie-break — title, затем chat_id); id — chat_id возр.;
    title (по умолчанию) — название, затем chat_id. chat_id может
    быть str (бот-стор) — ключ устойчив к смешению (числовые id
    идут перед строковыми)."""
    cid = obj['chat_id']
    try:
        cid_key = (0, int(cid), '')
    except (TypeError, ValueError):
        cid_key = (1, 0, str(cid))
    title = str(obj.get('title') or '').lower()
    if sort == 'unread':
        return (-obj['unread'], title, cid_key)
    if sort == 'id':
        return cid_key
    return (title, cid_key)


class OpsDataMixin:
    """op_*-операции контента и аудита: медиа, опросы, правка, модерация, история, статистика.

    Перенос из OpsMixin (R0904 — п150)."""

    def _poll_params(self, req):
        """Параметры send_poll (валидация п138/п140 + сборка
        PollConfig/PollExtra для api/user_api send_poll): вопрос,
        варианты, флаги опроса, время/доставка/тексты. Валидация
        жёсткая (п140): вопрос ≤300, опции 2–12 по ≤100 без дублей,
        quiz+correct_option_ids 0-based (legacy correct_option —
        одиночный индекс), open_period/close_date 5..2628000 не
        вместе, explanation ≤200 только с quiz, description ≤1024.
        Вынесено из op_send_poll (п180: R0914 — маршрутизация
        добавила локалы)."""
        question = str(req.get('question') or '').strip()
        if not question:
            raise CommandError('send_poll: не указан вопрос опроса')
        if len(question) > self._POLL_QUESTION_MAX:
            raise CommandError(
                f'send_poll: вопрос слишком длинный ({len(question)} '
                f'симв.; лимит {self._POLL_QUESTION_MAX})')
        options = self._poll_options(req)
        quiz = bool(req.get('quiz'))
        multiple_flag = bool(req.get('allows_multiple_answers'))
        # п140 (Bot API 10.5): correct_option_ids — перенос дословный
        # в _poll_correct_ids
        correct_ids = self._poll_correct_ids(req, quiz, multiple_flag,
                                             len(options))
        # п140: open_period/close_date — перенос дословный в
        # _poll_period
        open_period, close_date = self._poll_period(req)
        # п140: пояснение викторины (quiz) и описание опроса —
        # перенос дословный в _poll_texts
        explanation, description = self._poll_texts(req, quiz)
        revote = req.get('allows_revoting')
        cfg = PollConfig(
            is_anonymous=bool(req.get('is_anonymous', True)),
            quiz=quiz, correct_option_ids=correct_ids,
            multiple=multiple_flag,
            shuffle=bool(req.get('shuffle_options')),
            hide_results=bool(
                req.get('hide_results_until_closes')),
            revote=None if revote is None else bool(revote))
        ext = PollExtra(open_period=open_period, close_date=close_date,
                        reply_to=req.get('reply_to'),
                        silent=bool(req.get('silent')),
                        explanation=explanation,
                        description=description)
        return question, options, cfg, ext

    def op_send_poll(self, req):
        """Нативный опрос Telegram (п138; п140 — актуализация под Bot
        API 10.5: options InputPollOption, correct_option_ids массив,
        опции 1–12, open_period/close_date до 2628000 с, reply_parameters,
        allows_multiple_answers/shuffle_options/hide_results_until_closes/
        allows_revoting/explanation/description).

        п180: dual-маршрутизация — отправитель выбирает демон по чату
        назначения (_send_route, решение владельца 2026-12-28, как у
        op_send/op_send_media): бот-зона → Bot API sendPoll; зона
        аккаунта → user_api.send_poll (MTProto sendMedia +
        inputMediaPoll — эмпирика п180: Poll(id=0, hash=0), сервер
        присваивает настоящие poll_id/hash). Голоса боту НЕ
        доставляются — результаты читает аккаунт владельца
        (op_poll_results). description — только бот-режим (у MTProto
        Poll нет поля описания). Квитанция: {chat_id, message_id,
        date, account, options} — message_id нужен для survey_results.
        """
        chat = req['chat']
        question, options, cfg, ext = self._poll_params(req)
        route = self._send_route(chat)
        if route == 'user':
            # зона аккаунта владельца (@username/+телефон Bot API так
            # не адресует; чат владельца с кем-либо; чат бота с другим
            # человеком; «Избранное»)
            uapi = self._route_user_api()
            if uapi is None:
                why = ('получатель @username/+телефон — так бот не '
                       'адресует' if self._user_peer(chat)
                       else 'чат назначения — не из бот-зоны')
                raise CommandError(
                    f'send_poll: {why}; отправка только от аккаунта '
                    'владельца; user-клиент не подключён (agent '
                    'status → user_login)')
            msg, account = uapi.send_poll(chat, question, options,
                                          cfg, ext), 'user'
        else:
            msg, account = self._bot_else_user(
                'send_poll',
                lambda: self.api.send_poll(chat, question, options,
                                           cfg, ext),
                lambda u: u.send_poll(chat, question, options, cfg,
                                      ext),
                chat=chat)
        self._mark_sent()
        self._log_sent(chat, msg, f'[опрос] {question}', 'poll',
                       SentExtra(reply_to=ext.reply_to, media='poll',
                                 account=account))
        out = {'chat_id': chat,
               'message_id': (msg or {}).get('message_id'),
               'date': (msg or {}).get('date'),
               'account': account,
               'options': len(options)}
        if account == 'user' and ext.description:
            # честность квитанции: описание в MTProto-опрос не уходит
            out['note'] = ('description не применён — отправка от '
                           'аккаунта (у MTProto-опроса нет поля '
                           'описания)')
        return out

    def op_poll_results(self, req):
        """Результаты опроса через аккаунт владельца (п138): Bot API
        не доставляет боту голоса — читает MTProto-аккаунт (dual-режим;
        user-клиент подключён). Чистый bot-режим — честная ошибка.
        Квитанция — словарь user_api.poll_results: {question, options,
        votes, total_voters, closed, public_voters, quiz, solution?}.
        """
        chat = req.get('chat')
        if chat is None:
            raise CommandError('poll_results: не указан chat')
        mid = req.get('message_id')
        if mid is None:
            raise CommandError('poll_results: не указан message_id')
        uapi = self._route_user_api()
        if uapi is None:
            raise CommandError(
                'poll_results: результаты читает аккаунт владельца — '
                'user-клиент не подключён (agent status → user_login); '
                'Bot API голоса опросов боту не доставляет')
        return uapi.poll_results(chat, mid)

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
        self._log_sent(chat, msg, req['text'], 'edit',
                       SentExtra(account=account))
        return {'chat_id': chat,
                'message_id': (msg or {}).get('message_id', mid),
                'date': (msg or {}).get('date'),
                'account': account}

    def op_delete(self, req):
        """op_delete: удалить сообщение (chat, mid)."""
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
        # удаляется и остаётся в поиске с меткой «[удалено: время]»
        # и флагом deleted=True. Bot API событий об удалениях чужих
        # сообщений не передаёт (сверено с чейнджлогом) — хук покрывает
        # удаления самого бота; внешние удаления (владелец с телефона,
        # третьи лица) помечаются событиями аккаунт-клиента (п174,
        # _drain_deletions). Харнес выключен — стора нет.
        if self._store._chathistory is not None:
            self._store._chathistory.mark_deleted(chat, mid)
        return {'chat_id': chat, 'message_id': mid, 'account': account}

    def op_react(self, req):
        """op_react: реакция-эмодзи на сообщение."""
        chat, mid, emoji = req['chat'], req['mid'], req['emoji']
        # Авто-маршрутизация (§5.2 rev): 400/403 — фолбэк на аккаунт
        _, account = self._bot_else_user(
            'react',
            lambda: self.api.set_message_reaction(chat, mid, emoji),
            lambda u: u.set_message_reaction(chat, mid, emoji),
            chat=chat)
        # Аудит (запрос владельца 2026-12-22): до этого в logs.jsonl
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
        if author == self._run.owner_id:
            raise CommandError(f'{author} — владелец: флаг не ставится')
        reason = req.get('reason')
        self.log.info('промпт-хак: флаг author=%s причина=%r', author, reason)
        thr = self.cfg.hack_ban_threshold
        with self.lock:
            self._guards.hacks[author] = self._guards.hacks.get(author, 0) + 1
            if thr is not None and self._guards.hacks[author] > thr \
                    and author not in self._guards.banned:
                self._guards.banned.add(author)
                # Событие бана в общий лог: строка бана + хвост
                # последних сообщений автора (обрезаны до 500 симв.)
                self.log.warning('промпт-хак: бан author=%s порог=%s',
                                 author, thr)
                tail_limit = self.cfg.ban_log_messages
                if tail_limit > 0:
                    tail = [m for m in reversed(self._inbox.inbox)
                            if str(m.get('author_id')) == author
                            ][:tail_limit]
                    for m in reversed(tail):
                        text = str(m.get('text') or '')[:500]
                        self.log.warning('бан хвост: author=%s mid=%s '
                                         'текст=%r',
                                         author, m.get('message_id'), text)
            # Реестр (п108.2): счётчик и бан переживают рестарт
            self._rt_save_hacks()
        return {'flagged': author, 'reason': reason}

    def op_allow_stranger(self, req):
        """op_allow_stranger: добавить незнакомца в белый список."""
        author = str(req.get('author') or '').strip()
        if not author:
            raise CommandError('не указан автор')
        with self.lock:
            if author not in self._guards.stranger_ok:
                self._guards.stranger_ok.add(author)
                # Реестр (п108.2): разрешение переживает рестарт
                self._rt_save_strangers()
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
        if self._run.mode == 'open':
            raise CommandError(
                'whitelist: список не используется (режим open — '
                'белый список не задан)')
        with self.lock:
            if action == 'add':
                if author in self._run.filt_allow:
                    return {'ok': True, 'action': 'add', 'id': author,
                            'noop': True}
                self._run.filt_allow.add(author)
                added = True
            else:
                if author not in self._run.filt_allow:
                    raise CommandError(f'whitelist: id {author} не в '
                                       'списке')
                self._run.filt_allow.discard(author)
                added = False
            snapshot = sorted(self._run.filt_allow)
        self.log.info('белый список на лету: %s id=%s → %s',
                      'добавлен' if added else 'удалён', author, snapshot)
        return {'ok': True, 'action': action, 'id': author,
                'allow': snapshot}

    def op_strangers(self, req):
        """op_strangers: список незнакомцев (под локом)."""
        with self.lock:
            return {'strangers': [{'author_id': a, 'name': e['name'],
                                   'first_seen': e['first_seen']}
                                  for a, e in self._guards.strangers.items()],
                    'allowed': sorted(self._guards.stranger_ok)}

    def _chats_opts(self, req):
        """Разбор и валидация параметров chats (п164): query —
        подстрока поиска (title/username/chat_id, регистр не важен);
        type — CHATS_TYPES; unread_only; sort — CHATS_SORTS; limit —
        1..200 (0/отсутствует — без потолка). Неизвестные type/sort —
        CommandError с перечнем допустимых (конвенция op_sent
        origin). Возврат: (q, t, s, limit, unread_only)."""
        q = req.get('query')
        q = str(q).strip().lower() if q is not None else ''
        t = req.get('type')
        t = str(t) if t is not None else None
        if t is not None and t not in CHATS_TYPES:
            raise CommandError(
                f'chats: неизвестный type: {t!r} (допустимы: '
                + ', '.join(sorted(CHATS_TYPES)) + ')')
        s = str(req.get('sort') or 'title')
        if s not in CHATS_SORTS:
            raise CommandError(
                f'chats: неизвестный sort: {s!r} (допустимы: '
                + ', '.join(CHATS_SORTS) + ')')
        try:
            limit = int(req.get('limit') or 0)
        except (TypeError, ValueError):
            raise CommandError('chats: limit — целое число') from None
        if limit and not 1 <= limit <= 200:
            raise CommandError('chats: limit — в пределах 1..200')
        return q, t, s, limit, bool(req.get('unread_only'))

    def _chats_collect(self):
        """Собрать единый словарь по chat_id (п163): chat_id/title/
        src/unread (+ type/username, когда известны — из диалогов).
        Источники: бот-стор (inbox; unread — записи сверх cursor) и
        диалоги аккаунта (unread — из диалога, перспектива владельца;
        при слиянии он приоритетнее бот-стора)."""
        by_id = {}
        with self.lock:
            lines = list(self._inbox.inbox)
            read = min(self._inbox.cursor, len(lines))
        for i, rec in enumerate(lines):
            cid = rec.get('chat_id')
            e = by_id.setdefault(str(cid), {'chat_id': cid, 'title': '',
                                            'src': set(), 'unread': 0})
            e['src'].add('bot')
            if i >= read:
                e['unread'] += 1
            if not e['title'] and rec.get('chat'):
                e['title'] = rec['chat']
        uapi = self._route_user_api()
        if uapi is None:
            return by_id
        try:
            dialogs = uapi.get_dialogs(limit=CHATS_DIALOGS_CAP)
        except Exception:
            # аккаунт недоступен (сеть/FloodWait исчерпан) —
            # бот-часть остаётся честной
            self.log.warning('chats: диалоги аккаунта не получены',
                             exc_info=True)
            return by_id
        uid = (getattr(self._user, '_user_info', None) or {}).get('id')
        for dg in dialogs:
            cid = dg.get('id')
            title = dg.get('title')
            # п171 (вместо п170-слияния): self-peer (peer == id
            # владельца) — «Избранное» (Saved Messages). Id этого
            # диалога в Telegram совпадает с id личного чата бота с
            # владельцем — две разные сущности под одним числом;
            # подставляем синтетический SAVED_MESSAGES_CHAT_ID, чтобы
            # записи не сливались, и явный заголовок (у диалога нет
            # своего имени — Telegram даёт имя владельца)
            if uid is not None and str(cid) == str(uid):
                cid = SAVED_MESSAGES_CHAT_ID
                title = CHATS_SAVED_TITLE
            e = by_id.setdefault(str(cid), {'chat_id': cid, 'title': '',
                                            'src': set(), 'unread': 0})
            e['src'].add('user')
            if title:
                e['title'] = title
            for key in ('type', 'username'):
                if dg.get(key):
                    e[key] = dg[key]
            e['unread'] = int(dg.get('unread') or 0)
        return by_id

    def _chats_registry_remember(self, chat_id, title):
        """Демон-писатель реестра чатов (п184, решение владельца
        2026-12-30: «чаты демона и чаты REPL-режима должны быть
        одними и теми же»): демон пишет знакомые чаты в
        runtime.db.chats — ту же таблицу, что читает REPL (команда
        chats, Tab-дополнение, резолв имени). Best effort: сбой
        реестра — warning, в op/главный цикл не падает. Голые демоны
        тестов (__new__ без cfg/runtime) — пропуск (паттерн
        _persist_offset)."""
        if chat_id is None:
            return
        store = getattr(getattr(self, 'cfg', None), 'runtime', None)
        if store is None:
            return
        try:
            store.remember_chat(chat_id, title or str(chat_id))
        except Exception:
            self.log.warning('chats: чат не синкан в реестр (%s)',
                             chat_id, exc_info=True)

    def op_chats(self, req):
        """Чаты: единый список объектов чата (п163 + параметры п164,
        требования владельца 2026-12-28: «chats должен просто
        возвращать объекты чата, с chat_id»; «берем все, и
        unread_only и sort»).

        Источники: бот-стор (inbox) и диалоги аккаунта владельца
        (get_dialogs, потолок CHATS_DIALOGS_CAP) — при подключённом
        user-клиенте. Объект: chat_id, title, type/username (когда
        известны — из диалогов), unread, source: 'bot'|'user'|
        'bot+user'. Дубликаты по chat_id схлопнуты (title и unread —
        из диалогов: перспектива владельца).

        Параметры (п164): query — подстрока в title/username/chat_id
        (регистр не важен); type — фильтр по типу (объекты бот-стора
        без типа при активном фильтре отсеиваются); unread_only —
        только unread > 0; sort — title (по умолчанию)/unread
        (сначала непрочитанные)/id; limit — потолок выдачи после
        фильтрации (1..200; по умолчанию — без потолка, список
        ограничен потолком диалогов). Разбор — _chats_opts, сборка —
        _chats_collect, сортировка — _chats_sort_key. Синк реестра
        (п184): собранные чаты пишутся в runtime.db.chats
        (демон-писатель — общая с REPL таблица: chats/Tab/резолв)."""
        q, t, s, limit, unread_only = self._chats_opts(req)
        collected = self._chats_collect()
        # п184: демон-писатель — весь собранный список (бот-стор +
        # диалоги аккаунта) в реестр до фильтрации
        for e in collected.values():
            self._chats_registry_remember(e['chat_id'], e.get('title'))
        out = []
        for e in collected.values():
            if q and not (q in str(e.get('title') or '').lower()
                          or q in str(e.get('username') or '').lower()
                          or q in str(e['chat_id'])):
                continue
            if t is not None and e.get('type') != t:
                continue
            if unread_only and not e['unread']:
                continue
            src = e.pop('src')
            obj = {'chat_id': e['chat_id']}
            if e.get('title'):
                obj['title'] = e['title']
            for key in ('type', 'username'):
                if e.get(key):
                    obj[key] = e[key]
            obj['unread'] = e['unread']
            obj['source'] = ('bot+user' if src == {'bot', 'user'}
                             else next(iter(src)))
            out.append(obj)
        out.sort(key=lambda o: _chats_sort_key(o, s))
        if limit:
            out = out[:limit]
        return {'chats': out}

    def op_contacts(self, req):
        """Адресная книга аккаунта владельца (срез «контакты»,
        одобрение владельца 2026-12-20): UserApi.get_contacts (MTProto
        contacts.GetContacts) — гибрид: кеш в демоне с TTL
        (CONTACTS_CACHE_TTL) + fresh=true (живой вызов), поиск по
        релевантности (_rank_contacts).

        fresh=true или кеш протух — живой запрос к Telegram (кеш
        обновляется); иначе — кеш (сеть не трогается). query — поиск
        по релевантности. Только админ (персональные данные третьих
        лиц — явный страж, как у cd/download). Аккаунт не
        подключён — честная ошибка; сбой живого вызова — наверх
        (устаревший кеш при ошибке не отдаём)."""
        if not getattr(self._turn_ctx, '_harness_is_admin', False):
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

    def op_chat_members(self, req):
        """Список участников чата (п166, вариант C; решение владельца
        2026-12-28): ТОЛЬКО аккаунт владельца (UserApi.
        list_chat_members — MTProto get_participants); Bot API
        участников не перечисляет в принципе (getChatMember — статус
        одного известного id), поэтому бот-фолбэка нет: аккаунт не
        подключён — честная ошибка (паттерн contacts). FloodWait
        перечисления отрабатывается в обёртке (retry_on_flood).
        limit — защита от тяжёлого перебора больших групп: по
        умолчанию CHAT_MEMBERS_LIMIT_DEFAULT, потолок
        CHAT_MEMBERS_LIMIT_CAP. Запись участника — user_to_dict
        ({id, first_name, last_name, username, is_bot}). Чат не
        найден/недоступен — ошибка аккаунта наверх (UserApiError)."""
        chat = req.get('chat')
        if chat is None:
            raise CommandError('chat_members: нужен chat')
        # п172: «Избранное» (chat_id 0) — self-чат, участников нет
        if self._saved_messages(chat):
            raise CommandError(
                'chat_members: у «Избранного» (chat_id 0) нет '
                'участников — это self-чат аккаунта')
        uapi = self._route_user_api()
        if uapi is None:
            raise CommandError(
                'chat_members: только аккаунт владельца (Bot API '
                'участников не перечисляет); user-клиент не подключён '
                '(agent status → user_login)')
        try:
            limit = (int(req['limit']) if req.get('limit') is not None
                     else CHAT_MEMBERS_LIMIT_DEFAULT)
        except (TypeError, ValueError):
            raise CommandError(
                'chat_members: limit должен быть целым числом') from None
        limit = max(1, min(limit, CHAT_MEMBERS_LIMIT_CAP))
        members = uapi.list_chat_members(chat, limit=limit)
        return {'chat_id': chat, 'count': len(members),
                'limit': limit, 'members': members}

    def op_export_records(self, req):
        """op_export_records: выгрузка записей истории чата."""
        chat = str(req.get('chat'))
        with self.lock:
            recs = [d for d in self._inbox.inbox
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
            log = list(self._store.sent_log)
        if chat is not None:
            cs = str(chat)
            log = [r for r in log if str(r.get('chat_id')) == cs]
        if origin is not None:
            log = [r for r in log if r.get('origin') == origin]
        tail = log[-limit:]
        return {'count': len(tail), 'messages': list(reversed(tail))}

    def _history_opts(self, req):
        """Фильтры запроса истории: разбор аргументов (query/author/
        since/until/reply_to/before_id/media/regex/limit) с валидацией.
        Перенос дословный из op_history (п156 R0914)."""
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
        return {'query': query, 'author': author, 'since': since,
                'until': until, 'reply_to': reply_to,
                'before_id': before_id, 'media': media,
                'regex': regex, 'limit': limit}

    def _history_messages(self, rows):
        """Строки поиска → список сообщений квитанции. Перенос
        дословный из op_history (п156 R0914)."""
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
        return messages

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
        if self._store._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        # разбор фильтров — _history_opts (перенос дословный);
        # построение filt/extra — ЗДЕСЬ, в try: конструкторы компилируют
        # regex и могут бросить RegexTimeout/RegexTooComplex (ReDoS-
        # страховка ниже)
        opts = self._history_opts(req)
        try:
            filt = chathistory.SearchFilter(
                query=opts['query'], chat=req.get('chat'),
                author=opts['author'], since=opts['since'],
                until=opts['until'])
            extra = chathistory.SearchExtra(reply_to=opts['reply_to'],
                                            media=opts['media'],
                                            before_id=opts['before_id'],
                                            regex=opts['regex'])
            rows = self._store._chathistory.search(filt, extra,
                                                   limit=opts['limit'])
            total = self._store._chathistory.count(filt, extra)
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
        messages = self._history_messages(rows)
        return {'count': len(messages), 'total': total,
                'messages': messages}

    def op_sessions(self, req):
        """Сессии харнеса: у каких чатов есть диалог (число сообщений
        истории). п101: в групповых чатах сессия на АВТОРА — ключ
        «chat_id:author_id» разбирается на chat_id и author_id
        (модель видит состав сессий группы). Харнес выключен —
        честная ошибка."""
        if self._core.harness is None:
            raise CommandError('харнес не запущен (harness.enabled=false)')
        sessions = self._core.harness.sessions.chats()
        out = []
        for cid, s in sorted(sessions.items(), key=lambda kv: str(kv[0])):
            ks = str(cid)
            if ':' in ks:
                chat_k, author_k = ks.split(':', 1)
            else:
                chat_k, author_k = ks, None
            entry = {'chat_id': chat_k, 'messages': len(s.history)}
            if author_k is not None:
                entry['author_id'] = author_k
            out.append(entry)
        return {'sessions': out}

    def op_session_history(self, req):
        """История сессии харнеса: чтение чужого диалога («админу все
        сообщения и все истории»). limit — хвост истории (1..500, по
        умолчанию 50). Ключ сессии — как в sessions: chat_id; в
        групповых чатах (п101) — «chat_id:author_id»."""
        if self._core.harness is None:
            raise CommandError('харнес не запущен (harness.enabled=false)')
        cid = req.get('chat')
        if cid is None:
            raise CommandError('session_history: нужен chat')
        try:
            limit = int(req.get('limit') or 50)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 500))
        sessions = self._core.harness.sessions.chats()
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
        if self._store._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        query = req.get('query')
        query = str(query) if query is not None else None
        author = req.get('author')
        author = str(author) if author is not None else None
        # Критерии/доп. параметры — SearchFilter/SearchExtra (п155
        # R0917): строятся один раз на поиск, live-ветку и формат;
        # разбор аргументов (время/целое/медиа) в конструировании —
        # валидация и порядок отказов те же
        filt = chathistory.SearchFilter(
            query=query, chat=req.get('chat'), author=author,
            since=self._chathistory_arg_time(req, 'since'),
            until=self._chathistory_arg_time(req, 'until'))
        extra = chathistory.SearchExtra(
            reply_to=self._chathistory_arg_int(req, 'reply_to'),
            before_id=self._chathistory_arg_int(req, 'before_id'),
            media=self._chathistory_arg_media(req),
            regex=bool(req.get('regex')))
        if extra.regex and query:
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
            rows = self._store._chathistory.search(filt, extra,
                                                   limit=limit)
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
        # Условие вынесено в имя (п149): длинный BoolOp в тесте if —
        # R0916; поведение идентично (and-короткое замыкание).
        can_attach_live = (not rows and filt.chat is not None
                           and not extra.regex and extra.before_id is None
                           and extra.reply_to is None
                           and extra.media is None)
        if can_attach_live:
            live = self._chat_history_live(filt, limit)
            if live is not None:
                return live
        return self._format_chathistory(rows, filt, extra, limit)

    def op_stats(self, req):
        """Агрегаты истории чата (сокет-оп — CLI agent chat-stats):
        GROUP BY автор/день + фильтры chat/since/until. Квитанция —
        структура: {group_by, total_records, groups:[{key, count,
        chars, words}]}. Харнес выключен — честная ошибка."""
        if self._store._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        group_by, chat, since, until, limit = \
            self._stats_args(req, 'stats')
        groups = self._store._chathistory.stats(group_by=group_by, chat=chat,
                                         since=since, until=until,
                                         limit=limit)
        total = self._store._chathistory.count(
            chathistory.SearchFilter(chat=chat, since=since,
                                     until=until))
        return {'group_by': group_by, 'total_records': total,
                'groups': groups}

    def op_chat_stats(self, req):
        """Агрегаты истории чата (тулз chat_stats — для модели):
        таблица построчно «ключ: N записей, X симв., Y слов» +
        заголовок с группировкой и фильтрами. В отличие от
        chat_history (список записей) — сводные данные. Харнес
        выключен — честная ошибка."""
        if self._store._chathistory is None:
            raise CommandError('история чата не запущена '
                               '(harness.enabled=false)')
        group_by, chat, since, until, limit = \
            self._stats_args(req, 'chat_stats')
        groups = self._store._chathistory.stats(group_by=group_by, chat=chat,
                                         since=since, until=until,
                                         limit=limit)
        return self._format_chathistory_stats(
            groups, chathistory.SearchFilter(chat=chat, since=since,
                                             until=until),
            group_by, limit)

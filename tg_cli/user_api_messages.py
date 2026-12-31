"""UserApiMessagesMixin — методы аккаунта в стиле Bot API: чаты,
диалоги, контакты, сообщения (отправка/правка/удаление/пересылка/
реакции), индикатор печати, закрепление, выход из чата.

Перенос дословно из user_api.py (п194, C0302 — размер модуля;
прецедент п152); ре-экспорт через фасад user_api.py. Методы
обращаются к инфраструктуре UserApi через self (_entity, _throttle,
_tl_call, _rt, _cfg, _push_ring) — связи с другими подмодулями нет."""
from .user_api_base import (UserApiError, _fwd_header_result, _telethon,
                            chat_to_dict, message_to_dict, user_to_dict)


class UserApiMessagesMixin:
    """Методы аккаунта в стиле Bot API: чаты, диалоги, контакты, сообщения, пересылка, закрепление.

    Перенос из UserApi (R0904 — п150)."""

    def get_me_quiet(self):
        """get_me_quiet: данные бота или None (ошибка — без исключения)."""
        try:
            me = self._tl_call(self._rt.client.get_me)
            return user_to_dict(me) if me else None
        except UserApiError:
            return None

    # --- методы в стиле Bot API -------------------------------------------------
    def get_me(self):
        """get_me: данные бота (dict в стиле Bot API)."""
        return user_to_dict(self._tl_call(self._rt.client.get_me))

    def get_chat(self, chat_id):
        """get_chat: чат (dict в стиле Bot API)."""
        return chat_to_dict(self._entity(chat_id))

    def get_chat_about(self, chat_id):
        """about/bio чата (п162): во Full-сущности — users.
        GetFullUser / channels.GetFullChannel / messages.GetFullChat
        (в базовых User/Channel/Chat поля about нет — TL-схема);
        сущность в запрос передаётся как есть (конвенция клиентского
        кода Telethon). Ошибка или нет доступа — '' (chat_info не
        падает из-за описания)."""
        entity = self._entity(chat_id)
        self._throttle()
        _, _, functions, types, _ = _telethon()

        async def _fetch():
            if isinstance(entity, types.User):
                return await self._rt.client(
                    functions.users.GetFullUserRequest(entity))
            if isinstance(entity, types.Channel):
                return await self._rt.client(
                    functions.channels.GetFullChannelRequest(entity))
            if isinstance(entity, types.Chat):
                return await self._rt.client(
                    functions.messages.GetFullChatRequest(entity.id))
            return None

        try:
            full = self._tl_call(_fetch, retry_on_flood=True)
        except Exception:
            return ''
        about = getattr(full, 'about', None)
        return str(about) if about else ''

    def get_chat_member_count(self, chat_id):
        """get_chat_member_count: число участников (get_participants)."""
        entity = self._entity(chat_id)
        users = self._tl_call(lambda: self._rt.client.get_participants(entity))
        return len(users)

    def list_chat_members(self, chat_id, limit=20):
        """Список участников (Telethon get_participants) до limit человек.

        limit — защита от тяжёлых запросов к большим группам; FloodWait
        при перечислении отрабатывается как на отправке (retry_on_flood).
        """
        entity = self._entity(chat_id)
        self._throttle()
        users = self._tl_call(lambda: list(self._rt.client.get_participants(
            entity, limit=int(limit))), retry_on_flood=True)
        return [user_to_dict(user) for user in users]

    def get_dialogs(self, limit=50):
        """Список диалогов аккаунта (dual-режим, §5.2 rev): Telethon
        iter_dialogs — свежие сверху.

        Запись: {id, title (имя/название), type (private/group/
        supergroup/channel/unknown), username, unread}. limit —
        потолок (<=0 — 100, защита от разбора всего аккаунта;
        FloodWait отрабатывается как на отправке).
        """
        limit = int(limit or 0)
        if limit <= 0:
            limit = 100
        limit = min(limit, 500)
        self._throttle()

        async def _gather():
            res = []
            async for d in self._rt.client.iter_dialogs(limit=limit):
                try:
                    info = chat_to_dict(d.entity)
                except Exception:
                    info = {}
                # п207: личное имя целиком (first+last) — раньше у
                # приватных чатов брался только first_name
                name = ' '.join(x for x in (info.get('first_name'),
                                            info.get('last_name')) if x)
                res.append({'id': int(d.id),
                            'title': (info.get('title') or name
                                      or d.name or ''),
                            'type': info.get('type', 'unknown'),
                            'username': info.get('username') or '',
                            'unread': int(d.unread_count or 0)})
            return res

        return self._tl_call(_gather, timeout=self._cfg.timeout * 4,
                             retry_on_flood=True)

    def get_contacts(self, limit=0):
        """Адресная книга аккаунта (срез «контакты», одобрение
        владельца 2026-12-20).

        Готового метода списка у Telethon нет — прямой вызов
        contacts.GetContactsRequest (hash 0 — полная книга; так же
        делает сам Telethon в _get_entity_from_string).

        Запись: {id, first_name, last_name, username, phone}. limit —
        потолок (<=0 — без потолка); FloodWait отрабатывается как на
        отправке.
        """
        limit = int(limit or 0)
        self._throttle()
        _, _, functions, _, _ = _telethon()

        async def _gather():
            res = await self._rt.client(
                functions.contacts.GetContactsRequest(0))
            users = list(getattr(res, 'users', None) or [])
            if limit > 0:
                users = users[:limit]
            return [{'id': int(user.id),
                     'first_name': user.first_name or '',
                     'last_name': user.last_name or '',
                     'username': user.username or '',
                     'phone': str(getattr(user, 'phone', None) or '')}
                    for user in users]

        return self._tl_call(_gather, timeout=self._cfg.timeout * 4,
                             retry_on_flood=True)

    def send_message(self, chat_id, text, reply_to=None, silent=False, **extra):
        """send_message: отправить текстовое сообщение (user-режим).
        п192: после успешной отправки — пуш в кольцо демона (ring-only,
        events_tap ставит демон; локальный UserApi — tap None, пуша
        нет). Своё сообщение становится видимым в ленте REPL после
        перезапуска (реплей кольца) и в других сессиях/тулзах (п188 —
        своё с тулзы); эхо в отправляющей сессии подавляет п188
        (sent_msgs / маркер летящей отправки — дублей нет)."""
        entity = self._entity(chat_id)
        self._throttle()
        # parse_mode в стиле Bot API ('HTML') → режим Telethon ('html');
        # сущности готовит md_to_html (команда agent send --md)
        parse_mode = {'HTML': 'html'}.get(extra.get('parse_mode'))
        msg = self._tl_call(lambda: self._rt.client.send_message(
            entity, text, reply_to=int(reply_to) if reply_to else None,
            parse_mode=parse_mode), retry_on_flood=True)
        d = message_to_dict(msg, entity)
        self._push_ring('message', d)   # п192: своё — в кольцо (реплей)
        return d

    def send_chat_action(self, chat_id, action='typing'):
        """Индикатор «печатает…» (user-режим): разовый SetTypingRequest.

        Индикатор виден несколько секунд (зависит от клиента); продлить —
        повторным вызовом. Семантика: вызывается при взятии сообщения в
        работу (команда agent typing), wait/poll его не поднимают.
        'cancel' гасит индикатор; остальные действия — карта ниже;
        неизвестное действие — откат на 'typing'. Имена классов действий
        сверены с Telethon 1.46 (все — types.SendMessage*Action; слияние
        дублей п55.1: у старой карты upload_*/record_* имена
        functions.messages.* не существуют — вызов падал AttributeError);
        record_voice/upload_voice — аудио-действия (отдельного voice в
        схеме нет), video_note — «round». Вживую не проверено (Telethon
        в тестах только стабами).
        """
        _, _, functions, types, _ = _telethon()
        entity = self._entity(chat_id)
        self._throttle()
        actions = {
            'typing': types.SendMessageTypingAction,
            'cancel': types.SendMessageCancelAction,
            'upload_photo': types.SendMessageUploadPhotoAction,
            'record_video': types.SendMessageRecordVideoAction,
            'upload_video': types.SendMessageUploadVideoAction,
            'record_voice': types.SendMessageRecordAudioAction,
            'upload_voice': types.SendMessageUploadAudioAction,
            'upload_document': types.SendMessageUploadDocumentAction,
            'choose_sticker': types.SendMessageChooseStickerAction,
            'find_location': types.SendMessageGeoLocationAction,
            'record_video_note': types.SendMessageRecordRoundAction,
            'upload_video_note': types.SendMessageUploadRoundAction,
        }
        cls = actions.get(action, types.SendMessageTypingAction)
        return self._tl_call(
            lambda: self._rt.client(
                functions.messages.SetTypingRequest(entity, cls())),
            retry_on_flood=True)

    def edit_message_text(self, chat_id, message_id, text, **extra):
        """edit_message_text: отредактировать текст сообщения."""
        entity = self._entity(chat_id)
        self._throttle()
        # parse_mode в стиле Bot API ('HTML') → режим Telethon ('html');
        # сущности готовит md_to_html (команда agent edit --md)
        parse_mode = {'HTML': 'html'}.get(extra.get('parse_mode'))
        msg = self._tl_call(lambda: self._rt.client.edit_message(
            entity, int(message_id), text, parse_mode=parse_mode),
            retry_on_flood=True)
        return message_to_dict(msg, entity)

    def edit_message_caption(self, chat_id, message_id, caption, **extra):
        # Telethon правит подпись медиа тем же edit_message (message —
        # новый текст/подпись). В живом тесте не проверено (Telethon в
        # тестовом окружении отсутствует) — как у соседей.
        """edit_message_caption: правка подписи (Telethon: тот же edit_message)."""
        return self.edit_message_text(chat_id, message_id, caption,
                                      **extra)

    def delete_message(self, chat_id, message_id):
        """delete_message: удалить сообщение."""
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client.delete_messages(
            entity, [int(message_id)]), retry_on_flood=True)
        return True

    def set_message_reaction(self, chat_id, message_id, emoji):
        # MTProto: messages.sendReaction с ReactionEmoji(emoticon=...).
        # Доступно не всем чатам (в каналах/группах — зависит от прав и
        # доступных реакций); ошибка Telethon пройдёт как UserApiError.
        """set_message_reaction: реакция-эмодзи (messages.sendReaction)."""
        _, _, functions, types, _ = _telethon()
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client(
            functions.messages.SendReactionRequest(
                peer=entity, msg_id=int(message_id),
                reaction=[types.ReactionEmoji(emoticon=str(emoji))])),
            retry_on_flood=True)
        return True

    def forward_message(self, from_chat_id, chat_id, message_id):
        """forward_message: переслать сообщение (из чата в чат)."""
        src, dst = self._entity(from_chat_id), self._entity(chat_id)
        self._throttle()
        msgs = self._tl_call(lambda: self._rt.client.forward_messages(
            dst, [int(message_id)], from_peer=src), retry_on_flood=True)
        return message_to_dict(msgs[0], dst) if msgs else True

    def resolve_forward(self, chat_id, message_id):
        """Заголовок пересылки сообщения (MTProto) — откуда переслано.

        Bot API для user-пересылок источник не отдаёт (чат/номер
        оригинала несут только пересылки из каналов; часто и скрытый
        источник — forward_origin 'hidden_user') — user-сессия видит
        полный messageFwdHeader (запрос владельца 2026-12-22; фикс
        извлечения 2026-12-22 — см. _fwd_header_result). Возвращает
        словарь {'chat_id': str|None, 'message_id': int|None,
        'detail': {...}} — detail: непустые поля заголовка для лога;
        поля None — чат/номер неизвестны (автор-пользователь без
        Избранного, анонимные пересылки). Исключение — нет доступа/
        сессии (вызывающий помечает «не определён»).
        """
        entity = self._entity(chat_id)
        msgs = self._tl_call(lambda: self._rt.client.get_messages(
            entity, ids=[int(message_id)], limit=1))
        msg = None
        for x in (msgs or ()):
            if x is not None:
                msg = x
                break
        if msg is None:
            return {'chat_id': None, 'message_id': None,
                    'detail': {'reason': 'сообщение не найдено'}}
        try:
            fw = msg.forward    # ленивое свойство: на голом peer может пасть
        except Exception:
            fw = None
        if fw is None:
            return {'chat_id': None, 'message_id': None,
                    'detail': {'reason': 'заголовок отсутствует'}}
        orig = getattr(fw, 'original_fwd', fw)
        return _fwd_header_result(orig)

    def copy_message(self, from_chat_id, chat_id, message_id,
                     silent=False):
        """copy_message: не поддерживается в user-режиме — UserApiError."""
        raise UserApiError(
            'копия в user-режиме недоступна — copyMessage это метод '
            'Bot API; используй forward')

    def pin_chat_message(self, chat_id, message_id):
        """pin_chat_message: закрепить сообщение."""
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client.pin_message(
            entity, int(message_id)), retry_on_flood=True)
        return True

    def unpin_chat_message(self, chat_id, message_id=None):
        """unpin_chat_message: снять закрепление."""
        entity = self._entity(chat_id)
        self._throttle()
        self._tl_call(lambda: self._rt.client.unpin_message(
            entity, int(message_id) if message_id else None),
            retry_on_flood=True)
        return True

    def leave_chat(self, chat_id):
        """leave_chat: покинуть чат."""
        entity = self._entity(chat_id)
        _, _, functions, types, _ = _telethon()
        if not isinstance(entity, types.Channel):
            raise UserApiError('leave поддерживается только для каналов '
                               'и супергрупп')
        self._throttle()
        self._tl_call(lambda: self._rt.client(
            functions.channels.LeaveChannelRequest(channel=entity)))
        return True

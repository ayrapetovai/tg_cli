"""User-зона операций сокет-протокола демона (п185.1): op_user_call —
passthrough UserApi (тонкий клиент DaemonUserApi).

Решение 1 (2026-12-30): унификация функционала — один код UserApi
на обоих путях (экземпляр демона при живом демоне, экземпляр REPL
при фолбэке): вызов публичного метода → выполнение на существующем
UserApi демона (_route_user_api — состояние connected;
_LoopThread.submit сериализует вызовы в loop-поток). Whititelist
USER_API_PASSTHROUGH (user_api_daemon.py) — публичный интерфейс;
вне whitelist — отказ.

Решение б (2026-12-30): аудит send_* — _log_sent (sent_log +
chat_history), account='user' — user-отправки REPL видны в agent
sent/history наравне с отправками демона. Метка ответа НЕ ставится
(_mark_sent): отправка REPL — не ответ на inbox харнеса.
"""
from .agentd_interaction import SentExtra
from .commands_common import CommandError
from .user_api_daemon import USER_API_PASSTHROUGH

# Аудит send_* (решение б): метод → (origin, media). origin —
# существующий путь (SENT_ORIGINS): send/media/poll. send_chat_action
# (индикатор) и schedule_message (шлёт сам Telegram) — не пишется.
_SEND_AUDIT = {
    'send_message': ('send', None),
    'send_photo': ('media', 'photo'),
    'send_document': ('media', 'document'),
    'send_voice': ('media', 'voice'),
    'send_sticker': ('media', 'sticker'),
    'send_video': ('media', 'video'),
    'send_audio': ('media', 'audio'),
    'send_animation': ('media', 'animation'),
    'send_video_note': ('media', 'video_note'),
    'send_poll': ('poll', None),
}


class UserOpsMixin:
    """Миксин AgentDaemon: user-зона операций (п185.1)."""

    def op_user_call(self, req):
        """op_user_call: passthrough UserApi — тонкий клиент демона
        (п185.1). method — публичный метод whitelist; args/kwargs —
        JSON-безопасные; результат → {'result': ...}. Ошибки
        (UserApiError — TelegramError) → конверт {'ok': False}
        (_handle_conn); отказ (не whitelist / клиент не подключён) —
        CommandError."""
        method = str(req.get('method') or '')
        if method not in USER_API_PASSTHROUGH:
            raise CommandError(
                f'user_call: метод недоступен: {method or "(пусто)"}')
        uapi = self._route_user_api()
        if uapi is None:
            raise CommandError('user_call: user-клиент не подключён '
                               '(agent status → user_login)')
        fn = getattr(uapi, method, None)
        if not callable(fn):
            raise CommandError(f'user_call: метод {method} недоступен')
        args = list(req.get('args') or [])
        kwargs = dict(req.get('kwargs') or {})
        result = fn(*args, **kwargs)
        self._audit_user_send(method, args, kwargs, result)
        return {'result': result}

    def _audit_user_send(self, method, args, kwargs, result):
        """Аудит send_* (решение б): sent_log + chat_history —
        account='user' (автор — владелец аккаунта). Не-send — пропуск.
        Текст записи: send_message — args[1]/kwargs.text; send_poll —
        вопрос; медиа — caption."""
        spec = _SEND_AUDIT.get(method)
        if spec is None:
            return
        origin, media = spec
        chat = args[0] if args else kwargs.get('chat_id')
        if method == 'send_message':
            text = (args[1] if len(args) > 1
                    else str(kwargs.get('text') or ''))
        elif method == 'send_poll':
            text = (args[1] if len(args) > 1
                    else str(kwargs.get('question') or ''))
        else:
            text = str(kwargs.get('caption') or '')
        msg = result if isinstance(result, dict) else {}
        self._log_sent(chat, msg, str(text), origin,
                       SentExtra(reply_to=kwargs.get('reply_to'),
                                 media=media, account='user'))

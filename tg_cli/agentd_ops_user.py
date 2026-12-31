"""User-зона операций сокет-протокола демона (п185.1-п185.3):
op_user_call — passthrough UserApi (тонкий клиент DaemonUserApi;
п185.3: результат → _json_safe — JSON-конвенция сериализации);
op_user_events — поток user-событий для REPL (кольцо + long-pull).

Решение 1 (2026-12-30): унификация функционала — один код UserApi
на обоих путях (экземпляр демона при живом демоне, экземпляр REPL
при фолбэке): вызов публичного метода → выполнение на существующем
UserApi демона (_route_user_api — состояние connected;
_LoopThread.submit сериализует вызовы в loop-поток). Whitelist
USER_API_PASSTHROUGH (user_api_daemon.py) — публичный интерфейс;
вне whitelist — отказ.

Решение б (2026-12-30): аудит send_* — _log_sent (sent_log +
chat_history), account='user' — user-отправки REPL видны в agent
sent/history наравне с отправками демона. Метка ответа НЕ ставится
(_mark_sent): отправка REPL — не ответ на inbox харнеса.

Решение 3+4 (2026-12-30): поток user-событий — кольцо демона
(_UserEvents: вторая копия очереди, наполняется хендлерами UserApi
через events_tap; seq — на стороне демона, монотонен через
переподключения) + op user_events с серверным ожиданием на
threading.Condition (notify хендлера будит ждущий поток соединения
немедленно — латентность миллисекунды). message_read — ring-only
пуш (В очередь НЕ класть: дренаж/зеркало истории не затрагиваются).
"""
import time
from datetime import datetime
from pathlib import Path

from .agentd_interaction import SentExtra
from .agentd_util import USER_EVENT_RING, USER_EVENTS_MAX_WAIT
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


def _int_param(value, default):
    """Целый параметр запроса (мусор → default — паттерн op_tail)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float_param(value, default):
    """Вещественный параметр запроса (мусор → default)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _json_safe(value):
    """Результат → JSON-нативные типы (п185.3, конвенция
    сериализации): Path → str; datetime → isoformat; dict/list —
    рекурсивно; tuple — списком (JSON сам сериализует массивом,
    клиент восстанавливает кортеж — _TUPLE_RESULTS). bytes —
    ValueError: вне JSON-конвенции (fetch_message вне whitelist —
    REPL-потребителя нет, vision харнеса читает на стороне демона);
    явная ошибка лучше падения json.dumps в потоке соединения.
    Ключи dict — строки (аудит результатов UserApi, п185.3)."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        raise ValueError('bytes — вне JSON-конвенции сериализации '
                         '(метод: результат не JSON-нативен)')
    if isinstance(value, dict):
        return {k: _json_safe(item) for k, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


class UserOpsMixin:
    """Миксин AgentDaemon: user-зона операций (п185.1, п185.2)."""

    def op_user_call(self, req):
        """op_user_call: passthrough UserApi — тонкий клиент демона
        (п185.1). method — публичный метод whitelist; args/kwargs —
        JSON-безопасные; результат → {'result': ...} (п185.3:
        _json_safe — Path/datetime приводятся к JSON; bytes —
        ValueError). Ошибки (UserApiError — TelegramError) → конверт
        {'ok': False} (_handle_conn); отказ (не whitelist / клиент не
        подключён) — CommandError."""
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
        return {'result': _json_safe(result)}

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

    # --- поток user-событий (п185.2, решение 3+4) -------------------------

    def _user_event_tap(self, item):
        """events_tap UserApi: вторая копия события в кольцо демона —
        поток REPL (updates/watch/chatting читают op user_events).
        Вызывается хендлерами UserApi из loop-потока. seq — на стороне
        демона (монотонен через переподключения: счётчик UserApi при
        новом клиенте начинается с 1 — курсор потребителя остановился
        бы); item копируется (очередь сохраняет свой update_id).
        notify_all — ждущий поток соединения просыпается немедленно
        (long-pull, латентность миллисекунды)."""
        ue = self._user_events
        with ue.events_cond:
            ue.user_seq += 1
            ev = dict(item)
            ev['update_id'] = ue.user_seq
            ue.user_ring.append(ev)
            ue.events_cond.notify_all()

    def op_user_events(self, req):
        """op_user_events: поток user-событий для REPL (п185.2) —
        кольцо после seq, long-pull. Запрос: {after? (seq), limit?
        (1..USER_EVENT_RING, по умолчанию потолок), timeout? (секунд
        серверного ожидания; потолок USER_EVENTS_MAX_WAIT)}.
        Ответ: {'events': [...], 'count', 'discrepancy', 'epoch'} —
        события после seq (хронологически); timeout>0 — ожидание на
        Condition (notify хендлера будит немедленно); epoch — время
        старта процесса демона (п210: смена эпохи у потребителя =
        перезапуск демона, кольцо новое — курсор сбрасывается в ноль).
        Отставший потребитель
        (after старше самого старого в полном кольце) — что есть +
        метка расхождения (конвенция tail). Клиент не подключён —
        CommandError."""
        if self._route_user_api() is None:
            raise CommandError('user_events: user-клиент не подключён '
                               '(agent status → user_login)')
        after = _int_param(req.get('after'), 0)
        limit = max(1, min(_int_param(req.get('limit'), USER_EVENT_RING),
                           USER_EVENT_RING))
        timeout = min(max(_float_param(req.get('timeout'), 0.0), 0.0),
                      USER_EVENTS_MAX_WAIT)
        events, discrepancy = self._user_events_wait(after, timeout)
        events = events[-limit:]
        # Эпоха процесса (п210): потребитель по её смене определяет
        # перезапуск демона (кольцо новое — курсор в ноль)
        return {'events': events, 'count': len(events),
                'discrepancy': discrepancy,
                'epoch': self._boot_epoch}

    def _user_events_wait(self, after, timeout):
        """Долгий pull: ожидание событий после seq на Condition —
        notify хендлера (_user_event_tap) будит ждущий поток соединения
        немедленно; timeout — предел ожидания (0 — без ожидания).
        Возврат: (события после seq, метка расхождения — after старше
        самого старого в полном кольце)."""
        ue = self._user_events
        cond = ue.events_cond
        deadline = time.monotonic() + timeout
        with cond:
            while True:
                events = [e for e in ue.user_ring
                          if e['update_id'] > after]
                if events or timeout <= 0 or time.monotonic() >= deadline:
                    break
                cond.wait(max(0.05, deadline - time.monotonic()))
            ring = ue.user_ring
            oldest = ring[0]['update_id'] if ring else 0
            discrepancy = (bool(ring) and len(ring) >= USER_EVENT_RING
                           and 0 < after < oldest)
            return events, discrepancy

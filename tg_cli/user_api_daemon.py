"""DaemonUserApi — тонкий клиент демона (п185.1, решение 1).

User-зона passthrough: вызов публичного метода UserApi → op
user_call демона → тот же код UserApi на стороне демона (унификация
функционала — один код на обоих путях: экземпляр демона при живом
демоне, экземпляр REPL при фолбэке на локальный UserApi).

Контракт __getattr__: whitelist USER_API_PASSTHROUGH — форвардинг;
всё остальное — AttributeError (hasattr-стражи команд сохраняются:
read_notify, get_user_profile_photos — False, как до п185).
Вне whitelist: жизненный цикл (connect/close/is_authorized —
семантика прокси; login — локальный auth-флоу), internals демона
(resolve_forward, drain_queue), n/a для user-зоны (set_my_commands).
Поток событий (get_updates, п185.2) — прокси-метод (НЕ user_call:
дренаж потребляет очередь демона, кольцо — вторая копия): op
user_events с серверным long-pull.

Ошибки: отказ демона (ok:false) / обрыв соединения → UserApiError
с текстом демона (REPL ловит TelegramError); демон не слушает порт
(умер/остановлен) → DaemonLostError (подкласс UserApiError): REPL
прозрачно переключается на локальный UserApi — user.session
освобождается после смерти демона (п185.4, решение 1).
"""

from pathlib import Path

from .commands_common import CommandError
from .user_api import UserApiError

# Таймауты per-call (сек): дефолт + долгие методы. Аудит (п185.3):
# дефолт 150 ≥ потолок внутренних ожиданий UserApi демона (flood-
# пауза send_* — flood_wait_cap 120; download_media — timeout*4 =
# 120) + запас 30: отправка с flood-паузой не обрывается
# клиентским таймаутом (сообщение УЖЕ уходит — ошибка была бы
# ложной). export_history — полная история с серверов (внутренний
# 120 + flood-повтор); серверный socket settimeout(30) — PER-I/O-
# операцию (чистое выполнение op его не потребляет — не менять).
_TIMEOUT_DEFAULT = 150.0
_TIMEOUTS = {'export_history': 180.0}

# Методы с кортежным результатом (path, info): JSON сериализует
# кортеж как массив — прокси восстанавливает кортеж (конвенция
# сериализации укреплена п185.3: демон приводит результат к JSON
# (Path → str, datetime → isoformat), клиент — _TUPLE_RESULTS)
_TUPLE_RESULTS = frozenset({'download_message', 'download_file'})

# Методы записи на диск: dest_dir — путь на ФС (п185.3): относительный
# резолвится на стороне КЛИЕНТА (cwd REPL) — иначе его резолвил бы
# cwd демона (файл не там; дефолт filemsg '.' — cwd REPL). Индекс
# позиционного dest_dir в сигнатуре UserApi.
_DOWNLOAD_DEST_IDX = {'download_message': 2, 'download_file': 1}


def _abs_dest(method, args, kwargs):
    """Относительный dest_dir → абсолютный (на стороне клиента, cwd
    REPL — п185.3): демон резолвил бы относительный путь против СВОЕГО
    cwd (файл не там); фолбэк резолвит против своего cwd (= REPL) —
    тот же результат (унификация обоих путей). Абсолютный — как есть
    (разделители не трогает); не-строка/None — как есть (демон сам
    переводит в ошибку)."""
    idx = _DOWNLOAD_DEST_IDX.get(method)
    if idx is None:
        return args, kwargs
    if len(args) > idx and isinstance(args[idx], (str, Path)):
        path = Path(str(args[idx]))
        if not path.is_absolute():
            args = list(args)
            args[idx] = str(path.resolve())
    elif ('dest_dir' in kwargs
          and isinstance(kwargs['dest_dir'], (str, Path))):
        path = Path(str(kwargs['dest_dir']))
        if not path.is_absolute():
            kwargs = dict(kwargs)
            kwargs['dest_dir'] = str(path.resolve())
    return args, kwargs

# Поток событий (п185.2): клиентский таймаут вызова user_events —
# серверное ожидание + запас (socket_timeout вызывающей стороны в
# приоритете; без него — ожидание + запас; timeout=0 — быстрый вызов)
_EVENTS_POLL_TIMEOUT = 5.0
_EVENTS_MARGIN = 3.0

# Публичный интерфейс UserApi — whitelist passthrough (п185.1;
# страж: whitelist ⊆ публичные методы — tests/test_user_api_daemon.py).
# п185.3: fetch_message ВНЕ — результат bytes (JSON не сериализуется);
# потребитель REPL отсутствует (vision харнеса читает на стороне
# демона — agentd_harness_turn).
USER_API_PASSTHROUGH = frozenset({
    'get_me', 'get_me_quiet',
    'get_chat', 'get_chat_about', 'get_chat_member_count',
    'list_chat_members', 'get_dialogs', 'get_contacts',
    'send_message', 'send_chat_action',
    'edit_message_text', 'edit_message_caption', 'delete_message',
    'set_message_reaction', 'forward_message', 'copy_message',
    'pin_chat_message', 'unpin_chat_message', 'leave_chat',
    'send_photo', 'send_document', 'send_voice', 'send_sticker',
    'send_video', 'send_audio', 'send_animation', 'send_video_note',
    'download_message', 'download_file',
    'send_poll', 'poll_results', 'export_history',
    'schedule_message',
})


class DaemonLostError(UserApiError):
    """Демон не слушает порт (умер/остановлен) в сессии REPL:
    прозрачный переключ на локальный UserApi (п185.4, решение 1) —
    user.session освобождается после смерти демона (инвариант
    владения §9.1). Отличается от UserApiError: отказ демона
    (ok:false) означает, что демон ЖИВ — это обычная ошибка вызова,
    фолбэк не нужен. Обрыв соединения посередине вызова (демон убит
    во время op) — обычная UserApiError: следующий вызов получит
    отказ порта → DaemonLostError."""


class DaemonUserApi:
    """Тонкий клиент демона: интерфейс UserApi → op user_call (п185.1).

    Создаётся маршрутизацией Context._make_user_api, когда демон жив
    и user-клиент подключён (_daemon_user_connected); иначе —
    локальный UserApi (автономность п182). Сокет-клиент — на вызов
    (agentd.client_call: одно соединение на запрос); состояние
    REPL-сессии не держит.
    """

    # Маркер маршрутизации через демона (п185.4): баннер chatting —
    # третья ветка (отметки «прочитано» ring-событий демона, а не
    # read_notify-колбэк локального UserApi)
    via_daemon = True

    def __init__(self, config, timeout=_TIMEOUT_DEFAULT):
        """Init: конфиг демона (порт/auth/throttle) + дефолт-таймаут."""
        self._config = config
        self._timeout = timeout
        # Эпоха кольца демона (п210): пишется из ответа op user_events
        # (get_updates) — потребитель REPL (_bot_events_get) читает её
        # для валидности курсора через перезапуск демона; None — ещё
        # не читалось / в ответе эпохи нет
        self.last_events_epoch = None
        # policy-поля — прямыми (как в UserApi): чтение безопасно,
        # запись локальна — политика throttle у демона (тот же конфиг)
        tmin, tmax = getattr(config, 'throttle', (0.0, 0.0))
        self.throttle_min, self.throttle_max = tmin, tmax
        self.flood_wait_cap = 120.0

    # --- жизненный цикл (семантика прокси) -------------------------------
    def connect(self):
        """Жизненный цикл: маршрутизация — при подключённом
        user-клиенте демона; REPL user.session не открывает."""

    def close(self):
        """Жизненный цикл: клиентом управляет демон — no-op."""

    def is_authorized(self):
        """Состояние user-клиента демона: маршрутизация — только
        при connected (п185.1)."""
        return True

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, allowed_updates=None):
        """Поток user-событий через демона (п185.2): op user_events —
        кольцо после seq (long-pull). Сигнатура — UserApi (унификация:
        та же форма вызова на обоих путях). offset → after (seq
        кольца); timeout — серверное ожидание (потолок демона —
        USER_EVENTS_MAX_WAIT); socket_timeout → клиентский таймаут
        (ожидание + запас). allowed_updates игнорируется (кольцо
        отдаёт все события). Эпоха ответа пишется в
        last_events_epoch (п210 — валидность курсора через
        перезапуск демона; читатель — _bot_events_get). Ошибки —
        UserApiError (текст демона), демон не слушает порт —
        DaemonLostError (фолбэк, п185.4)."""
        from . import agentd
        wait = float(timeout or 0)
        params = {'after': int(offset) if offset else 0,
                  'limit': int(limit or 100), 'timeout': wait}
        if socket_timeout:
            call_timeout = float(socket_timeout)
        elif wait:
            call_timeout = wait + _EVENTS_MARGIN
        else:
            call_timeout = _EVENTS_POLL_TIMEOUT
        try:
            resp = agentd.client_call(self._config, 'user_events', params,
                                      timeout=call_timeout)
        except agentd.SessionNotRunning as e:
            # порт отказал — демон умер/остановлен: фолбэк (п185.4)
            raise DaemonLostError(f'демон не запущен: {e}') from None
        except CommandError as e:
            raise UserApiError(str(e)) from None
        # Эпоха кольца (п210): _bot_events_get передаёт её потребителю
        # (смена эпохи = перезапуск демона, курсор потребителя устарел)
        self.last_events_epoch = resp.get('epoch')
        return resp.get('events') or []

    # --- форвардинг -------------------------------------------------------
    def __getattr__(self, name):
        """__getattr__ — только для ненайденных атрибутов. Whitelist —
        форвардинг через user_call; остальное — AttributeError
        (контракт hasattr: read_notify и прочие — False)."""
        if name.startswith('_') or name not in USER_API_PASSTHROUGH:
            raise AttributeError(
                f"{type(self).__name__}: '{name}' недоступен "
                '(whitelist passthrough)')

        def call(*args, **kwargs):
            """call: форвардинг метода в демон (user_call)."""
            return self._rpc(name, args, kwargs)

        call.__name__ = name
        return call

    def _rpc(self, method, args, kwargs):
        """Один user_call в демон: ошибки → UserApiError (REPL ловит
        TelegramError); кортежные результаты восстанавливаются.
        Ленивый импорт agentd: agentd_proto → фасад commands
        (цикл импортов на старте)."""
        from . import agentd
        args, kwargs = _abs_dest(method, args, kwargs)
        params = {'method': method, 'args': list(args),
                  'kwargs': dict(kwargs)}
        timeout = _TIMEOUTS.get(method, self._timeout)
        try:
            resp = agentd.client_call(self._config, 'user_call', params,
                                      timeout=timeout)
        except agentd.SessionNotRunning as e:
            # порт отказал — демон умер/остановлен: фолбэк (п185.4)
            raise DaemonLostError(f'демон не запущен: {e}') from None
        except CommandError as e:
            # демон отказал (ok:false) или соединение разорвано —
            # с текстом демона (демон жив: фолбэк не нужен)
            raise UserApiError(str(e)) from None
        result = resp.get('result')
        if method in _TUPLE_RESULTS and isinstance(result, list):
            return tuple(result)
        return result

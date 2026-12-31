"""Транспорт сокета демона: TCP loopback + JSON-протокол (п82.1,
вынесено из agentd.py 2026-12-21).

Адрес и auth — в конфиге (точки встречи нет): сервер
(server_socket) и клиент (client_call/connect); живость — по факту
подключения. Гонка перезапуска (инцидент 2026-12-19): повторы bind
с connect-пробой (BIND_RETRY_*). Реэкспорт из agentd.py сохранён.
"""

import json
import socket
import time

from .commands import CommandError


# Потолок одной JSON-строки протокола (export — большая выгрузка)
MAX_LINE = 64 * 1024 * 1024


# ---- транспорт сокета (TCP loopback; адрес и auth — в конфиге) --------------

class SessionNotRunning(CommandError):
    """Агент-сессия не запущена: сокет отказал (порт никем не занят)."""


# Гонка перезапуска демона (инцидент 2026-12-19): wait_port_free видит
# отказ соединения (старый демон мёртв), но на порту ещё висят TIME_WAIT
# сокеты от его прошлых ответов — демон закрывает соединение после
# ответа (активная сторона закрытия со стороны демона → TIME_WAIT на
# порту). Windows отказывает bind (WSAEADDRINUSE), пока TIME_WAIT не
# истечёт (на этой машине подтверждено ≥1 мин) — замена после restart
# умирала на bind тихо (её stdio — /dev/null). Бюджет и шаг повторов
# bind; на повторах — SO_REUSEADDR (Windows даёт забиндиться поверх
# TIME_WAIT сразу; от угона порта у живого слушателя страхует
# connect-проба: слушатель есть — отказ сразу, прежняя семантика).
BIND_RETRY_SEC = 60.0
BIND_RETRY_STEP = 1.0


def _port_listening(port, timeout=1.0):
    """Есть ли на порту живой слушатель (connect-проба).

    TIME_WAIT на connect не отвечает — отказ означает, что порт свободен
    для bind (остался только TIME_WAIT); успех — живой слушатель (старый
    демон / сессия этого конфига): повторять bind бессмысленно,
    отказываем сразу. Странная ошибка (фаервол роняет SYN — connect
    висит до таймаута) — False: пусть bind сам решает (как у
    wait_port_free)."""
    try:
        conn = socket.create_connection(('127.0.0.1', port), timeout)
    except OSError:
        return False
    conn.close()
    return True


def server_socket(config, bind_retry=BIND_RETRY_SEC):
    """Слушающий сокет демона: TCP 127.0.0.1:agent_port (конфиг).

    Только loopback — внешних подключений нет; каждый запрос несёт
    auth-токен из конфига. Порт занят — CommandError (сессия этого
    конфига уже работает или порт держит другая программа).

    Повторы bind (гонка перезапуска, инцидент 2026-12-19): bind не
    прошёл — connect-проба: живой слушатель есть → «порт занят» сразу
    (прежняя семантика); слушателя нет (отказ — остаток только
    TIME_WAIT) → повторяем bind до дедлайна bind_retry секунд (шаг
    BIND_RETRY_STEP), повторы — с SO_REUSEADDR. Конечная ошибка —
    прежняя."""
    err = (f'порт {config.agent_port} занят — сессия уже запущена '
           '(проверь: agent status) либо порт держит другая программа '
           '(смени agent_port в конфиге)')
    deadline = time.time() + bind_retry
    reuse = False
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if reuse:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(('127.0.0.1', config.agent_port))
            break
        except OSError:
            sock.close()
            if _port_listening(config.agent_port):
                raise CommandError(err) from None
            if time.time() >= deadline:
                raise CommandError(err) from None
            reuse = True
            time.sleep(BIND_RETRY_STEP)
    sock.listen(8)
    return sock


def connect(config, timeout=10.0):
    """Подключение клиента к сокету демона (TCP loopback, порт из конфига)."""
    return socket.create_connection(('127.0.0.1', config.agent_port),
                                    timeout)


def _send_line(sock, obj):
    """Одна JSON-строка протокола (запрос или ответ)."""
    sock.sendall((json.dumps(obj, ensure_ascii=False) + '\n').encode('utf-8'))


def _recv_line(sock):
    """Прочитать одну JSON-строку (до '\\n'; потолок — MAX_LINE).

    Обрыв соединения (демон останавливается/падает) — CommandError с
    понятным сообщением, а не traceback.
    """
    buf = b''
    try:
        while not buf.endswith(b'\n'):
            chunk = sock.recv(65536)
            if not chunk:
                raise CommandError('демон закрыл соединение')
            buf += chunk
            if len(buf) > MAX_LINE:
                raise CommandError('ответ демона слишком большой')
    except OSError as e:
        raise CommandError(f'соединение с демоном разорвано ({e})') from None
    try:
        return json.loads(buf.decode('utf-8'))
    except ValueError:
        raise CommandError('демон вернул не JSON') from None


def client_call(config, op, params=None, timeout=15.0):
    """Запрос к демону через сокет → словарь ответа.

    Живость — по факту подключения (точки встречи нет): порт отказал —
    SessionNotRunning; демон не отвечает (таймаут) — CommandError.
    Отказ демона (ok:false) — CommandError с его сообщением (rc=1 на
    стороне CLI).
    """
    try:
        sock = connect(config, timeout)
    except ConnectionRefusedError:
        raise SessionNotRunning(
            'агент-сессия не запущена — запусти agent serve --detach'
        ) from None
    except OSError as e:
        raise CommandError(
            f'демон не отвечает на 127.0.0.1:{config.agent_port} ({e}) — '
            'проверь: agent status') from None
    try:
        sock.settimeout(timeout)
        req = dict(params or {})
        req.update({'op': op, 'auth': config.agent_auth})
        try:
            _send_line(sock, req)
        except OSError as e:
            # демон мог остановиться между connect и отправкой
            raise CommandError(
                f'соединение с демоном разорвано ({e})') from None
        resp = _recv_line(sock)
        if not isinstance(resp, dict):
            raise CommandError('демон вернул не JSON-объект')
        if not resp.get('ok', True):
            # Демон отказал (ошибка операции) — пробрасываем как
            # ошибку команды (rc=1), конверт клиента останется чистым
            raise CommandError(str(resp.get('error') or 'ошибка демона'))
        return resp
    finally:
        sock.close()

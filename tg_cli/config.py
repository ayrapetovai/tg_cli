"""Конфигурация tg-cli: токен, чат по умолчанию, offset поллинга, знакомые чаты.

Файл: ~/.tg_cli/config.json (путь можно переопределить --config).
Приоритет токена: --token (CLI) > переменная окружения TELEGRAM_BOT_TOKEN > файл.
"""

import json
import os
import secrets
from pathlib import Path

from . import security

DEFAULT_PATH = Path.home() / '.tg_cli' / 'config.json'
ENV_TOKEN = 'TELEGRAM_BOT_TOKEN'

# Текст prompt-сообщения, которым демон будит сессию OpenCode после
# жёсткого прерывания стоп-словом: агент сам возвращается в цикл
# ожидания чата (решение владельца, 2026-12-17: «вошла после
# остановки рассуждений»). Пустая строка в конфиге — возбуждение
# выключено (работает только флаг в квитанции poll/wait).
DEFAULT_RESUME_PROMPT = (
    'Система: стоп-слово админа сработало — размышление прервано. '
    'Вернись в цикл ожидания чата: проверь входящие (agent poll/wait), '
    'при необходимости ответь; если входящих нет — коротко подтверди '
    'админу, что прерывание выполнено, и снова жди сообщений.')


def mask_token(token):
    """Маскировка токена для безопасного показа (status)."""
    if not token:
        return '(не задан)'
    if len(token) <= 12:
        return token[:3] + '…'
    return token[:6] + '…' + token[-4:]


class Config:
    def __init__(self, path=None):
        self.path = Path(path) if path else DEFAULT_PATH
        self.data = {
            'token': None,          # токен бота
            'default_chat': None,   # chat_id по умолчанию
            'last_offset': 0,       # offset для getUpdates (watch)
            'chats': {},            # {chat_id: название} — знакомые чаты
            'files': {},            # {file_id: подсказка} — знакомые файлы
            'backend': 'bot',       # 'bot' | 'user' — активный бэкенд
            'user_api_id': None,    # api_id приложения (my.telegram.org)
            'user_api_hash': None,  # api_hash приложения
            'user_phone': None,     # телефон для user-режима
            'user_throttle_min': 0,  # анти-flood: мин. пауза между отправками, сек
            'user_throttle_max': 0,  # анти-flood: макс. пауза (0 — выключено)
            'msg_colors': True,      # текст сообщений: собеседник зелёный,
                                     # своё красным (команда colors)
            'tts_voice': None,       # голос Piper для синтеза речи (tts setup)
            # Лимиты историй (≤0 — соответствующий лимит выключен):
            'history_max_mb': 100,        # история REPL (chatting), МБ
            'history_max_messages': 10000,  # ... сообщений
            'inbox_max_mb': 100,          # inbox агент-сессии, МБ
            'inbox_max_messages': 10000,  # ... сообщений
            'agent_allow': None,       # белый список агент-сессии: ID
                                       # чатов/авторов (список)
            'agent_port': 8765,        # порт сокета агент-демона
                                       # (TCP 127.0.0.1, loopback)
            'agent_auth': None,        # auth-токен сокета агент-демона
                                       # (генерится при первом запуске
                                       # agent serve и сохраняется)
            'agent_interrupt_words': ['/стоп', '/stop'],
                                       # слова остановки агент-сессии:
                                       # сообщение админа (новое или правка),
                                       # текст которого начинается с одного
                                       # из них (регистр не важен) — поднимает
                                       # флаг прерывания; пустой список —
                                       # выключено
            'opencode_session_id': None,  # сессия OpenCode для жёсткого
                                          # прерывания (через opencode api
                                          # CLI; None — только флаг)
            'stop_harness': None,      # имя харнеса для жёсткого
                                       # прерывания ('opencode';
                                       # пусто/не задано — только флаг
                                       # прерывания, без жёсткого вызова)
            'opencode_resume_prompt': None,  # текст prompt-сообщения для
                                             # возбуждения сессии после
                                             # прерывания (None — дефолт
                                             # DEFAULT_RESUME_PROMPT;
                                             # пустая строка — выключено)
            'admins': None,            # администраторы: ID пользователей,
                                       # ЧЬИ КОМАНДЫ можно исполнять на
                                       # компьютере (список; остальным —
                                       # только ответ в переписке)
            'hack_ban_threshold': 3,   # попыток промпт-хака до бана:
                                       # бан при ПРЕВЫШЕНИИ порога
                                       # (count > порог); ≤0 — бан выключен
            'ban_log_messages': 10,    # последних сообщений автора писать
                                       # в лог при бане (client.log);
                                       # ≤0 — без сообщений (только события)
            'log_max_mb': 5,           # общий лог client.log: ротация
                                       # по размеру (МБ на файл)
            'log_backups': 3,          # сколько ротационных файлов держать
            'send_md': True,           # отправка с markdown-разметкой по
                                       # умолчанию (конвертация в HTML);
                                       # false — текст «как есть»
        }
        self.load()

    # ---- чтение/запись ----------------------------------------------------
    def load(self):
        try:
            # utf-8-sig: терпим BOM (файл мог быть сохранён Блокнотом/PowerShell)
            with open(self.path, encoding='utf-8-sig') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self.data.update(
                    {k: v for k, v in loaded.items() if k in self.data})
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError):
            pass  # битый конфиг не должен ронять клиент

    def save(self):
        # каталог конфига создаём сразу приватным; файл (токен!) — 0600
        security.create_private_dir(self.path.parent)
        tmp = self.path.with_name(self.path.name + '.tmp')
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        security.harden_file(tmp)
        tmp.replace(self.path)
        security.harden_file(self.path)

    # ---- токен --------------------------------------------------------------
    @property
    def token(self):
        return os.environ.get(ENV_TOKEN) or self.data.get('token')

    @property
    def token_source(self):
        if os.environ.get(ENV_TOKEN):
            return f'env {ENV_TOKEN}'
        if self.data.get('token'):
            return 'config'
        return None

    def set_token(self, token):
        self.data['token'] = token
        self.save()

    def clear_token(self):
        self.data['token'] = None
        self.save()

    # ---- бэкенд и user-режим -------------------------------------------------
    @property
    def backend(self):
        return self.data.get('backend') or 'bot'

    def set_backend(self, backend):
        self.data['backend'] = backend
        self.save()

    @property
    def user_api_id(self):
        return self.data.get('user_api_id')

    @property
    def user_api_hash(self):
        return self.data.get('user_api_hash')

    def set_user_api(self, api_id, api_hash):
        self.data['user_api_id'] = api_id
        self.data['user_api_hash'] = api_hash
        self.save()

    @property
    def user_phone(self):
        return self.data.get('user_phone')

    def set_user_phone(self, phone):
        self.data['user_phone'] = phone
        self.save()

    @property
    def throttle(self):
        """(min, max) анти-flood паузы в секундах; max=0 — выключено."""
        return (float(self.data.get('user_throttle_min') or 0),
                float(self.data.get('user_throttle_max') or 0))

    def set_throttle(self, min_sec, max_sec):
        """Анти-flood пауза между отправками (сек; 0 — выключить)."""
        lo = max(0.0, float(min_sec))
        hi = max(lo, float(max_sec))
        self.data['user_throttle_min'] = lo
        self.data['user_throttle_max'] = hi
        self.save()

    # ---- лимиты историй -------------------------------------------------------
    @staticmethod
    def _limit(data, key, default):
        """Целое значение лимита; мусорное/отрицательное — default."""
        try:
            v = int(data.get(key, default))
        except (TypeError, ValueError):
            return default
        return v if v > 0 else 0

    @property
    def history_max_messages(self):
        """Лимит сообщений истории REPL (chatting); 0 — без лимита."""
        return self._limit(self.data, 'history_max_messages', 10000)

    @property
    def history_max_mb(self):
        """Лимит мегабайт истории REPL (chatting); 0 — без лимита."""
        try:
            v = float(self.data.get('history_max_mb', 100))
        except (TypeError, ValueError):
            return 100.0
        return v if v > 0 else 0.0

    @property
    def inbox_max_messages(self):
        """Лимит сообщений inbox агент-сессии; 0 — без лимита."""
        return self._limit(self.data, 'inbox_max_messages', 10000)

    @property
    def inbox_max_mb(self):
        """Лимит мегабайт inbox агент-сессии; 0 — без лимита."""
        try:
            v = float(self.data.get('inbox_max_mb', 100))
        except (TypeError, ValueError):
            return 100.0
        return v if v > 0 else 0.0

    # ---- белый список агент-сессии -------------------------------------------
    @property
    def agent_allow(self):
        """Белый список агент-сессии: ID чатов/авторов (строки);
        None — не задан (ключ отсутствует, пуст или не список)."""
        v = self.data.get('agent_allow')
        if not isinstance(v, list):
            return None
        out = []
        for x in v:
            s = str(x).strip()
            if s and s not in out:
                out.append(s)
        return out or None

    # ---- сокет агент-демона --------------------------------------------------
    @property
    def agent_port(self):
        """Порт сокета агент-демона (TCP 127.0.0.1); мусор — дефолт 8765."""
        try:
            v = int(self.data.get('agent_port', 8765))
        except (TypeError, ValueError):
            return 8765
        return v if 1 <= v <= 65535 else 8765

    @property
    def agent_auth(self):
        """Auth-токен сокета агент-демона (строка; None — не задан)."""
        v = self.data.get('agent_auth')
        s = str(v).strip() if v else ''
        return s or None

    def ensure_agent_auth(self):
        """Гарантировать auth-токен: нет — сгенерировать и сохранить в конфиг.

        Вызывается на старте agent serve (родителем до spawn); клиенты
        читают тот же токен из того же конфига — отдельной точки
        встречи не нужно (решение владельца, 2026-12-17).
        """
        if not self.agent_auth:
            self.data['agent_auth'] = secrets.token_hex(16)
            self.save()
        return self.agent_auth

    # ---- прерывание агент-сессии ---------------------------------------------
    @property
    def agent_interrupt_words(self):
        """Слова остановки агент-сессии: список строк в нижнем регистре.

        Ключа нет — дефолт ['/стоп', '/stop']; пустой список — выключено;
        мусор (не список) — дефолт. Нормализация как у admins/agent_allow.
        """
        v = self.data.get('agent_interrupt_words', ['/стоп', '/stop'])
        if not isinstance(v, list):
            return ['/стоп', '/stop']
        out = []
        for x in v:
            s = str(x).strip().lower()
            if s and s not in out:
                out.append(s)
        return out

    @property
    def stop_harness(self):
        """Имя харнеса для жёсткого прерывания ('opencode'); None —
        не задано (работает только флаг прерывания)."""
        v = self.data.get('stop_harness')
        s = str(v).strip() if v else ''
        return s or None

    @property
    def opencode_session_id(self):
        """Сессия OpenCode для жёсткого прерывания (строка;
        None — не задана, работает только флажок)."""
        v = self.data.get('opencode_session_id')
        s = str(v).strip() if v else ''
        return s or None

    @property
    def opencode_resume_prompt(self):
        """Текст prompt-сообщения для возбуждения сессии после прерывания.

        Ключа нет (None) — дефолт DEFAULT_RESUME_PROMPT; пустая строка —
        возбуждение выключено; мусор (не строка) — дефолт.
        """
        v = self.data.get('opencode_resume_prompt')
        if v is None:
            return DEFAULT_RESUME_PROMPT
        if not isinstance(v, str):
            return DEFAULT_RESUME_PROMPT
        return v.strip()

    # ---- список администраторов ---------------------------------------------
    @property
    def admins(self):
        """ID администраторов (строки); None — не задан (ключ отсутствует,
        пуст или не список). Формат как у agent_allow: числа/строки —
        нормализуются в строки, дубликаты убираются."""
        v = self.data.get('admins')
        if not isinstance(v, list):
            return None
        out = []
        for x in v:
            s = str(x).strip()
            if s and s not in out:
                out.append(s)
        return out or None

    # ---- порог бана за промпт-хаки -------------------------------------------
    @property
    def hack_ban_threshold(self):
        """Лимит попыток промпт-хака: бан при ПРЕВЫШЕНИИ (count > порог).
        None — бан выключен (≤0 в конфиге или мусор)."""
        try:
            v = int(self.data.get('hack_ban_threshold', 3))
        except (TypeError, ValueError):
            return 3
        return v if v > 0 else None

    @property
    def ban_log_messages(self):
        """Сколько последних сообщений автора писать в лог при бане
        (client.log); 0 — без сообщений (только события)."""
        try:
            v = int(self.data.get('ban_log_messages', 10))
        except (TypeError, ValueError):
            return 10
        return v if v > 0 else 0

    @property
    def log_max_mb(self):
        """Размер одного файла лога client.log в МБ (по умолчанию 5)."""
        try:
            v = float(self.data.get('log_max_mb', 5))
        except (TypeError, ValueError):
            return 5.0
        return v if v > 0 else 5.0

    @property
    def log_backups(self):
        """Сколько ротационных файлов лога держать (по умолчанию 3)."""
        try:
            v = int(self.data.get('log_backups', 3))
        except (TypeError, ValueError):
            return 3
        return v if v >= 0 else 3

    @property
    def send_md(self):
        """Отправка с markdown по умолчанию (конвертация в HTML).
        None/мусор — дефолт True; строки 'false'/'0'/'no'/'off' — False."""
        v = self.data.get('send_md', True)
        if v is None:
            return True
        if isinstance(v, str):
            return v.strip().lower() not in ('false', '0', 'no', 'off', '')
        return bool(v)

    # ---- прочее ---------------------------------------------------------------
    @property
    def default_chat(self):
        return self.data.get('default_chat')

    def set_default_chat(self, chat_id):
        self.data['default_chat'] = chat_id
        self.save()

    @property
    def last_offset(self):
        try:
            return int(self.data.get('last_offset') or 0)
        except (TypeError, ValueError):
            return 0

    def remember_chat(self, chat_id, title):
        """Запомнить чат из обновления. Возвращает True, если были изменения."""
        chats = self.data.setdefault('chats', {})
        key = str(chat_id)
        if chats.get(key) != title:
            chats[key] = title
            return True
        return False

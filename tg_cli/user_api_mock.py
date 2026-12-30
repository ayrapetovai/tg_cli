"""MockUserApiCoreMixin / MockUserApiMediaMixin — идентичность,
жизненный цикл и медиа/опросы/история мока user-API.

Перенос дословно из user_api.py (п152, C0302 — размер
модуля); ре-экспорт через фасад user_api.py. MockUserApi-
MessagesMixin и MockUserApi остаются в user_api.py — тест
test_user_chat_action парсит этот файл (единственность
send_chat_action по базам в том же файле)."""
import time
from pathlib import Path

from .user_api_base import UserApiError


class MockUserApiCoreMixin:
    """Идентичность и жизненный цикл мока: is_authorized, getMe, close.

    Перенос из MockUserApi (R0904 — п150)."""

    @property
    def is_authorized(self):
        """Демо: всегда авторизован."""
        return True

    def get_me(self):
        """Демо: данные бота (фиктивный id 555000111)."""
        return {'id': 555000111, 'first_name': 'Демо',
                'last_name': 'Пользователь', 'username': 'demo_user',
                'is_bot': False}

    def get_me_quiet(self):
        """Демо: get_me_quiet — тот же get_me."""
        return self.get_me()

    def close(self):
        """close: no-op (закрывать нечего)."""


class MockUserApiMediaMixin:
    """Мок медиа, опросов, истории, меню команд, очереди апдейтов.

    Перенос из MockUserApi (R0904 — п150)."""

    def send_photo(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        """Демо: send_photo — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id}, 'photo': [{'file_id': 'demo'}],
                'caption': caption}

    def send_document(self, chat_id, source, caption=None, reply_to=None,
                      silent=False):
        """Демо: send_document — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'document': {'file_id': 'demo', 'file_name': 'demo'},
                'caption': caption}

    def send_voice(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        """Демо: send_voice — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id}, 'voice': {'file_id': 'demo'},
                'caption': caption}

    def send_sticker(self, chat_id, sticker, reply_to=None, silent=False):
        """Демо: send_sticker — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'sticker': {'file_id': 'demo', 'emoji': '😀'}}

    # п175: демо-квитанции видео/аудио/анимации/видеокружка

    def send_video(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        """Демо: send_video — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'video': {'file_id': 'demo', 'duration': 10},
                'caption': caption}

    def send_audio(self, chat_id, source, caption=None, reply_to=None,
                   silent=False):
        """Демо: send_audio — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'audio': {'file_id': 'demo', 'duration': 3},
                'caption': caption}

    def send_animation(self, chat_id, source, caption=None,
                       reply_to=None, silent=False):
        """Демо: send_animation — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'animation': {'file_id': 'demo', 'duration': 2},
                'caption': caption}

    def send_video_note(self, chat_id, source, reply_to=None,
                        silent=False):
        """Демо: send_video_note — фейковая квитанция."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'video_note': {'file_id': 'demo', 'length': 64,
                               'duration': 5}}

    def download_message(self, chat_id, message_id, dest_dir='.'):
        """Демо: download_message — демо-файл на диск."""
        dest = Path(dest_dir) / f'demo_msg_{message_id}.txt'
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text('Демо-медиа из user-режима.\n', encoding='utf-8')
        return dest, {'file_id': str(message_id),
                      'file_size': dest.stat().st_size}

    def fetch_message(self, chat_id, message_id):
        # демо-режим: байты без сети и диска (п58.1)
        """Демо: fetch_message — байты медиа без сети и диска (п58.1)."""
        return (f'DEMO-IMAGE: медиа сообщения {message_id} '
                '(user-режим, демо).').encode('utf-8')

    def send_poll(self, chat_id, question, options, poll=None,
                  extra=None):
        # демо-режим: создание опроса без сети (п180)
        """Демо: send_poll — фейковая квитанция опроса без сети (п180)."""
        return {'message_id': self._next_id(), 'date': int(time.time()),
                'chat': {'id': chat_id},
                'poll': {'question': question,
                         'options': [{'text': str(o)} for o in options]}}

    def poll_results(self, chat_id, message_id):
        # демо-режим: результаты опроса без сети (п138)
        """Демо: poll_results — результаты опроса без сети (п138)."""
        return {'question': f'Демо-опрос #{message_id}',
                'options': ['Вариант A', 'Вариант B', 'Вариант C'],
                'votes': [5, 2, 1], 'total_voters': 8,
                'closed': False, 'public_voters': False, 'quiz': False,
                'note': 'Демо: результаты условные'}

    def export_history(self, chat_id, limit=None):
        """Демо: export_history — фиктивная история чата."""
        now = int(time.time())
        demo = [
            {'message_id': 1, 'date': now - 3600, 'out': False,
             'author': 'Демо-друг', 'author_id': 333333333,
             'text': 'Первое демо-сообщение (история user-режима)',
             'media': None, 'file_name': None, 'reply_to': None},
            {'message_id': 2, 'date': now - 1800, 'out': True,
             'author': 'Демо', 'author_id': 555000111,
             'text': 'Мой ответ (демо)', 'media': None,
             'file_name': None, 'reply_to': 1},
            {'message_id': 3, 'date': now - 60, 'out': False,
             'author': 'Демо-друг', 'author_id': 333333333,
             'text': '', 'media': 'photo', 'file_name': None,
             'reply_to': None},
        ]
        return demo[:limit] if limit else demo

    def set_my_commands(self, commands):
        """set_my_commands: только Bot API — UserApiError."""
        raise UserApiError('set_my_commands доступен только в режиме '
                           'Bot API')

    def download_file(self, file_id, dest_dir='.'):
        """download_file: file_id — сущность Bot API — UserApiError."""
        raise UserApiError('file_id — сущность Bot API. В user-режиме: '
                           'filemsg <chat_id> <message_id>')

    def get_updates(self, offset=None, timeout=0, limit=100,
                    socket_timeout=None, allowed_updates=None):
        """Демо: get_updates — апдейты из очереди демо-событий."""
        self._fire_read()
        # Дренаж накопившихся апдейтов (начальные + автоответы на отправку)
        out, self._state.pending = self._state.pending, []
        return out[:limit]


class _MockUserState:
    """Счётчики и «прочтение» MockUserApi (п154 R0902); config-поля
    и read_notify — прямыми."""

    def __init__(self):
        self.message_id = 900
        self.reply_n = 0
        self.read_pending = None    # (chat_id, message_id, когда прочтут)
        self.read_delay = 2.0       # демо: «прочитано» через N секунд
        self.pending = []

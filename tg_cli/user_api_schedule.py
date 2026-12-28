"""Модуль отложенной отправки (п167; разгрузка user_api.py — C0302 и
R0904, прецедент п152): UserApi.schedule_message (штатная отложенная
отправка Telegram — messages.sendMessage schedule_date) и демо
MockUserApi.schedule_message. UserApi и MockUserApi наследуют
миксины — пути импорта потребителей (tg_cli.user_api) не меняются."""
import datetime

from .user_api_base import message_to_dict


class UserApiScheduleMixin:
    """Метод аккаунта: штатная отложенная отправка Telegram (п167)."""

    def schedule_message(self, chat_id, text, send_at, reply_to=None,
                         parse_mode=None):
        """schedule_message: штатная отложенная отправка Telegram
        (п167) — messages.sendMessage со schedule_date (Telethon
        send_message schedule=): сообщение отправляет сам Telegram в
        назначенное время; демон в срабатывании не участвует.
        send_at — unix-время строго в будущем (guards — на стороне
        вызывающего, _postponed_when); в Telethon уходит tz-aware UTC
        (наивный datetime Telethon трактует как UTC — иначе сдвиг на
        offset пояса); parse_mode — как у send_message ('HTML' →
        Telethon 'html'). FloodWait отрабатывается как на отправке."""
        entity = self._entity(chat_id)
        self._throttle()
        # tz-aware UTC (п167 live-фикс): Telethon наивный datetime
        # трактует как UTC (tl.tlobject._datetime_to_timestamp) —
        # наивный локальный дал бы сдвиг на offset пояса (живьём +3 ч)
        when = datetime.datetime.fromtimestamp(
            send_at, tz=datetime.timezone.utc)
        msg = self._tl_call(lambda: self._rt.client.send_message(
            entity, text,
            reply_to=int(reply_to) if reply_to else None,
            parse_mode={'HTML': 'html'}.get(parse_mode),
            schedule=when), retry_on_flood=True)
        return message_to_dict(msg, entity)


class MockUserApiScheduleMixin:
    """Демо: schedule_message (п167)."""

    def schedule_message(self, chat_id, text, send_at, reply_to=None,
                         parse_mode=None):
        """Демо: schedule_message — фейковая квитанция отложенной
        отправки (п167)."""
        return {'message_id': self._next_id(), 'date': int(send_at),
                'chat': {'id': chat_id, 'type': 'private',
                         'first_name': f'Чат {chat_id}'},
                'text': text}

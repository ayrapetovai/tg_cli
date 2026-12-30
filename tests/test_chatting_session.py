# -*- coding: utf-8 -*-
"""Юнит-тест п193: graceful degradation _chatting_session (вариант B).

Сценарий бага: зонд демона моргнул при построении ctx.api → REPL упал
на локальный UserApi (несоединённый, _rt.client=None) → get_me кидает
сырой AttributeError (не TelegramError) → старый узкий catch не ловил,
REPL падал. Фикс: get_chat/get_me — best effort; НЕОЖИДАННАЯ ошибка →
деградация (title=''/my_id=None) + ui.warn; ОЖИДАемый TelegramError —
тихо (как прежде).
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_chatting_ux
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.api import TelegramError
from tg_cli.commands_chatting import _chatting_session
from tg_cli.commands_common import CommandError
from tg_cli.user_api_base import UserApiError


class _Ui:
    """UI-стаб: журнал warn-строк."""

    def __init__(self):
        self.warns = []

    def warn(self, t):
        self.warns.append(str(t))


def _mk_ctx(api, owner_id=42):
    return SimpleNamespace(
        config=SimpleNamespace(owner_id=owner_id),
        api=api,
    )


class _ApiBroken:
    """api-стаб: get_chat/get_me бросают заданное исключение."""

    def __init__(self, chat_exc=None, me_exc=None,
                 title='Чат', my_id=7):
        self._chat_exc = chat_exc
        self._me_exc = me_exc
        self._title = title
        self._my_id = my_id

    def get_chat(self, _chat):
        if self._chat_exc is not None:
            raise self._chat_exc
        return {'title': self._title}

    def get_me(self):
        if self._me_exc is not None:
            raise self._me_exc
        return {'id': self._my_id}


def test_session_degrades_on_unexpected_error():
    """Сырой AttributeError (несоединённый клиент): сессия живёт,
    title=''/my_id=None, ui.warn — без падения REPL."""
    ui = _Ui()
    api = _ApiBroken(chat_exc=AttributeError("'NoneType' object has "
                                             "no attribute 'get_me'"),
                     me_exc=AttributeError('boom'))
    ctx = _mk_ctx(api)
    chat, title, my_id = _chatting_session(ctx, ['123'], ui)
    assert chat == '123'
    assert title == ''
    assert my_id is None
    assert len(ui.warns) == 1
    assert 'chatting' in ui.warns[0]


def test_session_degrades_when_only_get_me_broken():
    """get_chat жив, get_me падает сырой ошибкой: title есть, my_id=None,
    warn один."""
    ui = _Ui()
    api = _ApiBroken(me_exc=AttributeError('boom'))
    ctx = _mk_ctx(api)
    chat, title, my_id = _chatting_session(ctx, [], ui)
    assert chat == '42'  # фолбэк owner_id
    assert title == 'Чат'
    assert my_id is None
    assert len(ui.warns) == 1


def test_session_silent_on_expected_error():
    """Ожидаемый TelegramError (демон отказал): тихо, без warn — как
    прежде."""
    ui = _Ui()
    api = _ApiBroken(chat_exc=UserApiError('нет прав'),
                     me_exc=TelegramError('таймаут'))
    ctx = _mk_ctx(api)
    chat, title, my_id = _chatting_session(ctx, ['123'], ui)
    assert chat == '123'
    assert title == ''
    assert my_id is None
    assert not ui.warns


def test_session_normal_path():
    """Оба вызова живы: title/my_id как прежде, warn нет."""
    ui = _Ui()
    ctx = _mk_ctx(_ApiBroken())
    chat, title, my_id = _chatting_session(ctx, ['9'], ui)
    assert (chat, title, my_id) == ('9', 'Чат', 7)
    assert not ui.warns


def test_session_requires_chat_arg():
    """Без аргумента и без owner_id — CommandError (как прежде)."""
    ui = _Ui()
    ctx = _mk_ctx(_ApiBroken(), owner_id=None)
    try:
        _chatting_session(ctx, [], ui)
    except CommandError:
        pass
    else:
        raise AssertionError('ожидался CommandError')


if __name__ == '__main__':
    test_session_degrades_on_unexpected_error()
    test_session_degrades_when_only_get_me_broken()
    test_session_silent_on_expected_error()
    test_session_normal_path()
    test_session_requires_chat_arg()
    print('test_chatting_session: OK')

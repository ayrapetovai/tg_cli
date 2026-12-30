# -*- coding: utf-8 -*-
"""Юнит-тесты UserApi.send_chat_action после слияния дублей (п55.1,
2026-12-22, v1.48.191).

Контекст: в UserApi было два определения send_chat_action — полная
версия (_throttle, action='cancel', retry_on_flood) и побеждающая
(карта действий upload_*/record_* — но ВСЕ имена карты были
functions.messages.*, которых в Telethon не существует: AttributeError
на каждом вызове с v1.8.5). После слияния — один метод: throttle +
cancel + retry + карта с реальными именами types.SendMessage*Action
(сверены с установленным Telethon). Дубли удалены также в api.py
(TelegramApi) и MockUserApi.

Проверяет (стабы, без сети и Telethon-клиента):
  * AST: send_chat_action единственно в UserApi / MockUserApi /
    TelegramApi (п150: метод переехал в мантию того же модуля —
    единственность считается по классу и его базам из этого файла);
  * все CHAT_ACTIONS CLI + 'cancel' доходят до SetTypingRequest с
    верным классом действия и сущностью;
  * неизвестное действие — откат на 'typing';
  * _throttle и retry_on_flood=True на месте (побеждающая версия
    их теряла);
  * Telethon: все имена классов карты реально существуют в tl.types
    (пакет отсутствует — проверка с пометкой, конвенция п77).

Запуск: python tests/test_user_chat_action.py (cwd не важен).
"""
import ast
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import user_api_messages
from tg_cli.commands import CHAT_ACTIONS
from tg_cli.user_api import UserApi

# Действие -> имя класса Telethon (фиксация карты; сверено с
# Telethon 1.46: все классы действий SetTypingRequest — в tl.types)
EXPECTED = {
    'typing': 'SendMessageTypingAction',
    'cancel': 'SendMessageCancelAction',
    'upload_photo': 'SendMessageUploadPhotoAction',
    'record_video': 'SendMessageRecordVideoAction',
    'upload_video': 'SendMessageUploadVideoAction',
    'record_voice': 'SendMessageRecordAudioAction',
    'upload_voice': 'SendMessageUploadAudioAction',
    'upload_document': 'SendMessageUploadDocumentAction',
    'choose_sticker': 'SendMessageChooseStickerAction',
    'find_location': 'SendMessageGeoLocationAction',
    'record_video_note': 'SendMessageRecordRoundAction',
    'upload_video_note': 'SendMessageUploadRoundAction',
}

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


HERE = Path(__file__).resolve().parents[1]


# 1. AST: единственное определение в цепочке класса (п150; п194 —
# цепочка обходится по модулям user_api*: миксины вынесены в
# подмодули (UserApiMessagesMixin — user_api_messages.py), инвариант
# «единственно в цепочке» сохранён; ре-экспорты — ImportFrom, не
# ClassDef, имён классов не дублируют)
def _class_index(files):
    """Имя класса -> AST-узел по списку файлов."""
    idx = {}
    for p in files:
        tree = ast.parse(Path(p).read_text(encoding='utf-8'))
        for n in tree.body:
            if isinstance(n, ast.ClassDef):
                idx.setdefault(n.name, n)
    return idx


def _defs_count(index, cls_name):
    if cls_name not in index:
        return -1
    total = 0
    stack = [cls_name]
    seen = set()
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        node = index.get(name)
        if node is None:
            continue        # база вне проиндексированных файлов
        total += sum(1 for n in node.body
                     if isinstance(n, ast.FunctionDef)
                     and n.name == 'send_chat_action')
        for base in node.bases:
            if isinstance(base, ast.Name):
                stack.append(base.id)
    return total


TG_CLI = HERE / 'tg_cli'
_user_api_idx = _class_index(sorted(TG_CLI.glob('user_api*.py')))
n_user = _defs_count(_user_api_idx, 'UserApi')
n_mock = _defs_count(_user_api_idx, 'MockUserApi')
n_api = _defs_count(_class_index([TG_CLI / 'api.py']), 'TelegramApi')
check('п55.1: send_chat_action единственно в UserApi', n_user == 1)
check('п55.1: send_chat_action единственно в MockUserApi', n_mock == 1)
check('п55.1: send_chat_action единственно в TelegramApi (api.py)',
      n_api == 1)

# 2. Консистентность: карта = CHAT_ACTIONS CLI + cancel
check('п55.1: карта = CHAT_ACTIONS CLI + cancel',
      set(EXPECTED) == set(CHAT_ACTIONS) | {'cancel'})

# 3. Рантайм на стабах: карта, throttle, retry, откат неизвестного
rec = {'throttle': 0, 'req': None, 'retry': None}
types_fake = SimpleNamespace(
    **{attr: type(attr, (), {}) for attr in EXPECTED.values()})


def _sreq(*a, **kw):
    rec['req'] = (a, kw)
    return 'sreq'


functions_fake = SimpleNamespace(
    messages=SimpleNamespace(SetTypingRequest=_sreq))
_orig_telethon = user_api_messages._telethon
user_api_messages._telethon = lambda: (None, None, functions_fake,
                                       types_fake, None)

obj = object.__new__(UserApi)
obj._entity = lambda chat_id: ('entity', chat_id)


def _throttle():
    rec['throttle'] += 1


obj._throttle = _throttle


def _tl_call(fn, retry_on_flood=False):
    rec['retry'] = retry_on_flood
    return fn()


obj._tl_call = _tl_call
obj._rt = SimpleNamespace(client=lambda r: ('client', r))


def _call(action=None):
    """Вызов send_chat_action; запись в rec сбрасывается."""
    rec['throttle'] = 0
    rec['req'] = None
    rec['retry'] = None
    if action is None:
        return obj.send_chat_action(42)
    return obj.send_chat_action(42, action)


try:
    _call(None)
    a, _ = rec['req']
    check('стабы: действие по умолчанию — typing',
          type(a[1]).__name__ == 'SendMessageTypingAction')
    ok = True
    for action, attr in EXPECTED.items():
        _call(action)
        a, _ = rec['req']
        good = (len(a) == 2 and a[0] == ('entity', 42)
                and type(a[1]).__name__ == attr
                and rec['retry'] is True and rec['throttle'] == 1)
        if not good:
            ok = False
            print(f'     action={action}: req={rec["req"]!r} '
                  f'retry={rec["retry"]!r} throttle={rec["throttle"]}')
    check('стабы: все действия — верный класс/сущность, '
          'retry_on_flood=True и _throttle на каждом вызове', ok)
    _call('zzz_unknown')
    a, _ = rec['req']
    check('стабы: неизвестное действие — откат на typing',
          type(a[1]).__name__ == 'SendMessageTypingAction')
finally:
    user_api_messages._telethon = _orig_telethon

# 4. Telethon: имена классов карты реально существуют
try:
    from telethon.tl import types as _tl_types
    missing = [attr for attr in EXPECTED.values()
               if not hasattr(_tl_types, attr)]
    check('Telethon: все имена классов карты существуют в tl.types',
          not missing)
    if missing:
        print(f'     отсутствуют: {missing}')
except ImportError:
    check('Telethon отсутствует — проверка имён пропущена (п77)', True)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')
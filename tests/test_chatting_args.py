# -*- coding: utf-8 -*-
"""Юнит-тест п187.1: режим набора аргументов команд chatting.

Проверяет: таблица спеков _INCHAT_ARG_SPECS (только обязательные
аргументы, дефолты None); триггер (нехватка/частичный/достаточный
ввод, опциональные команды не триггерят); приглашения-накопления
(пример владельца «(/edit message_id=) →»,
«(/edit message_id=11111111 text=) →»); валидация (id не-целое →
ошибка + повтор того же аргумента; пустая строка — дефолт из спека
или ошибка + повтор); отмена (Ctrl+C / EOF — команда отменена,
сессия продолжается); диспетч списком (текст с пробелами и кавычками
— дословно, без shlex).
"""
import os
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_daemon_fallback
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.chatting_collect import (_INCHAT_ARG_SPECS,
                                     _chatting_collect_args,
                                     _collect_prompt)
from tg_cli.commands_chatting import _chatting_command


class _Ui:
    """UI-стаб: журнал строк (tag, текст)."""

    def __init__(self):
        self.lines = []

    def _add(self, tag, text):
        self.lines.append((tag, str(text)))

    def error(self, t):
        self._add('error', t)

    def warn(self, t):
        self._add('warn', t)

    def dim(self, t):
        self._add('dim', t)

    def print(self, t):
        self._add('print', t)

    def success(self, t):
        self._add('success', t)

    def info(self, t):
        self._add('info', t)

    def has(self, tag, frag):
        return any(t == tag and frag in s for t, s in self.lines)


class _Editor:
    """Редактор-стаб: выдаёт заготовленные строки (str или исключение),
    журнал приглашений — prompt в вызовах read_line."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.prompts = []

    def read_line(self, prompt, completer=None, history=None,
                  pending=None, erase_on_enter=False):
        self.prompts.append(prompt)
        if not self.lines:
            return ''
        item = self.lines.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _Api:
    """API-стаб: журнал вызовов (edit/delete/react)."""

    def __init__(self):
        self.calls = []

    def edit_message_text(self, chat, mid, text):
        self.calls.append(('edit', chat, mid, text))

    def delete_message(self, chat, mid):
        self.calls.append(('delete', chat, mid))

    def set_message_reaction(self, chat, mid, emoji):
        self.calls.append(('react', chat, mid, emoji))


def _setup(lines):
    """Стабы сессии/потока: ses (ctx.api + ui-журнал), flow (редактор
    с заготовленными строками + pending + buf)."""
    ui = _Ui()
    api = _Api()
    ses = SimpleNamespace(ctx=SimpleNamespace(api=api), chat=42, ui=ui,
                          my_id=1)
    flow = SimpleNamespace(editor=_Editor(lines), pending=queue.Queue(),
                           buf=[])
    return ses, flow, ui, api


# 1. Таблица спеков: только обязательные аргументы; дефолты None
#    (механизм дефолта — на будущее, решение 1)
assert _INCHAT_ARG_SPECS['edit'] == (('message_id', 'id', None),
                                     ('text', 'text', None))
assert _INCHAT_ARG_SPECS['delete'] == (('message_id', 'id', None),)
assert _INCHAT_ARG_SPECS['react'] == (('message_id', 'id', None),
                                      ('emoji', 'emoji', None))
# Опциональные аргументы режима набора не триггерят (правило
# владельца): команд с опциональными аргументами в спеке нет
for _opt in ('download', 'photo', 'history', 'members', 'chat', 'help',
             'quit', 'exit'):
    assert _opt not in _INCHAT_ARG_SPECS, _opt
print('1. п187.1 OK: спеки — только обязательные аргументы edit/'
      'delete/react, дефолты None; опциональные команды вне спека')

# 2. Приглашения-накопления (пример владельца): «(/edit
#    message_id=) →» и «(/edit message_id=11111111 text=) →»
_spec_edit = _INCHAT_ARG_SPECS['edit']
assert _collect_prompt('edit', _spec_edit, [], 0) == '(/edit message_id=) →'
assert _collect_prompt('edit', _spec_edit, ['11111111'], 1) == \
    '(/edit message_id=11111111 text=) →'
assert _collect_prompt('react', _INCHAT_ARG_SPECS['react'], ['123'], 1) == \
    '(/react message_id=123 emoji=) →'
print('2. п187.1 OK: приглашения-накопления — пример владельца дословно')

# 3. Триггер /edit без аргументов: два приглашения, диспетч списком
ses, flow, ui, api = _setup(['123', 'привет мир'])
assert _chatting_command(ses, flow, '/edit') is True
assert api.calls == [('edit', 42, 123, 'привет мир')]
assert flow.editor.prompts == ['(/edit message_id=) →',
                               '(/edit message_id=123 text=) →']
assert ui.has('success', 'Отредактировано')
print('3. п187.1 OK: /edit без аргументов — добор message_id + text, '
      'промпты-накопления по порядку')

# 4. Частичный ввод «/edit 123»: только text-приглашение
ses, flow, ui, api = _setup(['текст'])
assert _chatting_command(ses, flow, '/edit 123') is True
assert api.calls == [('edit', 42, 123, 'текст')]
assert flow.editor.prompts == ['(/edit message_id=123 text=) →']
print('4. п187.1 OK: /edit 123 — добор только text (частичный ввод)')

# 5. Достаточный ввод: набора нет, редактор не вызывался
ses, flow, ui, api = _setup([])
assert _chatting_command(ses, flow, '/edit 123 текст') is True
assert api.calls == [('edit', 42, 123, 'текст')]
assert flow.editor.prompts == []
ses, flow, ui, api = _setup([])
assert _chatting_command(ses, flow, '/delete 456') is True
assert api.calls == [('delete', 42, 456)]
assert flow.editor.prompts == []
ses, flow, ui, api = _setup([])
assert _chatting_command(ses, flow, '/react 123 👍') is True
assert api.calls == [('react', 42, 123, '👍')]
assert flow.editor.prompts == []
print('5. п187.1 OK: достаточный ввод (/edit /delete /react) — набор '
      'не триггерит, однолинейная форма как раньше')

# 6. /delete и /react — добор недостающих (1 и 2 приглашения)
ses, flow, ui, api = _setup(['456'])
assert _chatting_command(ses, flow, '/delete') is True
assert api.calls == [('delete', 42, 456)]
assert flow.editor.prompts == ['(/delete message_id=) →']
ses, flow, ui, api = _setup(['789', '👍'])
assert _chatting_command(ses, flow, '/react') is True
assert api.calls == [('react', 42, 789, '👍')]
assert flow.editor.prompts == ['(/react message_id=) →',
                               '(/react message_id=789 emoji=) →']
print('6. п187.1 OK: /delete — 1 приглашение, /react — 2 (message_id, '
      'emoji)')

# 7. Валидация id: не-целое → ошибка + ПОВТОР того же аргумента
#    (решение 6), затем continue добора
ses, flow, ui, api = _setup(['abc', '123', 'текст'])
assert _chatting_command(ses, flow, '/edit') is True
assert api.calls == [('edit', 42, 123, 'текст')]
assert flow.editor.prompts == ['(/edit message_id=) →',
                               '(/edit message_id=) →',
                               '(/edit message_id=123 text=) →']
assert ui.has('error', 'message_id должен быть целым числом')
assert ui.has('error', 'введите ещё раз')
print('7. п187.1 OK: id не-целое — ошибка + повтор приглашения того же '
      'аргумента (решение 6)')

# 8. Пустая строка без дефолта → ошибка + повтор (следствие решения 1+6)
ses, flow, ui, api = _setup(['', '456'])
assert _chatting_command(ses, flow, '/delete') is True
assert api.calls == [('delete', 42, 456)]
assert flow.editor.prompts == ['(/delete message_id=) →'] * 2
assert ui.has('error', 'message_id: значение не введено')
print('8. п187.1 OK: пустая строка без дефолта — ошибка + повтор '
      'приглашения')

# 9. Пустая строка С дефолтом в спеке → подстановка дефолта (решение 1)
_backup = dict(_INCHAT_ARG_SPECS)
try:
    _INCHAT_ARG_SPECS['tcmd'] = (('arg', 'id', '42'),)
    ses, flow, ui, api = _setup([''])
    got = _chatting_collect_args(flow, ui, 'tcmd', [])
    assert got == ['42']
    assert not ui.has('error', 'не введено')
finally:
    _INCHAT_ARG_SPECS.clear()
    _INCHAT_ARG_SPECS.update(_backup)
print('9. п187.1 OK: пустая строка с дефолтом в спеке — подстановка '
      'дефолта (решение 1)')

# 10. Отмена: Ctrl+C / EOF — команда отменена (dim), сессия
#     продолжается (решение 2); диспетч не вызывался
for _exc in (KeyboardInterrupt(), EOFError()):
    ses, flow, ui, api = _setup([_exc])
    assert _chatting_command(ses, flow, '/edit') is True
    assert api.calls == []
    assert ui.has('dim', '/edit: команда отменена')
ses, flow, ui, api = _setup([KeyboardInterrupt()])
assert _chatting_collect_args(flow, ui, 'edit', []) is None
print('10. п187.1 OK: Ctrl+C / EOF — отмена команды (dim), сессия '
      'продолжается (решение 2)')

# 11. Диспетч списком: текст дословно (пробелы и кавычки — без shlex)
ses, flow, ui, api = _setup(['123', 'текст "в кавычках"   с пробелами'])
assert _chatting_command(ses, flow, '/edit') is True
assert api.calls == [('edit', 42, 123,
                      'текст "в кавычках"   с пробелами')]
print('11. п187.1 OK: диспетч списком — текст дословно (кавычки и '
      'пробелы сохранены)')

# 12. Опциональные команды не триггерят набор: /history — дефолт 5,
#     пустой буфер → warn; /help — справка; quit/exit/unknown — как раньше
ses, flow, ui, api = _setup([])
assert _chatting_command(ses, flow, '/history') is True
assert ui.has('warn', 'История пуста')
assert flow.editor.prompts == []
ses, flow, ui, api = _setup([])
assert _chatting_command(ses, flow, '/help') is True
assert ui.has('print', 'Команды чата')
assert flow.editor.prompts == []
ses, flow, ui, api = _setup([])
assert _chatting_command(ses, flow, '/quit') is False
assert _chatting_command(ses, flow, '/exit') is False
assert _chatting_command(ses, flow, '/ffff') is True
assert ui.has('error', 'Неизвестная команда')
print('12. п187.1 OK: /history /help — набор не триггерит; quit/exit/'
      'unknown — поведение как раньше')

print('п187.1 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

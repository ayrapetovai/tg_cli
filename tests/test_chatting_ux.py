# -*- coding: utf-8 -*-
"""Юнит-тест п187.2: UX режима набора аргументов команд chatting.

Проверяет: запись буфера _buf_entry — поля 'text' (текст/подпись
дословно) и 'out' (своё ли сообщение); TAB-колбэк message_id — id из
последних 10 записей буфера, источник по команде (решение 3 +
предложение п187.2: /edit и /delete — только свои, /react — все),
фильтр по префиксу, подсказки при пустом буфере и без совпадений;
подстановка текста /edit (решение 5) — _collect_text_seed и
read_line_seeded с initial (есть в буфере / нет — dim-подсказка);
деградация без редактора — input() + подсказка вместо
предзаполнения.
"""
import builtins
import os
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): как в test_chatting_args
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli.commands_chatting import (_buf_entry, _chatting_command,
                                      _collect_id_completer,
                                      _collect_read_line,
                                      _collect_text_seed)


class _Ui:
    """UI-стаб: журнал строк (tag, текст) + render_chat_message."""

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

    def render_chat_message(self, u):
        return 'строка'

    def has(self, tag, frag):
        return any(t == tag and frag in s for t, s in self.lines)


class _Editor:
    """Редактор-стаб: журнал вызовов (метод, prompt, initial,
    completer); строки заготовлены (str или исключение)."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.calls = []

    def read_line(self, prompt, completer=None, history=None,
                  pending=None, erase_on_enter=False):
        self.calls.append(('read_line', prompt, None, completer))
        return self._next()

    def read_line_seeded(self, prompt, initial='', completer=None,
                         pending=None, erase_on_enter=False):
        self.calls.append(('read_line_seeded', prompt, initial,
                           completer))
        return self._next()

    def _next(self):
        if not self.lines:
            return ''
        item = self.lines.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _Api:
    """API-стаб: журнал вызовов edit_message_text."""

    def __init__(self):
        self.calls = []

    def edit_message_text(self, chat, mid, text):
        self.calls.append(('edit', chat, mid, text))


def _flow(lines, buf):
    """Поток-стаб: редактор с заготовленными строками + pending + buf."""
    return SimpleNamespace(editor=_Editor(lines), pending=queue.Queue(),
                           buf=buf)


def _entry(mid, text=None, out=False):
    """Запись буфера-стаба: mid/text/out (+ прочие поля _buf_entry)."""
    return {'line': 'строка', 'mid': mid, 'kind': None, 'who': None,
            'file': None, 'text': text, 'out': out}


# 1. _buf_entry: поля 'text' (текст/подпись дословно) и 'out' (своё)
ui1 = _Ui()
u1 = {'message': {'message_id': 5}}
e = _buf_entry(ui1, u1, {'message_id': 5, 'text': 'моё сообщение',
                         'out': True})
assert e['text'] == 'моё сообщение' and e['out'] is True
e = _buf_entry(ui1, u1, {'message_id': 6, 'text': 'чужое'})
assert e['text'] == 'чужое' and e['out'] is False      # нет 'out' → False
e = _buf_entry(ui1, u1, {'message_id': 7, 'photo': [{}],
                         'caption': 'подпись'})
assert e['text'] == 'подпись'                          # caption — источник
print('1. п187.2 OK: _buf_entry — text (текст/caption) и out (своё) '
      'в записи буфера')

# 2. TAB id: источник по команде (решение 3 + предложение п187.2) —
#    /edit только свои, /react все; фильтр по префиксу набранного
buf2 = [_entry(1, 'своё 1', out=True), _entry(2, 'своё 2', out=True),
        _entry(3, 'чужое')]
flow2 = SimpleNamespace(buf=buf2)
comp_edit = _collect_id_completer(flow2, 'edit')
assert comp_edit(before='', word='') == ['1', '2']       # только свои
comp_del = _collect_id_completer(flow2, 'delete')
assert comp_del(before='', word='') == ['1', '2']        # /delete — свои
comp_react = _collect_id_completer(flow2, 'react')
assert comp_react(before='', word='') == ['1', '2', '3']  # /react — все
assert comp_edit(before='', word='2') == ['2']           # фильтр по word
print('2. п187.2 OK: TAB id — /edit и /delete только свои, /react все; '
      'фильтр по префиксу слова')

# 3. TAB id: только ПОСЛЕДНИЕ 10 записей буфера
buf3 = [_entry(i, f'сообщение {i}', out=True) for i in range(1, 13)]
comp3 = _collect_id_completer(SimpleNamespace(buf=buf3), 'edit')
assert comp3(before='', word='') == [str(i) for i in range(3, 13)]
print('3. п187.2 OK: TAB id — окно последних 10 записей буфера')

# 4. TAB id: подсказки — пустой буфер (свои/все) и нет совпадений
flow4 = SimpleNamespace(buf=[])
comp4_edit = _collect_id_completer(flow4, 'edit')
res = comp4_edit(before='', word='')
assert res[0] == [] and 'Нет своих сообщений' in res[1]
comp4_react = _collect_id_completer(flow4, 'react')
res = comp4_react(before='', word='')
assert res[0] == [] and 'Нет сообщений' in res[1]
flow4b = SimpleNamespace(buf=[_entry(1, out=True), _entry(2, out=True)])
res = _collect_id_completer(flow4b, 'edit')(before='', word='9')
assert res[0] == [] and 'Нет id, начинающегося с «9»' in res[1]
print('4. п187.2 OK: TAB id — подсказки при пустом буфере (свои/все) '
      'и при отсутствии совпадений')

# 5. _collect_text_seed: текст редактируемого сообщения по message_id;
#    нет в буфере / пустые args — None; пустой текст сообщения — None
buf5 = [_entry(123, 'старый текст', out=True), _entry(456, None, True),
        _entry(None, 'без id')]
assert _collect_text_seed(SimpleNamespace(buf=buf5), ['123']) == \
    'старый текст'
assert _collect_text_seed(SimpleNamespace(buf=buf5), ['999']) is None
assert _collect_text_seed(SimpleNamespace(buf=buf5), ['456']) is None
assert _collect_text_seed(SimpleNamespace(buf=buf5), []) is None
print('5. п187.2 OK: _collect_text_seed — текст по message_id; нет в '
      'буфере / пустой текст / пустые args → None')

# 6. Подстановка текста /edit (решение 5): text-приглашение получает
#    initial = текст сообщения; TAB-колбэк — у id-приглашения
ui6 = _Ui()
api6 = _Api()
ses6 = SimpleNamespace(ctx=SimpleNamespace(api=api6), chat=42, ui=ui6,
                       my_id=1)
flow6 = _flow(['123', 'исправленный текст'],
              [_entry(123, 'старый текст', out=True)])
assert _chatting_command(ses6, flow6, '/edit') is True
assert api6.calls == [('edit', 42, 123, 'исправленный текст')]
seeded = [c for c in flow6.editor.calls if c[0] == 'read_line_seeded']
plain = [c for c in flow6.editor.calls if c[0] == 'read_line']
assert len(seeded) == 1 and seeded[0][1] == '(/edit message_id=123 text=) →'
assert seeded[0][2] == 'старый текст'                   # initial — текст
assert len(plain) == 1 and plain[0][1] == '(/edit message_id=) →'
assert callable(plain[0][3])                            # TAB у id
print('6. п187.2 OK: /edit — текст сообщения подставлен в ввод '
      '(read_line_seeded initial), TAB-колбэк у message_id')

# 7. Сообщения в буфере нет → без подстановки + dim-подсказка; ввод
#    обычным read_line
ui7 = _Ui()
api7 = _Api()
ses7 = SimpleNamespace(ctx=SimpleNamespace(api=api7), chat=42, ui=ui7,
                       my_id=1)
flow7 = _flow(['456', 'свой текст'], [])
assert _chatting_command(ses7, flow7, '/edit') is True
assert api7.calls == [('edit', 42, 456, 'свой текст')]
assert ui7.has('dim', 'в буфере сессии не найден')
assert not [c for c in flow7.editor.calls if c[0] == 'read_line_seeded']
print('7. п187.2 OK: текста в буфере нет — dim-подсказка, ввод обычный')

# 8. Деградация без редактора: input() + подсказка вместо
#    предзаполнения; без initial — просто input()
ui8 = _Ui()
flow8 = SimpleNamespace(editor=None, pending=queue.Queue(), buf=[])
orig_input = builtins.input
try:
    builtins.input = lambda prompt='': 'ок'
    got = _collect_read_line(flow8, ui8, '(/edit text=) →',
                             initial='привет мир')
    assert got == 'ок'
    assert ui8.has('dim', 'предзаполнение недоступно без редактора')
    assert ui8.has('dim', 'привет мир')
    ui8b = _Ui()
    got = _collect_read_line(flow8, ui8b, '(/delete message_id=) →')
    assert got == 'ок'
    assert not ui8b.lines                        # без initial — тишина
finally:
    builtins.input = orig_input
print('8. п187.2 OK: без редактора — input() + подсказка текста; без '
      'initial — без подсказки')

print('п187.2 ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

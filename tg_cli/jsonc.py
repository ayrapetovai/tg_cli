# -*- coding: utf-8 -*-
"""JSONC: чтение и запись с сохранением комментариев (п122).

Формат: JSON + комментарии // и /* */. При чтении терпятся
trailing commas после последнего элемента объекта/массива (частая
ручная правка; при записи не создаются). Round-trip: parse → dumps
без правок возвращает исходный текст байт-в-байт.

Запись — хирургическая (п122, решение Д3 владельца 2026-12-26):
неизменённые участки текста не трогаются (комментарии и формат
сохраняются), изменённое значение заменяется, удалённое поле
удаляется вместе со своими комментариями, новое поле добавляется
с автокомментарием («добавлено <дата>»).

Почему свой модуль, а не библиотека (п122, решения Д2/Д3): ни одна
JSONC-библиотека для Python не умеет запись с сохранением
комментариев — commentjson (заброшена в 2020, только loads),
json5/pyjson5 (writer комментарии не сохраняет; round-trip —
«будущая 2.0»), json-with-comments/jsonc-parser (без сохранения).
Свой модуль — только stdlib: политика зависимостей проекта
сохранена (requirements.txt не изменён).

Ограничение: редактор поддерживает pretty-файлы (одно поле в
строке — формат проекта, indent=2). Для файла с несколькими полями
в одной строке чтение работает (данные корректны), но правка
такого объекта — JsoncError: Config.save откатывается на полную
перезапись (комментарии теряются, корректность сохраняется).

Использование:
    data = jsonc.loads(text)            # чтение (верх — объект)
    doc = jsonc.Document.parse(text)    # чтение + правки
    doc.delete(['harness', 'api_key'])  # поле + его комментарии
    doc.add([], 'новый', 1, comment='добавлено 2026-12-26')
    doc.set(['ключ'], значение)          # dict→dict — рекурсивно
    text = doc.dumps()
    # или сразу диффом (Config.save):
    new_text, added, removed = jsonc.sync_text(raw, desired)
"""
import json
from bisect import bisect_right
from datetime import date

_WS = ' \t\r\n'
# границы литерала/значения при скане (строки/контейнеры — отдельно)
_DELIMS = set(' \t\r\n,}]:')


class JsoncError(ValueError):
    """Битый JSONC: сообщение + номер строки (1-based)."""

    def __init__(self, msg, line=0):
        self.line = line
        ValueError.__init__(self, f'{msg} (строка {line})' if line
                            else msg)


def _line_starts(text):
    """Смещения начал строк (offset каждой '\\n' + 1)."""
    starts = [0]
    idx = text.find('\n')
    while idx != -1:
        starts.append(idx + 1)
        idx = text.find('\n', idx + 1)
    return starts


class _MemberSpan:
    """Позиции члена в тексте (п154 R0902: группировка атрибутов
    _Member)."""

    __slots__ = ('key_start', 'value_start', 'value_end', 'comma_end')

    def __init__(self, key_start, value_start, value_end, comma_end):
        self.key_start = key_start
        self.value_start = value_start
        self.value_end = value_end
        self.comma_end = comma_end  # символ ПОСЛЕ ',' или None


class _MemberComments:
    """Привязка комментариев члена (п154 R0902) — заполняется
    пост-проходом Document._post."""

    __slots__ = ('key_line', 'indent', 'region_start', 'region_end',
                 'inline')

    def __init__(self):
        self.key_line = 0
        self.indent = ''
        self.region_start = 0       # удаление: от начала строки
        self.region_end = 0         # комментария/строки поля (включая '\n')
        self.inline = None          # (cs, ce, текст) — комментарий строки


class _Member:
    """Член объекта: ключ + значение + позиции в тексте."""

    __slots__ = ('key', 'value', 'node', '_span', '_cm')

    def __init__(self, key, value, node, span):
        self.key = key
        self.value = value
        self.node = node            # _Obj/_Arr для контейнеров, иначе None
        self._span = span           # позиции в тексте (п155: _MemberSpan
        #                           с вызова — без аллокаций на хот-пути)
        self._cm = _MemberComments()


class _Obj:
    __slots__ = ('data', 'members', 'open_idx', 'close_idx',
                 'shared_line')

    def __init__(self, data, members, open_idx, close_idx):
        self.data = data
        self.members = members
        self.open_idx = open_idx
        self.close_idx = close_idx
        self.shared_line = False   # несколько полей в одной строке


class _Arr:
    __slots__ = ('data', 'open_idx', 'close_idx')

    def __init__(self, data, open_idx, close_idx):
        self.data = data
        self.open_idx = open_idx
        self.close_idx = close_idx


class _MergeCtx:
    """Контекст прохода слияния (п155 R0917): add_comment — комментарий
    для добавляемых ключей (None — не добавлять), added/removed —
    списки изменённых путей (коллекторы; заполняет Document._merge)."""

    __slots__ = ('add_comment', 'added', 'removed')

    def __init__(self, add_comment, added, removed):
        self.add_comment = add_comment
        self.added = added
        self.removed = removed


class _P:
    """Парсер JSONC: структура + список комментариев со спанами."""

    def __init__(self, text):
        self.s = text
        self.n = len(text)
        self.i = 0
        self.comments = []          # (start, end, текст без маркеров)
        self.line_starts = _line_starts(text)
        self._covered = None        # строка → range'ы, покрытые комментариями

    # ---- позиции ----------------------------------------------------------
    def line_of(self, off):
        """line_of: номер строки по смещению в тексте."""
        return bisect_right(self.line_starts, off) - 1

    def _content_end(self, k):
        """Конец содержимого строки k (без '\\n')."""
        e = (self.line_starts[k + 1]
             if k + 1 < len(self.line_starts) else self.n)
        if e > 0 and self.s[e - 1] == '\n':
            e -= 1
        return e

    def err(self, msg, pos=None):
        """err: JsoncError с позицией (текущей или указанной)."""
        pos = self.i if pos is None else pos
        raise JsoncError(msg, self.line_of(min(pos, self.n - 1)) + 1
                         if self.n else 1)

    # ---- комментарии и пробелы --------------------------------------------
    def _build_covered(self):
        covered = {}
        for cs, ce, _ct in self.comments:
            if ce <= cs:
                continue
            for k in range(self.line_of(cs),
                           self.line_of(min(ce - 1, self.n - 1)) + 1):
                start = max(cs, self.line_starts[k])
                end = min(ce, self._content_end(k))
                if start < end:
                    covered.setdefault(k, []).append((start, end))
        for value in covered.values():
            value.sort()
        self._covered = covered

    def blank(self, k):
        """Строка k пустая (только пробелы)."""
        if self._covered is None:
            self._build_covered()
        return all(ch in _WS
                   for ch in self.s[self.line_starts[k]:self._content_end(k)])

    def comment_only(self, k):
        """Строка k — только комментарий (весь не-пробел внутри комментария)."""
        if self._covered is None:
            self._build_covered()
        ls = self.line_starts[k]
        ce = self._content_end(k)
        pos = ls
        for start, end in self._covered.get(k, []):
            if start > pos and not all(ch in _WS for ch in self.s[pos:start]):
                return False
            pos = max(pos, end)
        return pos >= ce or all(ch in _WS for ch in self.s[pos:ce])

    def skip_ws(self):
        """Пробелы и комментарии (комментарии — в self.comments)."""
        text, length = self.s, self.n
        while self.i < length:
            ch = text[self.i]
            if ch in _WS:
                self.i += 1
            elif ch == '/' and self.i + 1 < length and text[self.i + 1] == '/':
                start = self.i
                e = text.find('\n', self.i)
                if e == -1:
                    e = length
                self.comments.append((start, e, text[start + 2:e]))
                self.i = e
            elif ch == '/' and self.i + 1 < length and text[self.i + 1] == '*':
                start = self.i
                e = text.find('*/', self.i + 2)
                if e == -1:
                    self.err('незакрытый комментарий /* */', start)
                self.comments.append((start, e + 2, text[start + 2:e]))
                self.i = e + 2
            elif ch == '/':
                self.err(f'ожидалось значение: символ {ch!r}')
            else:
                break

    # ---- значения -----------------------------------------------------------
    def parse_string(self):  # pylint: disable=inconsistent-return-statements
        """parse_string: строковое значение с экранированиями."""
        text, length = self.s, self.n
        i = self.i + 1
        while i < length:
            ch = text[i]
            if ch == '\\':
                i += 2
                continue
            if ch == '"':
                break
            i += 1
        if i >= length:
            self.err('незакрытая строка', self.i)
        start = self.i
        self.i = i + 1
        try:
            return json.loads(text[start:self.i])
        except ValueError:
            self.err('битая escape-последовательность в строке', start)

    def parse_value_node(self):  # pylint: disable=inconsistent-return-statements
        """Значение: (данные, _Obj/_Arr или None, начало значения)."""
        self.skip_ws()
        start = self.i
        if self.i >= self.n:
            self.err('неожиданный конец файла')
        ch = self.s[self.i]
        if ch == '{':
            o = self.parse_obj()
            return o.data, o, start
        if ch == '[':
            arr = self.parse_arr()
            return arr.data, arr, start
        if ch == '"':
            return self.parse_string(), None, start
        while self.i < self.n and self.s[self.i] not in _DELIMS:
            self.i += 1
        tok = self.s[start:self.i]
        if not tok:
            self.err(f'ожидалось значение: символ {ch!r}')
        try:
            return json.loads(tok), None, start
        except ValueError:
            self.err(f'недопустимое значение: {tok!r}', start)

    def parse_obj(self):
        """parse_obj: объект — значения + позиции ключей (хирургия п122)."""
        open_idx = self.i
        self.i += 1                       # '{'
        members = []
        self.skip_ws()
        if self.i < self.n and self.s[self.i] == '}':
            close = self.i
            self.i += 1
            return _Obj({}, members, open_idx, close)
        while True:
            self.skip_ws()
            if self.i >= self.n:
                self.err('незакрытый объект', open_idx)
            if self.s[self.i] == '}':
                close = self.i
                self.i += 1
                break
            key_start = self.i
            if self.s[self.i] != '"':
                self.err('ожидался ключ-строка или «}»', key_start)
            key = self.parse_string()
            self.skip_ws()
            if self.i >= self.n or self.s[self.i] != ':':
                self.err('ожидалось «:» после ключа', key_start)
            self.i += 1
            value, node, value_start = self.parse_value_node()
            value_end = self.i
            self.skip_ws()
            comma_end = None
            if self.i < self.n and self.s[self.i] == ',':
                comma_end = self.i + 1
                self.i += 1
            elif self.i >= self.n or self.s[self.i] != '}':
                # без запятой дальше может быть только «}» (иначе —
                # пропущена запятая между членами)
                self.err('ожидалась «,» или «}»')
            members.append(_Member(key, value, node,
                                   _MemberSpan(key_start, value_start,
                                               value_end, comma_end)))
        return _Obj({member.key: member.value for member in members}, members,
                    open_idx, close)

    def parse_arr(self):
        """parse_arr: массив — значения + позиции элементов."""
        open_idx = self.i
        self.i += 1                       # '['
        data = []
        while True:
            self.skip_ws()
            if self.i >= self.n:
                self.err('незакрытый массив', open_idx)
            if self.s[self.i] == ']':
                close = self.i
                self.i += 1
                break
            value, _node, _st = self.parse_value_node()
            data.append(value)
            self.skip_ws()
            if self.i < self.n and self.s[self.i] == ',':
                self.i += 1
            elif not (self.i < self.n and self.s[self.i] == ']'):
                self.err('ожидалась «,» или «]»')
        return _Arr(data, open_idx, close)


class Document:
    """Разобранный JSONC-документ (верхний уровень — объект).

    data — разобранные данные; dumps() — текст с применёнными
    правками (без правок — исходный текст байт-в-байт). Правки:
    set/add/delete (точечные) либо sync_text (дифф с desired).
    """

    def __init__(self, text, parser, root):
        self._text = text
        self._p = parser
        self._root = root
        self.data = root.data
        self._edits = []                  # (start, end, замена)
        self.nl = '\r\n' if '\r\n' in text else '\n'
        self._post()

    @classmethod
    def parse(cls, text):
        """Разобрать текст. JsoncError — битый JSONC (с номером строки)."""
        if not isinstance(text, str):
            raise JsoncError('текст — не строка')
        parser = _P(text)
        parser.skip_ws()
        if parser.i >= parser.n or parser.s[parser.i] != '{':
            parser.err('конфиг — не JSON-объект (ожидалась «{»)')
        root = parser.parse_obj()
        parser.skip_ws()
        if parser.i != parser.n:
            parser.err('мусор после объекта')
        return cls(text, parser, root)

    # ---- пост-проход: привязка комментариев к членам ------------------------
    def _post(self):
        parser = self._p

        def visit(obj):
            mems = obj.members
            for idx, member in enumerate(mems):
                member._cm.key_line = parser.line_of(member._span.key_start)
                member._cm.indent = parser.s[parser.line_starts[member._cm.key_line]:member._span.key_start]
                ref_end = (member._span.comma_end if member._span.comma_end is not None
                           else member._span.value_end)
                ref_line = parser.line_of(min(ref_end, max(parser.n - 1, 0)))
                # inline-комментарий: после значения, той же строки
                member._cm.inline = None
                for comment in parser.comments:
                    if comment[0] > member._span.value_end and parser.line_of(comment[0]) == ref_line:
                        member._cm.inline = comment          # последний побеждает
                # pre-комментарии: сплошные comment-only строки над ключом
                k = member._cm.key_line - 1
                first = member._cm.key_line
                while k >= 0 and not parser.blank(k) and parser.comment_only(k):
                    first = k
                    k -= 1
                member._cm.region_start = parser.line_starts[first]
                # конец строки удаления: inline-комментария или значения/запятой
                last_line = ref_line
                if member._cm.inline is not None:
                    last_line = parser.line_of(
                        min(max(member._cm.inline[1] - 1, member._cm.inline[0]),
                            max(parser.n - 1, 0)))
                member._cm.region_end = (parser.line_starts[last_line + 1]
                                if last_line + 1 < len(parser.line_starts)
                                else parser.n)
                if idx and member._cm.key_line == mems[idx - 1]._cm.key_line:
                    obj.shared_line = True
                if isinstance(member.node, _Obj):
                    visit(member.node)

        visit(self._root)

    # ---- навигация -----------------------------------------------------------
    @staticmethod
    def _find_member(obj, key):
        for member in obj.members:
            if member.key == key:
                return member
        return None

    def _obj_at(self, path):
        """_Obj по пути (список ключей-контейнеров); None — нет."""
        obj = self._root
        for key in path:
            member = self._find_member(obj, key)
            if member is None or not isinstance(member.node, _Obj):
                return None
            obj = member.node
        return obj

    # ---- сериализация --------------------------------------------------------
    def _serialize(self, value, indent):
        """json.dumps(value, indent=2) с переносом хвоста на indent."""
        lines = json.dumps(value, ensure_ascii=False, indent=2).split('\n')
        if indent:
            lines = [lines[0]] + [indent + x for x in lines[1:]]
        return self.nl.join(lines)

    # ---- правки ----------------------------------------------------------------
    def _apply_adds(self, obj, survivors, adds):
        """Вставка полей в конец объекта (перенос дословный из
        _apply_object_ops): запятая/отступ/позиция вставки — по
        выжившим членам либо пустому объекту; текст — chunks через nl.
        """
        if survivors:
            last = survivors[-1]
            indent = last._cm.indent
            # вставка: перед строкой «}» (pretty) либо перед самой
            # «}» на строке последнего члена ({"a": 1})
            pos = min(last._cm.region_end, obj.close_idx)
            if last._span.comma_end is None:
                # после последнего выжившего нужна запятая
                self._edits.append((last._span.value_end, last._span.value_end,
                                    ','))
        else:
            open_line = self._p.line_of(obj.open_idx)
            indent = (self._p.s[self._p.line_starts[open_line]
                                :obj.open_idx] + '  ')
            pos = obj.close_idx
        chunks = []
        for k, value, comment in adds:
            chunk = ''
            if comment:
                chunk += indent + '// ' + comment + self.nl
            chunk += (indent + json.dumps(k, ensure_ascii=False)
                      + ': ' + self._serialize(value, indent))
            chunks.append(chunk)
            obj.data[k] = value
        body = (',' + self.nl).join(chunks)
        if survivors:
            # предыдущая строка уже завершена переводом — без
            # ведущего nl; хвостовой nl отделяет «}»-строку
            text = body + self.nl
        else:
            # пустой объект: «}» — с новой строки (отступ «{»)
            open_line = self._p.line_of(obj.open_idx)
            text = (self.nl + body + self.nl
                    + self._p.s[self._p.line_starts[open_line]
                                :obj.open_idx])
        self._edits.append((pos, pos, text))

    def _apply_object_ops(self, obj, ops):
        """Применить операции объекта за один проход (с знанием итогового
        состава: запятые, пустой объект, удаление с комментариями).

        ops: ('del', key) / ('add', key, value, comment) / ('set', key, value).
        """
        if obj.shared_line:
            raise JsoncError(
                'правка: несколько полей в одной строке — точечная '
                'правка недоступна (файл будет перезаписан целиком)')
        dels = [op[1] for op in ops if op[0] == 'del']
        adds = [(op[1], op[2], op[3]) for op in ops if op[0] == 'add']
        sets = [(op[1], op[2]) for op in ops if op[0] == 'set']
        deleted = []
        for k in dels:
            member = self._find_member(obj, k)
            if member is None:
                continue
            deleted.append(member)
            self._edits.append((member._cm.region_start, member._cm.region_end, ''))
            del obj.data[k]
        survivors = [member for member in obj.members if member not in deleted]
        for k, value in sets:
            member = self._find_member(obj, k)
            if member is None:
                continue
            self._edits.append((member._span.value_start, member._span.value_end,
                                self._serialize(value, member._cm.indent)))
            obj.data[k] = value
        if adds:
            self._apply_adds(obj, survivors, adds)
        elif survivors and dels:
            # удаления без добавлений: последний выживший не должен
            # получить trailing-comma
            last = survivors[-1]
            if last._span.comma_end is not None:
                self._edits.append((last._span.comma_end - 1, last._span.comma_end,
                                    ''))

    def delete(self, path):
        """Удалить поле по пути (список ключей) вместе с его
        комментариями. True — поле существовало и удалено."""
        if not path:
            return False
        parent = self._obj_at(path[:-1])
        if parent is None:
            return False
        if self._find_member(parent, path[-1]) is None:
            return False
        self._apply_object_ops(parent, [('del', path[-1])])
        return True

    def add(self, path, key, value, comment=None):
        """Добавить поле (в конец объекта по пути). False — уже есть
        или пути нет. comment — строка автокомментария (или None)."""
        obj = self._obj_at(path)
        if obj is None or self._find_member(obj, key) is not None:
            return False
        self._apply_object_ops(obj, [('add', key, value, comment)])
        return True

    def set(self, path, value):
        """Заменить значение по пути. dict→dict — рекурсивно (соседние
        комментарии сохраняются); иначе — замена всего значения.
        False — пути/поля нет."""
        if not path:
            return False
        parent = self._obj_at(path[:-1])
        if parent is None:
            return False
        member = self._find_member(parent, path[-1])
        if member is None:
            return False
        if isinstance(member.value, dict) and isinstance(value, dict):
            self._merge(member.node, member.value, value, path,
                        _MergeCtx(None, [], []))
            return True
        self._apply_object_ops(parent, [('set', path[-1], value)])
        return True

    def _merge(self, obj, cur, desired, path, ctx):
        """Согласовать содержимое _Obj с desired (рекурсивно);
        собрать ops и применить за один проход на объект.
        Хвост — холдер _MergeCtx (п155 R0917)."""
        ops = []
        for k in list(cur):
            if k not in desired:
                ops.append(('del', k))
                ctx.removed.append(path + [k])
        for k, value in desired.items():
            if k not in cur:
                ops.append(('add', k, value, ctx.add_comment))
                ctx.added.append(path + [k])
            elif cur[k] != value:
                member = self._find_member(obj, k)
                if member is not None and isinstance(member.value, dict) \
                        and isinstance(value, dict):
                    self._merge(member.node, member.value, value, path + [k], ctx)
                else:
                    ops.append(('set', k, value))
        if ops:
            self._apply_object_ops(obj, ops)

    def dumps(self):
        """Текст с применёнными правками; без правок — исходный."""
        if not self._edits:
            return self._text
        out = []
        pos = 0
        for start, end, rep in sorted(self._edits):
            if start < pos:
                raise JsoncError(
                    'внутренняя ошибка jsonc: перекрытие правок')
            out.append(self._text[pos:start])
            out.append(rep)
            pos = end
        out.append(self._text[pos:])
        return ''.join(out)


def loads(text):
    """Разобрать JSONC-текст → данные (верхний уровень — объект)."""
    return Document.parse(text).data


def sync_text(raw, desired, add_comment=None):
    """Хирургически подогнать текст config-файла под desired.

    Возвращает (new_text, added, removed): added/removed — списки
    точечных путей (списков ключей) изменённых полей. Без изменений
    new_text == raw (байт-в-байт). Битый файл — JsoncError (вызывающий
    откатывается на полную перезапись).
    """
    if not isinstance(desired, dict):
        raise ValueError('desired — не dict')
    doc = Document.parse(raw)
    if add_comment is None:
        add_comment = f'добавлено {date.today().isoformat()}'
    ctx = _MergeCtx(add_comment, [], [])
    doc._merge(doc._root, doc.data, desired, [], ctx)
    return doc.dumps(), ctx.added, ctx.removed

"""Редактор строки ввода на msvcrt (Windows-консоль).

Один редактор для REPL и режима chatting: редактируемый буфер,
Tab-дополнение (колбэк), история (стрелки Up/Down) и асинхронная
перерисовка строки — пока идёт набор, если пришли сообщения (очередь
pending), строка стирается, печатаются сообщения, затем промпт и
текущий буфер перерисовываются (набор можно продолжить или стереть).

Инкрементальный ввод: печатаемые символы дописываются на месте,
Backspace в конце строки гасит последний символ, Backspace на пустой
строке молчит — мерцания нет. Перерисовка (история Up/Down, вставка
или удаление в середине, граница переноса) строку НЕ стирает: промпт
и общий префикс остаются на экране, переписывается только
изменившийся хвост, остаток гасит '\\x1b[J'. Полное стирание области
(подъём курсора + '\\r\\x1b[J') — только когда строка уходит с экрана:
отправка в chatting, входящее сообщение во время набора, список
кандидатов Tab. Перенос строк: длинная строка занимает несколько
физических строк; стирание области всегда полное, поэтому
дублирования текста нет, а Backspace/стрелки корректно «возвращаются»
на предыдущую строку. Ширина считается по символам len() (кириллица
= 1; редкие широкие символы — best effort).
"""

import queue
import shutil
import sys
import time


def _term_width():
    """Ширина терминала в символах (фолбэк 80 при недоступности)."""
    try:
        return max(20, shutil.get_terminal_size().columns)
    except (OSError, ValueError):
        return 80


class _EditBuffer:
    """Состояние буфера ввода: символы, курсор, индекс истории.

    initial (п187.2) — начальное содержимое: строка предзаполнена
    (режим набора аргументов, подстановка текста /edit), курсор в
    конце — правки и Backspace доступны."""

    def __init__(self, history, initial=None):
        self.buf = list(initial or ())
        self.pos = len(self.buf)
        self.hi = len(history or ())


class _EditRender:
    """Состояние отрисовки: нарисованная на экране строка prompt+buf,
    её длина, курсор (строка/колонка), число физических строк,
    занятых областью ввода."""

    def __init__(self, width):
        self.width = width
        self.shown = ''         # строка prompt+buf, нарисованная на экране
        self.shown_len = 0      # её длина (== len(shown))
        self.cur_row = 0        # визуальная строка курсора внутри области ввода
        self.cur_col = 0        # колонка курсора
        self.area_rows = 1      # физических строк занята область ввода


def _visual(render, total):
    """(row, col) курсора после записи total символов (переносы).

    Учтён «отложенный перенос»: на границе ширины курсор
    остаётся на последней колонке предыдущей строки.
    """
    if total == 0:
        return 0, 0
    row, col = divmod(total, render.width)
    if col == 0 and row > 0:
        return row - 1, render.width - 1
    return row, col


def _move_to(render, row, col):
    """Переместить курсор в (row, col) относительными кодами.

    Дельты считаются от учтённой позиции, поэтому перемещение
    верно и если абсолютная привязка области устарела.
    """
    if (row, col) == (render.cur_row, render.cur_col):
        return                      # уже на месте — тишина
    seq = []
    if row > render.cur_row:
        seq.append(f'\x1b[{row - render.cur_row}B')
    elif row < render.cur_row:
        seq.append(f'\x1b[{render.cur_row - row}A')
    seq.append('\r')
    if col:
        seq.append(f'\x1b[{col}C')
    sys.stdout.write(''.join(seq))
    sys.stdout.flush()
    render.cur_row, render.cur_col = row, col


def _erase_area(render):
    """Подняться к началу области ввода и стереть её целиком.

    '\\r' возвращает только к началу ТЕКУЩЕЙ физической строки —
    при переносе длинного текста этого мало: старый текст остался
    бы и новый дописался бы поверх (дублирование). Поэтому
    курсор сначала возвращается к концу нарисованного (иначе при
    курсоре в середине стёрлась бы не та строка), затем подъём
    на area_rows-1 вверх и стирание до конца экрана ('\\x1b[J'):
    ниже промпта своего ничего нет.

    Flush здесь СОЗНАТЕЛЬНО не делается: вызывающий сразу пишет
    новый контент (промпт+буфер, сообщение, список кандидатов)
    и делает flush один раз — стирание и перепечатка происходят
    в одном кадре, без видимого «стерлось → напечаталось».
    """
    _move_to(render, *_visual(render, render.shown_len))    # курсор — к концу контента
    if render.area_rows > 1:
        sys.stdout.write(f'\x1b[{render.area_rows - 1}A')
    sys.stdout.write('\r\x1b[J')
    render.shown = ''
    render.shown_len = 0
    render.cur_row = 0
    render.cur_col = 0
    render.area_rows = 1


def _redraw(prompt, buffer, render):
    """Перерисовка с сохранением промпта: переписать только хвост.

    Старая (shown) и новая (prompt+buf) строки имеют общий
    префикс — промпт и совпавшие символы НЕ стираются: курсор
    встаёт в точку первого отличия, хвост новой строки пишется
    поверх старого, '\\x1b[J' гасит остаток строки и всё ниже
    (ниже области ввода своего ничего нет — включая старые
    строки переноса). Поэтому Up/Down истории и вставки в
    середине меняют строку без «стирание → перепечатка».
    """
    new = prompt + ''.join(buffer.buf)
    pos = 0
    lim = min(len(render.shown), len(new))
    while pos < lim and render.shown[pos] == new[pos]:
        pos += 1
    _move_to(render, *_visual(render, pos))             # курсор — в точку отличия
    sys.stdout.write(new[pos:])          # хвост поверх старого
    sys.stdout.write('\x1b[J')         # остаток строки и всё ниже
    sys.stdout.flush()
    render.shown = new
    render.shown_len = len(new)
    render.area_rows = max(1, -(-render.shown_len // render.width))
    # курсор встал естественно после контента; затем на pos
    render.cur_row, render.cur_col = _visual(render, render.shown_len)
    _move_to(render, *_visual(render, len(prompt) + buffer.pos))


def _flush_pending(pending, prompt, buffer, render):
    """Если в pending есть строки — стереть строку, напечатать их."""
    if pending is None:
        return False
    msgs = []
    while True:
        try:
            msgs.append(pending.get_nowait())
        except queue.Empty:
            break
    if not msgs:
        return False
    _erase_area(render)                  # стираем промпт и набранный текст
    for msg in msgs:
        sys.stdout.write(msg)
        sys.stdout.write('\n')
    sys.stdout.flush()
    _redraw(prompt, buffer, render)          # промпт + сохранённый буфер
    return True


def _do_complete(completer, buffer, render):
    """Tab-дополнение: подстановка кандидата, общее продолжение,
    список. Перенос дословный из read_line (do_complete)."""
    if completer is None:
        return
    text = ''.join(buffer.buf)
    # границы слова под курсором: [i, j)
    i = buffer.pos
    while i > 0 and text[i - 1] != ' ':
        i -= 1
    j = buffer.pos
    while j < len(text) and text[j] != ' ':
        j += 1
    result = completer(before=text[:i], word=text[i:j])
    # колбэк может вернуть кортеж (кандидаты, подсказка): если
    # кандидатов нет, подсказка объясняет почему (пустой реестр)
    hint = None
    if isinstance(result, tuple):
        matches, hint = result
    else:
        matches = result
    if not matches:
        if hint:
            # стираем ввод и печатаем подсказку на его месте
            _erase_area(render)
            sys.stdout.write(hint + '\n')
            sys.stdout.flush()
        return
    word = text[i:j]
    if len(matches) == 1:
        # уникальное совпадение → подставить кандидат и пробел в конец
        del buffer.buf[i:j]
        buffer.buf[i:i] = list(matches[0] + ' ')
        buffer.pos = i + len(matches[0]) + 1
        return
    # общее продолжение + список кандидатов (как в gdb)
    common = matches[0]
    for match in matches[1:]:
        while not match.startswith(common):
            common = common[:-1]
    if len(common) > len(word):
        del buffer.buf[i:j]
        buffer.buf[i:i] = list(common)
        buffer.pos = i + len(common)
    # стираем перенесённую строку ввода и печатаем список на её
    # месте; сам ввод перерисуется ниже (в основном цикле)
    _erase_area(render)
    sys.stdout.write('  '.join(matches) + '\n')
    sys.stdout.flush()


def _finish_line(erase_on_enter, buffer, history, render):
    """Enter: завершить строку — перенос дословный из read_line.

    erase_on_enter (chatting): строка «промпт + текст» (вместе
    с переносами) стирается, и следующий вывод (отправленное
    сообщение) встаёт на её место; иначе (REPL) — обычный
    перевод строки, эхо команд остаётся.
    """
    if erase_on_enter:
        _erase_area(render)
    else:
        sys.stdout.write('\n')
        sys.stdout.flush()
    line = ''.join(buffer.buf)
    if (history is not None and line
            and (not history or history[-1] != line)):
        history.append(line)
    return line


def _backspace_key(prompt, buffer, render):
    """Backspace — перенос дословный из read_line (continue
    основного цикла заменён на return)."""
    if buffer.pos == 0:
        return      # стирать нечего — тишина, без перерисовки
    # конец строки и курсор строго внутри строки терминала:
    # гасим последний символ на месте — без мерцания. На
    # границе переноса (остаток 0 или 1) — перерисовка
    # хвоста: там '\b' неоднозначен.
    if (buffer.pos == len(buffer.buf)
            and render.shown_len == len(prompt) + len(buffer.buf)
            and (len(prompt) + len(buffer.buf)) % render.width not in (0, 1)):
        sys.stdout.write('\b\x1b[K')
        sys.stdout.flush()
        render.shown = render.shown[:-1]
        render.shown_len -= 1
        render.area_rows = max(1, -(-render.shown_len // render.width))
        render.cur_row, render.cur_col = _visual(render, render.shown_len)
        del buffer.buf[buffer.pos - 1]
        buffer.pos -= 1
        return
    del buffer.buf[buffer.pos - 1]
    buffer.pos -= 1
    _redraw(prompt, buffer, render)


def _nav_key(ch2, buffer, history):
    """Одна клавиша расширенного кода: история/курсор/Delete —
    перенос дословный из read_line."""
    if ch2 == 'H':                      # Up — история назад
        buffer.hi = min(buffer.hi, len(history or ()))
        if buffer.hi > 0:
            buffer.hi -= 1
            buffer.buf = list(history[buffer.hi])
            buffer.pos = len(buffer.buf)
    elif ch2 == 'P':                    # Down — история вперёд
        buffer.hi += 1
        if buffer.hi >= len(history or ()):    # в конце — пустая строка
            buffer.buf = []
            buffer.pos = 0
        else:
            buffer.buf = list(history[buffer.hi])
            buffer.pos = len(buffer.buf)
    elif ch2 == 'K':                     # Left
        buffer.pos = max(0, buffer.pos - 1)
    elif ch2 == 'M':                     # Right
        buffer.pos = min(len(buffer.buf), buffer.pos + 1)
    elif ch2 == 'G':                     # Home
        buffer.pos = 0
    elif ch2 == 'O':                     # End
        buffer.pos = len(buffer.buf)
    elif ch2 == 'S' and buffer.pos < len(buffer.buf):  # Delete
        del buffer.buf[buffer.pos]


def _extended_key(ch, buffer, render, prompt, history):
    """Расширенный код (стрелки и пр.) — перенос дословный из
    read_line."""
    import msvcrt
    ch2 = msvcrt.getwch()
    if ch != '\xe0':
        return
    old = (tuple(buffer.buf), buffer.pos)
    _nav_key(ch2, buffer, history)
    if (tuple(buffer.buf), buffer.pos) == old:
        return          # ничего не изменилось — тишина
    if ch2 in 'HPS':
        # история Up/Down и Delete меняют содержимое —
        # перерисовка ('K' — это Left, не история!)
        _redraw(prompt, buffer, render)
    else:
        # Left/Right/Home/End — только сдвиг курсора
        _move_to(render, *_visual(render, len(prompt) + buffer.pos))


def _type_char(ch, prompt, buffer, render):
    """Обычная печатаемая клавиша — перенос дословный из
    read_line."""
    if (buffer.pos == len(buffer.buf) and render.shown_len == len(prompt) + len(buffer.buf)):
        # дописать символ на месте — без стирания строки
        sys.stdout.write(ch)
        sys.stdout.flush()
        render.shown += ch
        render.shown_len += 1
        render.area_rows = max(1, -(-render.shown_len // render.width))
        render.cur_row, render.cur_col = _visual(render, render.shown_len)
        buffer.buf.append(ch)
        buffer.pos += 1
    else:
        # вставка в середине — сдвиг хвоста, полная перерисовка
        buffer.buf.insert(buffer.pos, ch)
        buffer.pos += 1
        _redraw(prompt, buffer, render)


class MsvcrtEditor:
    """Построчный редактор через msvcrt.getwch() (опрос через kbhit).

    read_line(prompt, completer, history, pending, erase_on_enter):
      * completer(before, word) -> список кандидатов, None или кортеж
        (кандидаты, подсказка) по Tab — при пустом списке подсказка
        печатается вместо тишины;
      * history — список строк (Up/Down, дедупликация при Enter);
      * pending — queue.Queue с асинхронными строками: если непуст —
        строка стирается, строки печатаются, буфер сохраняется (chatting);
      * erase_on_enter — True (chatting): после Enter строка «промпт +
        текст» стирается, и следующий вывод встаёт на её место.
    read_line_seeded(prompt, initial, completer, pending, erase_on_enter)
        — п187.2: вариант для режима набора аргументов chatting:
        начальное содержимое буфера initial (подстановка текста /edit,
        решение 5), истории нет (решение 4); отдельный метод — сигнатура
        read_line уже на потолке max-args.
    Бросает EOFError (Ctrl+D на пустой строке), KeyboardInterrupt (Ctrl+C).
    """

    def read_line(self, prompt, completer=None, history=None, pending=None,
                  erase_on_enter=False):
        """read_line: строка ввода Windows (msvcrt): Tab, история, pending."""
        return self._run((prompt, _EditBuffer(history),
                          _EditRender(_term_width())),
                         completer, history, pending, erase_on_enter)

    def read_line_seeded(self, prompt, initial='', completer=None,
                         pending=None, erase_on_enter=False):
        """read_line_seeded: строка ввода с начальным содержимым буфера
        (п187.2): initial предзаполнен (курсор в конце — правки
        доступны), истории нет, Tab/pending как в read_line."""
        return self._run((prompt, _EditBuffer(None, initial),
                          _EditRender(_term_width())),
                         completer, None, pending, erase_on_enter)

    def _run(self, st, completer, history, pending, erase_on_enter):
        """Цикл строки ввода (п187.2: вынесен из read_line — общий для
        read_line и read_line_seeded; st — (промпт, буфер, состояние
        отрисовки))."""
        import msvcrt
        prompt, buffer, render = st

        _redraw(prompt, buffer, render)
        while True:
            if _flush_pending(pending, prompt, buffer, render):
                continue
            if not msvcrt.kbhit():
                time.sleep(0.02)
                continue
            ch = msvcrt.getwch()
            if ch in ('\r', '\n'):
                return _finish_line(erase_on_enter, buffer, history, render)
            if ch == '\x03':  # Ctrl+C
                sys.stdout.write('^C\n')
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == '\x04':  # Ctrl+D
                if not buffer.buf:
                    sys.stdout.write('\n')
                    sys.stdout.flush()
                    raise EOFError
                continue
            if ch == '\t':
                _do_complete(completer, buffer, render)
                _redraw(prompt, buffer, render)
                continue
            if ch == '\x08':  # Backspace
                _backspace_key(prompt, buffer, render)
                continue
            if ch == '\x1b':  # Esc
                continue
            if ch in ('\x00', '\xe0'):  # расширенные коды (стрелки и пр.)
                _extended_key(ch, buffer, render, prompt, history)
                continue
            _type_char(ch, prompt, buffer, render)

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


def _visual(r, total):
    """(row, col) курсора после записи total символов (переносы).

    Учтён «отложенный перенос»: на границе ширины курсор
    остаётся на последней колонке предыдущей строки.
    """
    if total == 0:
        return 0, 0
    row, col = divmod(total, r.width)
    if col == 0 and row > 0:
        return row - 1, r.width - 1
    return row, col


def _move_to(r, row, col):
    """Переместить курсор в (row, col) относительными кодами.

    Дельты считаются от учтённой позиции, поэтому перемещение
    верно и если абсолютная привязка области устарела.
    """
    if (row, col) == (r.cur_row, r.cur_col):
        return                      # уже на месте — тишина
    seq = []
    if row > r.cur_row:
        seq.append(f'\x1b[{row - r.cur_row}B')
    elif row < r.cur_row:
        seq.append(f'\x1b[{r.cur_row - row}A')
    seq.append('\r')
    if col:
        seq.append(f'\x1b[{col}C')
    sys.stdout.write(''.join(seq))
    sys.stdout.flush()
    r.cur_row, r.cur_col = row, col


def _erase_area(r):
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
    _move_to(r, *_visual(r, r.shown_len))    # курсор — к концу контента
    if r.area_rows > 1:
        sys.stdout.write(f'\x1b[{r.area_rows - 1}A')
    sys.stdout.write('\r\x1b[J')
    r.shown = ''
    r.shown_len = 0
    r.cur_row = 0
    r.cur_col = 0
    r.area_rows = 1


def _redraw(prompt, b, r):
    """Перерисовка с сохранением промпта: переписать только хвост.

    Старая (shown) и новая (prompt+buf) строки имеют общий
    префикс — промпт и совпавшие символы НЕ стираются: курсор
    встаёт в точку первого отличия, хвост новой строки пишется
    поверх старого, '\\x1b[J' гасит остаток строки и всё ниже
    (ниже области ввода своего ничего нет — включая старые
    строки переноса). Поэтому Up/Down истории и вставки в
    середине меняют строку без «стирание → перепечатка».
    """
    new = prompt + ''.join(b.buf)
    p = 0
    lim = min(len(r.shown), len(new))
    while p < lim and r.shown[p] == new[p]:
        p += 1
    _move_to(r, *_visual(r, p))             # курсор — в точку отличия
    sys.stdout.write(new[p:])          # хвост поверх старого
    sys.stdout.write('\x1b[J')         # остаток строки и всё ниже
    sys.stdout.flush()
    r.shown = new
    r.shown_len = len(new)
    r.area_rows = max(1, -(-r.shown_len // r.width))
    # курсор встал естественно после контента; затем на pos
    r.cur_row, r.cur_col = _visual(r, r.shown_len)
    _move_to(r, *_visual(r, len(prompt) + b.pos))


def _flush_pending(pending, prompt, b, r):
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
    _erase_area(r)                  # стираем промпт и набранный текст
    for msg in msgs:
        sys.stdout.write(msg)
        sys.stdout.write('\n')
    sys.stdout.flush()
    _redraw(prompt, b, r)          # промпт + сохранённый буфер
    return True


def _do_complete(completer, b, r):
    """Tab-дополнение: подстановка кандидата, общее продолжение,
    список. Перенос дословный из read_line (do_complete)."""
    if completer is None:
        return
    s = ''.join(b.buf)
    # границы слова под курсором: [i, j)
    i = b.pos
    while i > 0 and s[i - 1] != ' ':
        i -= 1
    j = b.pos
    while j < len(s) and s[j] != ' ':
        j += 1
    result = completer(before=s[:i], word=s[i:j])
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
            _erase_area(r)
            sys.stdout.write(hint + '\n')
            sys.stdout.flush()
        return
    word = s[i:j]
    if len(matches) == 1:
        # уникальное совпадение → подставить кандидат и пробел в конец
        del b.buf[i:j]
        b.buf[i:i] = list(matches[0] + ' ')
        b.pos = i + len(matches[0]) + 1
        return
    # общее продолжение + список кандидатов (как в gdb)
    common = matches[0]
    for match in matches[1:]:
        while not match.startswith(common):
            common = common[:-1]
    if len(common) > len(word):
        del b.buf[i:j]
        b.buf[i:i] = list(common)
        b.pos = i + len(common)
    # стираем перенесённую строку ввода и печатаем список на её
    # месте; сам ввод перерисуется ниже (в основном цикле)
    _erase_area(r)
    sys.stdout.write('  '.join(matches) + '\n')
    sys.stdout.flush()


def _finish_line(erase_on_enter, b, history, r):
    """Enter: завершить строку — перенос дословный из read_line.

    erase_on_enter (chatting): строка «промпт + текст» (вместе
    с переносами) стирается, и следующий вывод (отправленное
    сообщение) встаёт на её место; иначе (REPL) — обычный
    перевод строки, эхо команд остаётся.
    """
    if erase_on_enter:
        _erase_area(r)
    else:
        sys.stdout.write('\n')
        sys.stdout.flush()
    line = ''.join(b.buf)
    if (history is not None and line
            and (not history or history[-1] != line)):
        history.append(line)
    return line


def _backspace_key(prompt, b, r):
    """Backspace — перенос дословный из read_line (continue
    основного цикла заменён на return)."""
    if b.pos == 0:
        return      # стирать нечего — тишина, без перерисовки
    # конец строки и курсор строго внутри строки терминала:
    # гасим последний символ на месте — без мерцания. На
    # границе переноса (остаток 0 или 1) — перерисовка
    # хвоста: там '\b' неоднозначен.
    if (b.pos == len(b.buf)
            and r.shown_len == len(prompt) + len(b.buf)
            and (len(prompt) + len(b.buf)) % r.width not in (0, 1)):
        sys.stdout.write('\b\x1b[K')
        sys.stdout.flush()
        r.shown = r.shown[:-1]
        r.shown_len -= 1
        r.area_rows = max(1, -(-r.shown_len // r.width))
        r.cur_row, r.cur_col = _visual(r, r.shown_len)
        del b.buf[b.pos - 1]
        b.pos -= 1
        return
    del b.buf[b.pos - 1]
    b.pos -= 1
    _redraw(prompt, b, r)


def _nav_key(ch2, b, history):
    """Одна клавиша расширенного кода: история/курсор/Delete —
    перенос дословный из read_line."""
    if ch2 == 'H':                      # Up — история назад
        b.hi = min(b.hi, len(history or ()))
        if b.hi > 0:
            b.hi -= 1
            b.buf = list(history[b.hi])
            b.pos = len(b.buf)
    elif ch2 == 'P':                    # Down — история вперёд
        b.hi += 1
        if b.hi >= len(history or ()):    # в конце — пустая строка
            b.buf = []
            b.pos = 0
        else:
            b.buf = list(history[b.hi])
            b.pos = len(b.buf)
    elif ch2 == 'K':                     # Left
        b.pos = max(0, b.pos - 1)
    elif ch2 == 'M':                     # Right
        b.pos = min(len(b.buf), b.pos + 1)
    elif ch2 == 'G':                     # Home
        b.pos = 0
    elif ch2 == 'O':                     # End
        b.pos = len(b.buf)
    elif ch2 == 'S' and b.pos < len(b.buf):  # Delete
        del b.buf[b.pos]


def _extended_key(ch, b, r, prompt, history):
    """Расширенный код (стрелки и пр.) — перенос дословный из
    read_line."""
    import msvcrt
    ch2 = msvcrt.getwch()
    if ch != '\xe0':
        return
    old = (tuple(b.buf), b.pos)
    _nav_key(ch2, b, history)
    if (tuple(b.buf), b.pos) == old:
        return          # ничего не изменилось — тишина
    if ch2 in 'HPS':
        # история Up/Down и Delete меняют содержимое —
        # перерисовка ('K' — это Left, не история!)
        _redraw(prompt, b, r)
    else:
        # Left/Right/Home/End — только сдвиг курсора
        _move_to(r, *_visual(r, len(prompt) + b.pos))


def _type_char(ch, prompt, b, r):
    """Обычная печатаемая клавиша — перенос дословный из
    read_line."""
    if (b.pos == len(b.buf) and r.shown_len == len(prompt) + len(b.buf)):
        # дописать символ на месте — без стирания строки
        sys.stdout.write(ch)
        sys.stdout.flush()
        r.shown += ch
        r.shown_len += 1
        r.area_rows = max(1, -(-r.shown_len // r.width))
        r.cur_row, r.cur_col = _visual(r, r.shown_len)
        b.buf.append(ch)
        b.pos += 1
    else:
        # вставка в середине — сдвиг хвоста, полная перерисовка
        b.buf.insert(b.pos, ch)
        b.pos += 1
        _redraw(prompt, b, r)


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
        prompt, b, r = st

        _redraw(prompt, b, r)
        while True:
            if _flush_pending(pending, prompt, b, r):
                continue
            if not msvcrt.kbhit():
                time.sleep(0.02)
                continue
            ch = msvcrt.getwch()
            if ch in ('\r', '\n'):
                return _finish_line(erase_on_enter, b, history, r)
            if ch == '\x03':  # Ctrl+C
                sys.stdout.write('^C\n')
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == '\x04':  # Ctrl+D
                if not b.buf:
                    sys.stdout.write('\n')
                    sys.stdout.flush()
                    raise EOFError
                continue
            if ch == '\t':
                _do_complete(completer, b, r)
                _redraw(prompt, b, r)
                continue
            if ch == '\x08':  # Backspace
                _backspace_key(prompt, b, r)
                continue
            if ch == '\x1b':  # Esc
                continue
            if ch in ('\x00', '\xe0'):  # расширенные коды (стрелки и пр.)
                _extended_key(ch, b, r, prompt, history)
                continue
            _type_char(ch, prompt, b, r)

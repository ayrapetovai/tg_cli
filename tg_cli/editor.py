"""Редактор строки ввода на msvcrt (Windows-консоль).

Один редактор для REPL и режима chatting: редактируемый буфер,
Tab-дополнение (колбэк), история (стрелки Up/Down) и асинхронная
перерисовка строки — пока идёт набор, если пришли сообщения (очередь
pending), строка стирается, печатаются сообщения, затем промпт и
текущий буфер перерисовываются (набор можно продолжить или стереть).

Инкрементальный ввод: печатаемые символы дописываются на месте (без
стирания строки), Backspace в конце строки гасит последний символ —
мерцания нет. Полная перерисовка (стереть область ввода: подъём
курсора + '\\x1b[J') случается только при смене раскладки: вставка или
удаление в середине, история, Tab, входящее сообщение, граница
переноса. Перенос строк: длинная строка занимает несколько физических
строк; стирание области всегда полное, поэтому дублирования текста нет,
а Backspace/стрелки корректно «возвращаются» на предыдущую строку.
Ширина считается по символам len() (кириллица = 1; редкие широкие
символы — best effort).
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
    Бросает EOFError (Ctrl+D на пустой строке), KeyboardInterrupt (Ctrl+C).
    """

    def read_line(self, prompt, completer=None, history=None, pending=None,
                  erase_on_enter=False):
        import msvcrt

        buf = []
        pos = 0
        hi = len(history or ())
        width = _term_width()
        # состояние отрисовки — для инкрементального ввода
        shown_len = 0     # сколько символов prompt+buf нарисовано
        cur_row = 0       # визуальная строка курсора внутри области ввода
        cur_col = 0       # колонка курсора
        area_rows = 1     # физических строк занята область ввода

        def visual(total):
            """(row, col) курсора после записи total символов (переносы).

            Учтён «отложенный перенос»: на границе ширины курсор
            остаётся на последней колонке предыдущей строки.
            """
            if total == 0:
                return 0, 0
            row, col = divmod(total, width)
            if col == 0 and row > 0:
                return row - 1, width - 1
            return row, col

        def move_to(row, col):
            """Переместить курсор в (row, col) относительными кодами.

            Дельты считаются от учтённой позиции, поэтому перемещение
            верно и если абсолютная привязка области устарела.
            """
            nonlocal cur_row, cur_col
            if (row, col) == (cur_row, cur_col):
                return                      # уже на месте — тишина
            seq = []
            if row > cur_row:
                seq.append(f'\x1b[{row - cur_row}B')
            elif row < cur_row:
                seq.append(f'\x1b[{cur_row - row}A')
            seq.append('\r')
            if col:
                seq.append(f'\x1b[{col}C')
            sys.stdout.write(''.join(seq))
            sys.stdout.flush()
            cur_row, cur_col = row, col

        def erase_area():
            """Подняться к началу области ввода и стереть её целиком.

            '\\r' возвращает только к началу ТЕКУЩЕЙ физической строки —
            при переносе длинного текста этого мало: старый текст остался
            бы и новый дописался бы поверх (дублирование). Поэтому
            курсор сначала возвращается к концу нарисованного (иначе при
            курсоре в середине стёрлась бы не та строка), затем подъём
            на area_rows-1 вверх и стирание до конца экрана ('\\x1b[J'):
            ниже промпта своего ничего нет.
            """
            nonlocal shown_len, cur_row, cur_col, area_rows
            move_to(*visual(shown_len))       # курсор — к концу контента
            if area_rows > 1:
                sys.stdout.write(f'\x1b[{area_rows - 1}A')
            sys.stdout.write('\r\x1b[J')
            sys.stdout.flush()
            shown_len = 0
            cur_row = 0
            cur_col = 0
            area_rows = 1

        def redraw():
            """Полная перерисовка: стереть область, напечатать prompt+buf,
            поставить курсор на pos."""
            nonlocal shown_len, cur_row, cur_col, area_rows
            erase_area()
            sys.stdout.write(prompt + ''.join(buf))
            shown_len = len(prompt) + len(buf)
            area_rows = max(1, -(-shown_len // width))
            # курсор встал естественно после контента; затем на pos
            cur_row, cur_col = visual(shown_len)
            move_to(*visual(len(prompt) + pos))

        def flush_pending():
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
            erase_area()                  # стираем промпт и набранный текст
            for m in msgs:
                sys.stdout.write(m)
                sys.stdout.write('\n')
            sys.stdout.flush()
            redraw()                      # промпт + сохранённый буфер
            return True

        def do_complete():
            nonlocal pos
            if completer is None:
                return
            s = ''.join(buf)
            # границы слова под курсором: [i, j)
            i = pos
            while i > 0 and s[i - 1] != ' ':
                i -= 1
            j = pos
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
                    erase_area()
                    sys.stdout.write(hint + '\n')
                    sys.stdout.flush()
                return
            word = s[i:j]
            if len(matches) == 1:
                # уникальное совпадение → подставить кандидат и пробел в конец
                del buf[i:j]
                buf[i:i] = list(matches[0] + ' ')
                pos = i + len(matches[0]) + 1
                return
            # общее продолжение + список кандидатов (как в gdb)
            common = matches[0]
            for m in matches[1:]:
                while not m.startswith(common):
                    common = common[:-1]
            if len(common) > len(word):
                del buf[i:j]
                buf[i:i] = list(common)
                pos = i + len(common)
            # стираем перенесённую строку ввода и печатаем список на её
            # месте; сам ввод перерисуется ниже (в основном цикле)
            erase_area()
            sys.stdout.write('  '.join(matches) + '\n')
            sys.stdout.flush()

        redraw()
        while True:
            if flush_pending():
                continue
            if not msvcrt.kbhit():
                time.sleep(0.02)
                continue
            ch = msvcrt.getwch()
            if ch in ('\r', '\n'):
                # erase_on_enter (chatting): строка «промпт + текст» (вместе
                # с переносами) стирается, и следующий вывод (отправленное
                # сообщение) встаёт на её место; иначе (REPL) — обычный
                # перевод строки, эхо команд остаётся
                if erase_on_enter:
                    erase_area()
                else:
                    sys.stdout.write('\n')
                    sys.stdout.flush()
                line = ''.join(buf)
                if (history is not None and line
                        and (not history or history[-1] != line)):
                    history.append(line)
                return line
            if ch == '\x03':  # Ctrl+C
                sys.stdout.write('^C\n')
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch == '\x04':  # Ctrl+D
                if not buf:
                    sys.stdout.write('\n')
                    sys.stdout.flush()
                    raise EOFError
                continue
            if ch == '\t':
                do_complete()
                redraw()
                continue
            if ch == '\x08':  # Backspace
                if pos > 0:
                    # конец строки и курсор строго внутри строки терминала:
                    # гасим последний символ на месте — без мерцания. На
                    # границе переноса (остаток 0 или 1) — полная
                    # перерисовка: там '\b' неоднозначен.
                    if (pos == len(buf)
                            and shown_len == len(prompt) + len(buf)
                            and (len(prompt) + len(buf)) % width not in (0, 1)):
                        sys.stdout.write('\b\x1b[K')
                        sys.stdout.flush()
                        shown_len -= 1
                        area_rows = max(1, -(-shown_len // width))
                        cur_row, cur_col = visual(shown_len)
                        del buf[pos - 1]
                        pos -= 1
                        continue
                    del buf[pos - 1]
                    pos -= 1
                redraw()
                continue
            if ch == '\x1b':  # Esc
                continue
            if ch in ('\x00', '\xe0'):  # расширенные коды (стрелки и пр.)
                ch2 = msvcrt.getwch()
                if ch == '\xe0':
                    old = (tuple(buf), pos)
                    if ch2 == 'H':                      # Up — история назад
                        hi = min(hi, len(history or ()))
                        if hi > 0:
                            hi -= 1
                            buf = list(history[hi])
                            pos = len(buf)
                    elif ch2 == 'P':                    # Down — история вперёд
                        hi += 1
                        if hi >= len(history or ()):    # в конце — пустая строка
                            buf = []
                            pos = 0
                        else:
                            buf = list(history[hi])
                            pos = len(buf)
                    elif ch2 == 'K':                     # Left
                        pos = max(0, pos - 1)
                    elif ch2 == 'M':                     # Right
                        pos = min(len(buf), pos + 1)
                    elif ch2 == 'G':                     # Home
                        pos = 0
                    elif ch2 == 'O':                     # End
                        pos = len(buf)
                    elif ch2 == 'S' and pos < len(buf):  # Delete
                        del buf[pos]
                    if (tuple(buf), pos) == old:
                        continue            # ничего не изменилось — тишина
                    if ch2 in 'HPS':
                        # история Up/Down и Delete меняют содержимое —
                        # перерисовка ('K' — это Left, не история!)
                        redraw()
                    else:
                        # Left/Right/Home/End — только сдвиг курсора
                        move_to(*visual(len(prompt) + pos))
                continue
            # обычная печатаемая клавиша
            if (pos == len(buf) and shown_len == len(prompt) + len(buf)):
                # дописать символ на месте — без стирания строки
                sys.stdout.write(ch)
                sys.stdout.flush()
                shown_len += 1
                area_rows = max(1, -(-shown_len // width))
                cur_row, cur_col = visual(shown_len)
                buf.append(ch)
                pos += 1
            else:
                # вставка в середине — сдвиг хвоста, полная перерисовка
                buf.insert(pos, ch)
                pos += 1
                redraw()

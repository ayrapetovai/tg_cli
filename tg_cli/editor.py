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
        shown = ''         # строка prompt+buf, нарисованная на экране
        shown_len = 0      # её длина (== len(shown))
        cur_row = 0        # визуальная строка курсора внутри области ввода
        cur_col = 0        # колонка курсора
        area_rows = 1      # физических строк занята область ввода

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

            Flush здесь СОЗНАТЕЛЬНО не делается: вызывающий сразу пишет
            новый контент (промпт+буфер, сообщение, список кандидатов)
            и делает flush один раз — стирание и перепечатка происходят
            в одном кадре, без видимого «стерлось → напечаталось».
            """
            nonlocal shown, shown_len, cur_row, cur_col, area_rows
            move_to(*visual(shown_len))       # курсор — к концу контента
            if area_rows > 1:
                sys.stdout.write(f'\x1b[{area_rows - 1}A')
            sys.stdout.write('\r\x1b[J')
            shown = ''
            shown_len = 0
            cur_row = 0
            cur_col = 0
            area_rows = 1

        def redraw():
            """Перерисовка с сохранением промпта: переписать только хвост.

            Старая (shown) и новая (prompt+buf) строки имеют общий
            префикс — промпт и совпавшие символы НЕ стираются: курсор
            встаёт в точку первого отличия, хвост новой строки пишется
            поверх старого, '\\x1b[J' гасит остаток строки и всё ниже
            (ниже области ввода своего ничего нет — включая старые
            строки переноса). Поэтому Up/Down истории и вставки в
            середине меняют строку без «стирание → перепечатка».
            """
            nonlocal shown, shown_len, cur_row, cur_col, area_rows
            new = prompt + ''.join(buf)
            p = 0
            lim = min(len(shown), len(new))
            while p < lim and shown[p] == new[p]:
                p += 1
            move_to(*visual(p))                # курсор — в точку отличия
            sys.stdout.write(new[p:])          # хвост поверх старого
            sys.stdout.write('\x1b[J')         # остаток строки и всё ниже
            sys.stdout.flush()
            shown = new
            shown_len = len(new)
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

        def finish_line():
            """Enter: завершить строку — перенос дословный из read_line.

            erase_on_enter (chatting): строка «промпт + текст» (вместе
            с переносами) стирается, и следующий вывод (отправленное
            сообщение) встаёт на её место; иначе (REPL) — обычный
            перевод строки, эхо команд остаётся.
            """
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

        def backspace_key():
            """Backspace — перенос дословный из read_line (continue
            основного цикла заменён на return)."""
            nonlocal pos, shown, shown_len, cur_row, cur_col, area_rows
            if pos == 0:
                return      # стирать нечего — тишина, без перерисовки
            # конец строки и курсор строго внутри строки терминала:
            # гасим последний символ на месте — без мерцания. На
            # границе переноса (остаток 0 или 1) — перерисовка
            # хвоста: там '\b' неоднозначен.
            if (pos == len(buf)
                    and shown_len == len(prompt) + len(buf)
                    and (len(prompt) + len(buf)) % width not in (0, 1)):
                sys.stdout.write('\b\x1b[K')
                sys.stdout.flush()
                shown = shown[:-1]
                shown_len -= 1
                area_rows = max(1, -(-shown_len // width))
                cur_row, cur_col = visual(shown_len)
                del buf[pos - 1]
                pos -= 1
                return
            del buf[pos - 1]
            pos -= 1
            redraw()

        def nav_key(ch2):
            """Одна клавиша расширенного кода: история/курсор/Delete —
            перенос дословный из read_line."""
            nonlocal buf, pos, hi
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

        def extended_key(ch):
            """Расширенный код (стрелки и пр.) — перенос дословный из
            read_line."""
            ch2 = msvcrt.getwch()
            if ch != '\xe0':
                return
            old = (tuple(buf), pos)
            nav_key(ch2)
            if (tuple(buf), pos) == old:
                return          # ничего не изменилось — тишина
            if ch2 in 'HPS':
                # история Up/Down и Delete меняют содержимое —
                # перерисовка ('K' — это Left, не история!)
                redraw()
            else:
                # Left/Right/Home/End — только сдвиг курсора
                move_to(*visual(len(prompt) + pos))

        def type_char(ch):
            """Обычная печатаемая клавиша — перенос дословный из
            read_line."""
            nonlocal pos, shown, shown_len, cur_row, cur_col, area_rows
            if (pos == len(buf) and shown_len == len(prompt) + len(buf)):
                # дописать символ на месте — без стирания строки
                sys.stdout.write(ch)
                sys.stdout.flush()
                shown += ch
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

        redraw()
        while True:
            if flush_pending():
                continue
            if not msvcrt.kbhit():
                time.sleep(0.02)
                continue
            ch = msvcrt.getwch()
            if ch in ('\r', '\n'):
                return finish_line()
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
                backspace_key()
                continue
            if ch == '\x1b':  # Esc
                continue
            if ch in ('\x00', '\xe0'):  # расширенные коды (стрелки и пр.)
                extended_key(ch)
                continue
            type_char(ch)

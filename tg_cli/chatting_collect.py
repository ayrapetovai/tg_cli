"""Режим набора аргументов команд chatting (п187) — вынесено из
commands_chatting.py (модуль на потолке C0302, п189): спеки обязательных
аргументов _INCHAT_ARG_SPECS, приглашения-накопления, TAB-дополнение
message_id из буфера сессии, подстановка текста для /edit, цикл
добора аргументов (решения владельца п187: пустая строка — дефолт или повтор;
Ctrl+C — отмена команды, сессия продолжается)."""

import sys


# п187.1: режим набора аргументов — спеки ОБЯЗАТЕЛЬНЫХ аргументов команд
# чата: команда -> кортеж (имя, тип, дефолт|None). Только обязательные
# (правило владельца: опциональные аргументы режима набора не триггерят —
# берётся значение по умолчанию). Типы: 'id' — целое, 'emoji' — непустое,
# 'text' — любая строка дословно. Дефолт — значение для пустой строки
# (решение 1; в текущем наборе дефолтов нет — механизм на будущее).
_INCHAT_ARG_SPECS = {
    'edit': (('message_id', 'id', None), ('text', 'text', None)),
    'delete': (('message_id', 'id', None),),
    'react': (('message_id', 'id', None), ('emoji', 'emoji', None)),
    'info': (('message_id', 'id', None),),
}


def _collect_prompt(name, spec, args, idx):
    """Приглашение режима набора аргументов: накапливает введённое —
    '(/edit message_id=123 text=) →' (пример владельца). Аргументы после
    текущего не показаны — появятся в следующих приглашениях."""
    parts = [f'/{name}']
    for j in range(idx):
        parts.append(f'{spec[j][0]}={args[j]}')
    parts.append(f'{spec[idx][0]}=')
    return '(' + ' '.join(parts) + ') →'


def _collect_id_completer(flow, name):
    """TAB-дополнение message_id в режиме набора (п187.2): кандидаты —
    id из ПОСЛЕДНИХ 10 записей буфера сессии, фильтр по префиксу
    набранного слова (механика подстановки — в редакторе). Источник
    (решение 3 + предложение п187.2; п189: /info — все, как /react):
    /edit и /delete — только свои сообщения (поле 'out' буфера);
    /react и /info — все. Пусто — подсказка (редактор печатает её
    вместо тишины)."""
    own = name in ('edit', 'delete')

    def complete(before, word):
        pool = [str(e['mid']) for e in list(flow.buf)[-10:]
                if e.get('mid') is not None
                and (not own or e.get('out'))]
        matches = [i for i in pool if i.startswith(word)]
        if matches:
            return matches
        if not pool:
            empty = 'Нет своих сообщений' if own else 'Нет сообщений'
            return ([], f'{empty} в буфере сессии — id берите из '
                        'ленты или /history')
        return ([], f'Нет id, начинающегося с «{word}»')

    return complete


def _collect_text_seed(flow, args):
    """Подстановка текста сообщения для /edit (решение 5, п187.2):
    текст редактируемого сообщения (message_id = args[0]) из буфера
    сессии — «как будто пользователь ввёл его сам» (легче исправить,
    чем набирать заново). В буфере нет (вытеснено лимитом / было до
    сессии) — None (без подстановки)."""
    if not args:
        return None
    mid = str(args[0])
    for e in flow.buf:
        if str(e.get('mid')) == mid:
            return e.get('text') or None
    return None


def _collect_read_line(flow, ui, prompt, completer=None, initial=None):
    """Строка ввода режима набора аргументов: тот же редактор, что и
    REPL (история отключена — решение 4: значения аргументов в ↑/↓ не
    попадают), pending — входящие перерисовывают строку как обычно;
    initial — предзаполнение буфера (read_line_seeded, п187.2),
    completer — TAB-дополнение id. Без редактора (input()): TAB и
    предзаполнение недоступны — текст печатается подсказкой.
    None — отмена команды (Ctrl+C / EOF; решение 2: сессия chatting
    продолжается)."""
    try:
        if flow.editor is not None:
            if initial is not None:
                return flow.editor.read_line_seeded(
                    prompt, initial, completer=completer,
                    pending=flow.pending, erase_on_enter=True)
            return flow.editor.read_line(prompt, completer=completer,
                                         history=None,
                                         pending=flow.pending,
                                         erase_on_enter=True)
        if initial:
            ui.dim('(предзаполнение недоступно без редактора; текст '
                   f'сообщения: {initial})')
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        sys.stdout.write('\n')
        return None


def _chatting_collect_args(flow, ui, name, given):
    """п187.1: режим набора аргументов — добор недостающих обязательных
    аргументов команды чата. Решения владельца: пустая строка — дефолт
    из спека (решение 1) или ошибка + повторное приглашение того же
    аргумента (решение 6); невалидное значение — ошибка + повтор;
    Ctrl+C / EOF — отмена (решение 2, возврат None).

    п187.2: TAB-дополнение message_id из буфера сессии (решение 3),
    подстановка текста редактируемого сообщения для /edit (решение 5).
    Значения уходят хендлеру списком — без склейки строки и повторного
    tokenize: текст дословно (кавычки не снимаются)."""
    spec = _INCHAT_ARG_SPECS[name]
    args = list(given)
    for idx in range(len(given), len(spec)):
        aname, atype, default = spec[idx]
        completer = None
        initial = None
        if atype == 'id':
            # TAB — id из последних 10 записей буфера (п187.2)
            completer = _collect_id_completer(flow, name)
        elif atype == 'text' and name == 'edit':
            # предзаполнение текстом редактируемого сообщения (решение 5)
            initial = _collect_text_seed(flow, args)
            if initial is None:
                ui.dim('(текст сообщения в буфере сессии не найден — '
                       'наберите текст вручную)')
        while True:
            line = _collect_read_line(flow, ui,
                                      _collect_prompt(name, spec, args,
                                                      idx),
                                      completer=completer,
                                      initial=initial)
            if line is None:
                return None                      # Ctrl+C / EOF — отмена
            val = line if atype == 'text' else line.strip()
            if not val.strip():                  # пустая строка
                if default is None:
                    ui.error(f'{aname}: значение не введено — '
                             'введите ещё раз')
                    continue
                val = default                    # решение 1: дефолт
            elif atype == 'id':                  # валидация по типу
                try:
                    int(val)
                except ValueError:
                    ui.error(f'{aname} должен быть целым числом, '
                             f'получено: {val!r} — введите ещё раз')
                    continue
            args.append(val)
            break
    return args

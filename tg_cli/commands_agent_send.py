"""Отправка через agent-сессию (п152, C0302: дословный перенос из
commands.py): typing/skip, кнопки/задержка, send/forward/pin/
send-later, export/backup/restore, media, send-poll, msg-op.
Слой: common. Ре-экспорт — commands.py (фасад).
"""

import json
import os
import re
import shutil
import tempfile
import time

from pathlib import Path

from .commands_common import (CommandError, _agent_out, _chat_and_rest,
                              _chat_id_arg, _int_arg, _pop_flag, _pop_opt,
                              md_to_html)
from .logging_setup import get_logger as _get_log

def _agent_typing(ctx, args, ui):
    """agent typing <chat> — индикатор «печатает…».

    Вызывается при взятии сообщения в работу (пока LLM генерирует
    ответ): индикатор виден несколько секунд, при затянувшейся
    обработке — повторным вызовом. Нет вызова — нет индикатора;
    wait/poll никогда не поднимают его сами (решение владельца,
    2026-12-17; поддержание — за демоном, см. agentd._typing_tick).
    """
    chat, rest = _chat_and_rest(ctx, args)
    if rest:
        raise CommandError('typing не принимает лишних аргументов')
    from . import agentd
    agentd.client_call(ctx.config, 'typing', {'chat': chat})
    _agent_out({'ok': True, 'chat_id': chat, 'action': 'typing',
                'note': 'индикатор виден несколько секунд'})


def _agent_skip(ctx, args, ui):
    """agent skip — «взяли в работу, но отвечать не будем»: гасим индикатор.

    Ставит метку ответа (ту же, что agent send, но без отправки
    сообщения) в памяти демона: окно «взято в работу, но не отвечено»
    закрывается — демон перестаёт продлевать «печатает…» (клиент сам
    гасит его через ~5 секунд; отмены действия в Bot API нет). Для
    случая «LLM видела сообщение, но решила не отвечать» — иначе
    индикатор тлел бы до потолка (120 с).
    """
    if args:
        raise CommandError('skip не принимает аргументов (см. help agent)')
    from . import agentd
    agentd.client_call(ctx.config, 'skip')
    _agent_out({'ok': True,
                'note': 'непрочитанные отмечены; индикатор погаснет'})


def _parse_buttons(spec):
    """'Метка=данные;Метка2' → inline_keyboard (один ряд кнопок).

    Разделитель — ';' (Telegram сам переносит кнопки); каждый элемент
    'метка' или 'метка=данные' (данные придут в inbox при нажатии;
    без '=' данные равны метке). Лимиты Bot API: текст и данные ≤ 64.
    """
    buttons = []
    for part in spec.split(';'):
        part = part.strip()
        if not part:
            continue
        if '=' in part:
            label, data = (x.strip() for x in part.split('=', 1))
        else:
            label, data = part, part
        if not label:
            raise CommandError('--buttons: пустая метка кнопки')
        buttons.append({'text': label[:64], 'callback_data': data[:64]})
    if not buttons:
        raise CommandError(
            '--buttons: нет ни одной кнопки (формат: Метка=данные;Метка2)')
    return {'inline_keyboard': [buttons]}


def _parse_reply_buttons(spec, one_time=False):
    """'Метка1;Метка2' → reply_keyboard (кнопки ВМЕСТО поля ввода).

    Нажатие шлёт ОБЫЧНОЕ текстовое сообщение — саму метку кнопки
    (у ReplyKeyboardButton нет callback_data: «данные» inline-кнопок
    здесь не поддерживаются, после '=' берётся только метка). Лимит
    Bot API: текст ≤ 64. one_time — клавиатура исчезнет после первого
    нажатия.
    """
    buttons = []
    for part in spec.split(';'):
        part = part.strip()
        if not part:
            continue
        label = part.split('=', 1)[0].strip()
        if not label:
            raise CommandError('--reply-buttons: пустая метка кнопки')
        buttons.append({'text': label[:64]})
    if not buttons:
        raise CommandError(
            '--reply-buttons: нет ни одной кнопки (формат: Метка1;Метка2)')
    kb = {'keyboard': [buttons], 'resize_keyboard': True}
    if one_time:
        kb['one_time_keyboard'] = True
    return kb


def _parse_delay(spec):
    """'30'/'30s'/'10m'/'2.5h' → секунды; число без суффикса — секунды.

    Потолок — неделя (задержки длиннее обычно опечатка).
    """
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(s|m|h)?',
                         str(spec).strip().lower())
    if not match:
        raise CommandError(
            f'Не поняла задержку: {spec!r} (формат: 30, 30s, 10m, 2h)')
    secs = (float(match.group(1))
            * {'s': 1, 'm': 60, 'h': 3600}[match.group(2) or 's'])
    if secs <= 0:
        raise CommandError('Задержка должна быть больше нуля')
    if secs > 7 * 86400:
        raise CommandError('Задержка не больше недели')
    return secs


def _buttons_markup(ctx, buttons_spec, reply_buttons_spec, one_time):
    """Кнопки (--buttons / --reply-buttons) → JSON reply_markup.

    Проверки дословно из _send_kwargs: взаимоисключение двух
    спецификаторов и бот-режим (user-аккаунт нажатия кнопок не
    получает; пустой спецификатор — ошибка парсинга, а не пропуск).
    """
    if buttons_spec is not None and reply_buttons_spec is not None:
        raise CommandError(
            '--buttons и --reply-buttons одновременно не бывают '
            '(два reply_markup не склеиваются)')
    if hasattr(ctx.api, 'download_message'):
        raise CommandError(
            '--buttons и --reply-buttons доступны только в бот-режиме '
            '(user-аккаунт не получает нажатия кнопок)')
    kb = (_parse_buttons(buttons_spec) if buttons_spec is not None
          else _parse_reply_buttons(reply_buttons_spec, one_time))
    return json.dumps(kb, ensure_ascii=False)


def _send_kwargs(ctx, args, allow_in=False):
    """Разбор аргументов send/send-later: (chat, text, kwargs, delay).

    kwargs — аргументы для api.send_message (reply_to, silent + доп.
    поля parse_mode/reply_markup); delay — строка --in (забирается
    только при allow_in, иначе None).
    """
    if not allow_in and any(arg == '--in' or arg.startswith('--in=')
                            for arg in args):
        raise CommandError('--in принимает только send-later '
                           '(отложенная отправка)')
    args, silent = _pop_flag(args, ('--silent',))
    args, md = _pop_flag(args, ('--md',))
    args, no_md = _pop_flag(args, ('--no-md',))
    if md and no_md:
        raise CommandError('--md и --no-md одновременно не бывают')
    args, buttons_spec = _pop_opt(args, '--buttons')
    args, reply_buttons_spec = _pop_opt(args, '--reply-buttons')
    args, one_time = _pop_flag(args, ('--one-time',))
    args, reply_to = _pop_opt(args, '--reply-to')
    delay = None
    if allow_in:
        args, delay = _pop_opt(args, '--in')
    chat, rest = _chat_and_rest(ctx, args)
    text = ' '.join(rest)
    if not text.strip():
        raise CommandError('Пустой текст сообщения')
    kwargs = {'reply_to': (_int_arg([reply_to], 0, '--reply-to')
                           if reply_to else None),
              'silent': silent}
    # markdown по умолчанию (конфиг send_md, default true — решение
    # владельца, 2026-12-17): --md форсирует конвертацию, --no-md —
    # литеральный текст
    # markdown → HTML-сущности; Bot API получает parse_mode=HTML,
    # UserApi мапит его в html-режим Telethon (см. user_api.send_message).
    if (not no_md) and (md or ctx.config.send_md):
        text = md_to_html(text)
        kwargs['parse_mode'] = 'HTML'
    if buttons_spec is not None or reply_buttons_spec is not None:
        kwargs['reply_markup'] = _buttons_markup(
            ctx, buttons_spec, reply_buttons_spec, one_time)
    return chat, text, kwargs, delay


def _agent_send(ctx, args, ui):
    """agent send <chat_id> <текст...> [--reply-to ID] [--silent] [--md]
    [--no-md] [--buttons "Метка=данные;..."] [--reply-buttons "Метка1;Метка2"
    [--one-time]].

    Markdown-разметка конвертируется по умолчанию (конфиг send_md,
    default true): --md форсирует конвертацию, --no-md — литеральный
    текст. Отправляет демон (сокет-команда send); квитанция — как раньше.
    """
    chat, text, kwargs, _ = _send_kwargs(ctx, args)
    from . import agentd
    resp = agentd.client_call(ctx.config, 'send',
                              {'chat': chat, 'text': text, 'kwargs': kwargs})
    _get_log().info('отправка: chat=%s mid=%s',
                    chat, resp.get('message_id'))
    _agent_out({'ok': True, 'chat_id': chat,
                'message_id': resp.get('message_id'),
                'date': resp.get('date'),
                'text': resp.get('text')})


def _agent_forward(ctx, args, ui, mode):
    """agent forward|copy <куда> <откуда> <message_id>.

    forward — пересылка (с шапкой «Forwarded from …»); copy —
    copyMessage: без шапки, сообщение выглядит заново отправленным
    (только bot-режим; в user-режиме copy отказывает — это метод
    Bot API). Отправляет демон (сокет-команда forward). Квитанция:
    {ok, mode, chat_id, message_id, date}.
    """
    if len(args) < 3:
        raise CommandError(f'Использование: agent {mode} <куда> <откуда> '
                           '<message_id>')
    if mode == 'copy' and hasattr(ctx.api, 'download_message'):
        raise CommandError(
            'copy в user-режиме недоступен — copyMessage это метод '
            'Bot API; используй forward')
    to, frm = args[0], args[1]
    mid = _int_arg(args, 2, 'message_id')
    from . import agentd
    resp = agentd.client_call(ctx.config, 'forward',
                              {'mode': mode, 'to': to, 'from': frm,
                               'mid': mid})
    _get_log().info('%s: from=%s to=%s mid=%s', mode, frm, to, mid)
    _agent_out({'ok': True, 'mode': mode, 'chat_id': to,
                'message_id': resp.get('message_id'),
                'date': resp.get('date')})


def _agent_pin(ctx, args, ui, mode):
    """agent pin <chat_id> <message_id> [--silent] |
    agent unpin <chat_id> <message_id> | agent unpin <chat_id> --all |
    agent pinned <chat_id>.

    Закрепить/открепить сообщение (pinChatMessage /
    unpinChatMessage / unpinAllChatMessages); pinned — самое свежее
    закреплённое (getChat.pinned_message; Bot API полного списка не
    отдаёт). User-режим — через Telethon (реализация есть; в этой
    среде Telethon не установлен, на живом не проверялась; --all и
    pinned только bot-режим). Личка: работает без прав (проверено
    живьём 2026-12-19); группа: нужны права «закрепление сообщений».
    Квитанция: {ok,
    chat_id, message_id}; при --all: {ok, chat_id, all}; pinned:
    {ok, chat_id, pinned|null}."""
    if mode == 'pinned':
        if not args:
            raise CommandError('Использование: agent pinned <chat_id>')
        chat = _int_arg(args, 0, 'chat_id')
        op, params = 'pinned', {'chat': chat}
    elif mode == 'unpin' and '--all' in args:
        if not args:
            raise CommandError('Использование: agent unpin <chat_id> --all')
        chat = _chat_id_arg(args)
        op, params = 'unpin', {'chat': chat, 'all': True}
    else:
        if len(args) < 2:
            raise CommandError(
                f'Использование: agent {mode} <chat_id> <message_id>'
                + ('' if mode == 'pin'
                   else ' | agent unpin <chat_id> --all'))
        chat = _int_arg(args, 0, 'chat_id')
        mid = _int_arg(args, 1, 'message_id')
        params = {'chat': chat, 'mid': mid}
        if mode == 'pin' and '--silent' in args:
            params['silent'] = True
        op = mode
    from . import agentd
    resp = agentd.client_call(ctx.config, op, params)
    _get_log().info('%s: chat=%s args=%s', op, params.get('chat'),
                    params.get('mid'))
    _agent_out(resp)


def _agent_send_later(ctx, args, ui):
    """agent send-later <chat_id> <текст...> --in 10m [--reply-to ID]
    [--silent] [--md] [--no-md] [--buttons "Метка=данные;..."]
    [--reply-buttons "Метка1;Метка2" [--one-time]].

    Разметка как у send: конвертация по умолчанию (конфиг send_md),
    --md форсирует, --no-md — литеральный текст. Текст в очередь встаёт
    уже сконвертированным.

    Отложенная отправка (решение 2026-12-17): запись встаёт В ПАМЯТИ
    очереди демона; демон проверяет очередь на каждой итерации и
    отправляет по наступлению времени. Нужен живой демон; очередь в
    памяти — при перезапуске демона не переживает (решение владельца).
    Ошибка отправки — повтор через минуту, после трёх попыток запись
    получает error (видно в agent status). Метка окна «печатает…» не
    ставится: отложенная отправка — не ответ на свежее входящее.
    """
    chat, text, kwargs, delay = _send_kwargs(ctx, args, allow_in=True)
    if delay is None:
        raise CommandError('Укажи задержку: --in 30s | 10m | 2h')
    secs = _parse_delay(delay)
    send_at = time.time() + secs
    from . import agentd
    resp = agentd.client_call(ctx.config, 'send_later',
                              {'send_at': round(send_at, 3), 'chat': chat,
                               'text': text, 'kwargs': kwargs})
    _agent_out({'ok': True, 'chat_id': chat,
                'send_at': resp.get('send_at'), 'in': delay,
                'note': 'сообщение в очереди отложенной отправки'})


def _export_md(records, chat):
    """Записи (inbox-формат) → читаемый markdown: дата, автор, текст.

    Помечает медиа, расшифровки голосовых, нажатия кнопок и ответы —
    то, что в text не выражается.
    """
    count = len(records)
    if count % 10 == 1 and count % 100 != 11:
        word = 'сообщение'
    elif count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        word = 'сообщения'
    else:
        word = 'сообщений'
    lines = [f'# История чата {chat} ({count} {word})']
    for d in records:
        date = d.get('date')
        ts = (time.strftime('%Y-%m-%d %H:%M', time.localtime(date))
              if date else 'без даты')
        who = d.get('author') or d.get('author_id') or '?'
        if d.get('out'):
            who += ' (моё)'
        head = f'## {ts} — {who}'
        if d.get('message_id'):
            head += f' (#{d["message_id"]})'
        lines.append('')
        lines.append(head)
        if d.get('type') == 'callback':
            lines.append('')
            lines.append(f'*Нажатие кнопки: {d.get("data")}*')
        text = (d.get('text') or '').strip()
        if text:
            lines.append('')
            lines.append(text)
        if d.get('transcript'):
            lines.append('')
            lines.append(f'*Расшифровка голосового: {d["transcript"]}*')
        if d.get('media'):
            fn = f': {d["file_name"]}' if d.get('file_name') else ''
            lines.append('')
            lines.append(f'*[{d["media"]}{fn}]*')
        if d.get('reply_to'):
            frag = d.get('reply_text')
            rt = f' → #{d["reply_to"]}'
            if frag:
                rt += f' («{frag[:60]}»)'
            lines.append('')
            lines.append(f'*Ответ{rt}*')
    return '\n'.join(lines) + '\n'


def _agent_export(ctx, args, ui):
    """agent export <chat_id> <путь> [--format json|md].

    Экспорт истории чата в файл (решение 2026-12-17, пункт 11).
    Bot-режим: НАКОПЛЕННОЕ сессией — inbox демона (у Bot API нет метода
    «вся история»: getUpdates отдаёт только новые апдейты; исходящие бот
    локально не хранит); записи берём сокет-командой export_records.
    User-режим: полная история с серверов Telegram (Telethon
    iter_messages — вживую не проверено, Telethon в тестовом окружении
    отсутствует). Формат: md (читаемый, по умолчанию) или json
    (машинный). Квитанция: {ok, chat_id, path, format, count, source,
    note}.
    """
    args, fmt = _pop_opt(args, '--format')
    fmt = (fmt or 'md').strip().lower()
    if fmt not in ('json', 'md'):
        raise CommandError('--format: только json или md')
    chat, rest = _chat_and_rest(ctx, args)
    if len(rest) != 1:
        raise CommandError('Использование: agent export <chat_id> <путь> '
                           '[--format json|md]')
    dest = Path(rest[0])
    if hasattr(ctx.api, 'download_message'):
        recs = ctx.api.export_history(chat)
        source = 'telethon'
        note = 'полная история чата с серверов (user-режим)'
    else:
        from . import agentd
        resp = agentd.client_call(ctx.config,
                                  'export_records', {'chat': chat},
                                  timeout=60.0)
        recs = resp.get('records', [])
        source = 'inbox'
        note = ('накопленное сессией: inbox демона с момента запуска '
                '(Bot API не отдаёт старую историю)')
    content = (_export_md(recs, chat) if fmt == 'md'
               else json.dumps(recs, ensure_ascii=False, indent=1))
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding='utf-8')
    except OSError as e:
        raise CommandError(f'Не удалось записать {dest}: {e}') from None
    _agent_out({'ok': True, 'chat_id': chat, 'path': str(dest),
                'format': fmt, 'count': len(recs), 'source': source,
                'note': note})


def _agent_backup(ctx, args, ui):
    """agent backup <файл.zip>: резервная копия данных демона (п24,
    решение владельца 2026-12-26).

    Состав (согласован владельцем): персистентное состояние рядом с
    конфигом — config.jsonc, runtime.db, harness.session,
    chat_history.db, logs.jsonl (+ротации), mcp-config.jsonc,
    file_snapshots/. Исключены models/ (большие, перекачиваются) и
    user.session (чувствительный); секретов на диске нет (п106:
    keyring). SQLite-файлы — копия через backup API: консистентный
    снапшот и при работающем демоне (останавливать не нужно).
    Квитанция: {ok, path, bytes, files, [skipped], note}."""
    if len(args) != 1:
        raise CommandError('Использование: agent backup <файл.zip> '
                           '(см. help agent)')
    from . import backup as backup_mod
    _agent_out(backup_mod.backup_data(ctx.config, Path(args[0])))


def _agent_restore(ctx, args, ui):
    """agent restore <файл.zip>: восстановление данных демона из
    архива (п24; restore — в том же решении владельца 2026-12-26).

    Гейт: демон должен быть ОСТАНОВЛЕН — перезапись живого состояния
    опасна (демон позже пишет своё поверх). Существующие файлы/
    file_snapshots отводятся в .bak перед перезаписью; пути архива
    валидируются (zip-slip); незнакомые записи игнорируются. Секреты
    в архив не входят (keyring) — на новой машине вводятся заново.
    Квитанция: {ok, path, restored, [replaced], [ignored], note}."""
    if len(args) != 1:
        raise CommandError('Использование: agent restore <файл.zip> '
                           '(см. help agent)')
    src = Path(args[0])
    if not src.is_file():
        raise CommandError(f'архив не найден: {src}')
    from . import agentd
    try:
        resp = agentd.client_call(ctx.config, 'status', timeout=5.0)
    except agentd.SessionNotRunning:
        resp = None          # демон остановлен — восстанавливаем
    except CommandError as e:
        # демон не отвечает (таймаут/обрыв): проверить нельзя —
        # восстановление требует остановленного демона
        raise CommandError(
            f'не удалось проверить состояние демона ({e}) — '
            'восстановление требует остановленного демона '
            '(проверь: agent status)') from None
    if resp is not None:
        raise CommandError(
            f'демон запущен (pid {resp.get("pid")}) — останови его '
            '(agent stop) перед восстановлением')
    from . import backup as backup_mod
    _agent_out(backup_mod.restore_data(ctx.config, src))


# Лимиты размера отправляемого медиа (Bot API); в user-режиме не применяем
_MEDIA_LIMITS = {'send-photo': 10 * 1024 * 1024,
                 'send-file': 50 * 1024 * 1024,
                 'send-voice': 50 * 1024 * 1024}


def _send_media_source(ctx, sub, rest, tts):
    """Источник send-*: --tts «текст» — синтез речи (Piper) вместо
    источника медиа; иначе источник — хвост аргументов. Перенос
    дословный из _agent_send_media. Возврат (src, caption, tts_tmp)
    (tts_tmp — для очистки в finally вызывающей стороны)."""
    tts_tmp = None
    if tts:
        # --tts «текст»: синтез речи (Piper) вместо источника медиа
        if sub != 'send-voice':
            raise CommandError('--tts доступен только с send-voice')
        from . import tts as tts_mod
        tts_tmp = tempfile.mkdtemp(prefix='tgcli_tts_')
        try:
            res = tts_mod.synthesize(ctx.config, tts,
                                     Path(tts_tmp) / 'voice')
        except tts_mod.TtsError as e:
            shutil.rmtree(tts_tmp, ignore_errors=True)
            raise CommandError(str(e)) from None
        src = res['path']
        # исходный текст остаётся в истории подписью к голосовому
        # (явная подпись приоритетна; лимит Bot API — 1024 символа)
        caption = ' '.join(rest).strip() or tts.strip()[:1024] or None
    else:
        if not rest:
            raise CommandError(
                f'{sub}: не указан источник медиа (путь|file_id|URL)')
        src = rest[0]
        caption = ' '.join(rest[1:]).strip() or None
    return src, caption, tts_tmp


def _send_media_kind(sub, src, is_user, mtype):
    """Вид send_media-запроса (photo/voice/sticker/document/audio +
    п176: video/animation/video_note) — перенос дословный из
    _agent_send_media."""
    if sub == 'send-photo':
        return 'photo'
    if sub == 'send-voice':
        return 'voice'
    if sub == 'send-sticker':
        if is_user and not os.path.exists(src):
            raise CommandError(
                'стикер по эмодзи/file_id в user-режиме недоступен — '
                'укажи путь к .webp-файлу')
        if not os.path.exists(src) and not src.isascii():
            # эмодзи: Bot API не принимает (только file_id/URL/загрузка)
            raise CommandError(
                'Bot API не принимает эмодзи как стикер — '
                'укажи file_id или путь к .webp-файлу')
        return 'sticker'
    # send-file
    if mtype in (None, '', 'doc', 'document'):
        return 'document'
    # п177 (решение владельца 2026-12-30): --type audio → честный
    # kind audio (музыкальный трек sendAudio); ранее был обходной
    # путь: audio → voice (голосовые доступны через send-voice)
    if mtype == 'audio':
        return 'audio'
    # п176 (решение владельца 2026-12-30, вариант A): новые типы
    # из п175 — kind совпадает со значением --type
    if mtype in ('video', 'animation', 'video_note'):
        return mtype
    raise CommandError(
        f'--type {mtype!r} для send-file пока не реализован '
        '(доступно: doc, audio, video, animation, video_note)')


def _send_media_opts(args):
    """Опции send-*: --silent/--reply-to/--type/--tts → (args, dict).

    Разбор дословный из _agent_send_media; dict — чтобы не заводить
    по переменной на каждую опцию (R0914).
    """
    args, silent = _pop_flag(args, ('--silent',))
    args, reply_to = _pop_opt(args, '--reply-to')
    args, mtype = _pop_opt(args, '--type')
    args, tts = _pop_opt(args, '--tts')
    reply_id = (_int_arg([reply_to], 0, '--reply-to')
                if reply_to else None)
    return args, {'silent': silent, 'reply_to': reply_id,
                  'mtype': mtype, 'tts': tts}


def _media_limit_check(sub, src, is_user):
    """Размер локального файла vs лимит Bot API — перенос дословный
    из _agent_send_media (user-режим мягче: лимит не применяем)."""
    limit = _MEDIA_LIMITS.get(sub)
    size = os.path.getsize(src)
    if limit and not is_user and size > limit:
        raise CommandError(
            f'файл слишком большой: {size / 1024 / 1024:.1f} МБ '
            f'(лимит {limit // (1024 * 1024)} МБ для {sub} '
            'в Bot API)')


def _agent_send_media(ctx, sub, args, ui):
    """agent send-photo|send-file|send-voice|send-sticker — одна квитанция.

    Источник: локальный путь, file_id (bot) или URL (bot, photo/document).
    Подпись — хвост аргументов после источника. Опции: --reply-to ID,
    --silent, --type doc|audio|video|animation|video_note (file, п176),
    --tts «текст» (send-voice: синтез речи в голосовое вместо источника;
    требует tts setup; текст дублируется
    подписью, чтобы оставаться в истории).
    Отправляет демон (сокет-команда send_media): клиент готовит источник
    (tts-синтез, проверка лимита Bot API), демон — только отправку.
    Квитанция — JSON {"ok": true, "chat_id", "message_id", "date"}.
    """
    is_user = hasattr(ctx.api, 'download_message')   # MTProto user-режим
    args, mo = _send_media_opts(args)

    chat, rest = _chat_and_rest(ctx, args)
    # источник (tts-синтез или хвост аргументов) — _send_media_source
    src, caption, tts_tmp = _send_media_source(ctx, sub, rest, mo['tts'])

    try:
        # размер локального файла (лимит Bot API; user-режим мягче)
        if os.path.exists(src):
            _media_limit_check(sub, src, is_user)

        # вид запроса — _send_media_kind (перенос дословный)
        kind = _send_media_kind(sub, src, is_user, mo['mtype'])

        from . import agentd
        resp = agentd.client_call(ctx.config, 'send_media',
                                  {'kind': kind, 'chat': chat,
                                   'source': src, 'caption': caption,
                                   'reply_to': mo['reply_to'],
                                   'silent': mo['silent']},
                                  timeout=120.0)
        _agent_out({'ok': True, 'chat_id': chat,
                    'message_id': resp.get('message_id'),
                    'date': resp.get('date')})
    finally:
        if tts_tmp:
            shutil.rmtree(tts_tmp, ignore_errors=True)


def _sendpoll_options(opts_raw):
    """--options: разбор + валидация (пустой/дубль/число/длина) —
    перенос дословный из _agent_send_poll. Возврат списка вариантов."""
    if not opts_raw:
        raise CommandError(
            'send-poll: нужны --options "A|B|C" (2–12 вариантов, '
            'разделитель — «|»)')
    options = [o.strip() for o in str(opts_raw).split('|')]
    if any(not o for o in options):
        raise CommandError('send-poll: вариант — пустая строка')
    if len(options) != len(set(options)):
        raise CommandError('send-poll: дубль варианта')
    if len(options) < 2 or len(options) > 12:
        raise CommandError(
            f'send-poll: нужно 2–12 вариантов '
            f'(получено {len(options)})')
    long_opt = next((o for o in options if len(o) > 100), None)
    if long_opt is not None:
        raise CommandError(
            f'send-poll: вариант «{long_opt[:40]}…» слишком длинный '
            '(лимит 100 символов)')
    return options


def _sendpoll_question(rest):
    """Вопрос из хвоста аргументов + лимит длины — перенос дословный
    из _agent_send_poll."""
    question = ' '.join(rest).strip()
    if not question:
        raise CommandError('send-poll: не указан вопрос опроса')
    if len(question) > 300:
        raise CommandError(
            f'send-poll: вопрос слишком длинный ({len(question)} '
            'симв.; лимит 300)')
    return question


def _sendpoll_correct_idx(part, options):
    """Один индекс --correct: парсинг + диапазон — перенос дословный
    из _agent_send_poll."""
    idx = _int_arg([part], 0, '--correct')
    if not 0 <= idx < len(options):
        raise CommandError(
            f'send-poll: --correct {idx} — индекс вне '
            f'диапазона вариантов (0..{len(options) - 1})')
    return idx


def _sendpoll_correct_ids(correct, quiz, multi, options):
    """--correct: 0-based индексы, несколько через запятую (п140) —
    перенос дословный из _agent_send_poll. Возврат отсортированного
    множества или None."""
    correct_ids = None
    if quiz:
        if correct is None:
            raise CommandError(
                'send-poll: --quiz требует --correct N (индекс '
                'правильного варианта, 0-based; несколько — через '
                'запятую)')
        ids = []
        for part in str(correct).split(','):
            part = part.strip()
            if not part:
                continue
            ids.append(_sendpoll_correct_idx(part, options))
        if not ids:
            raise CommandError(
                'send-poll: --correct — индексы не заданы')
        if len(set(ids)) != len(ids):
            raise CommandError('send-poll: --correct — дубли индексов')
        correct_ids = sorted(set(ids))
        # п140 live-наблюдение: сервер отклоняет викторину с несколькими
        # правильными без allows_multiple_answers
        # (QUIZ_CORRECT_ANSWERS_TOO_MUCH)
        if len(correct_ids) > 1 and not multi:
            raise CommandError(
                'send-poll: викторина с несколькими правильными '
                'ответами требует --multi (allows_multiple_answers; '
                'иначе сервер отклоняет QUIZ_CORRECT_ANSWERS_TOO_MUCH)')
    elif correct is not None:
        raise CommandError('send-poll: --correct — только с --quiz')
    return correct_ids


def _sendpoll_close_ts(close, period_n):
    """--close: парсинг + взаимоисключение с --period (period_n) +
    окно валидации — перенос дословный из _agent_send_poll."""
    close_ts = _int_arg([close], 0, '--close') if close else None
    if close_ts is not None and period_n is not None:
        raise CommandError(
            'send-poll: --period и --close — только одно из '
            '(лимиты Bot API sendPoll)')
    if close_ts is not None:
        now = int(time.time())
        if not now + 5 <= close_ts <= now + 2628000:
            raise CommandError(
                f'send-poll: --close {close_ts} — время закрытия '
                'должно быть через 5..2628000 секунд от текущего')
    return close_ts


def _sendpoll_texts(explanation, description, quiz):
    """--explanation/--description: strip + валидация — перенос
    дословный из _agent_send_poll. Возврат (explanation_s,
    description_s)."""
    explanation_s = str(explanation).strip() if explanation else None
    if explanation_s:
        if not quiz:
            raise CommandError(
                'send-poll: --explanation — только с --quiz')
        if len(explanation_s) > 200:
            raise CommandError(
                f'send-poll: --explanation слишком длинный '
                f'({len(explanation_s)} симв.; лимит 200)')
    description_s = str(description).strip() if description else None
    if description_s and len(description_s) > 1024:
        raise CommandError(
            f'send-poll: --description слишком длинный '
            f'({len(description_s)} симв.; лимит 1024)')
    return explanation_s, description_s


def _sendpoll_opts(args):
    """Флаги/опции send-poll → (args, dict). Разбор дословный из
    _agent_send_poll; dict — чтобы не заводить по переменной на каждый
    флаг (R0914)."""
    args, silent = _pop_flag(args, ('--silent',))
    args, public = _pop_flag(args, ('--public',))
    args, quiz = _pop_flag(args, ('--quiz',))
    args, multi = _pop_flag(args, ('--multi',))
    args, revote = _pop_flag(args, ('--revote',))
    args, shuffle = _pop_flag(args, ('--shuffle',))
    args, hide_results = _pop_flag(args, ('--hide-results',))
    args, reply_to = _pop_opt(args, '--reply-to')
    args, opts_raw = _pop_opt(args, '--options')
    args, correct = _pop_opt(args, '--correct')
    args, period = _pop_opt(args, '--period')
    args, close = _pop_opt(args, '--close')
    args, explanation = _pop_opt(args, '--explanation')
    args, description = _pop_opt(args, '--description')
    return args, {'silent': silent, 'public': public, 'quiz': quiz,
                  'multi': multi, 'revote': revote, 'shuffle': shuffle,
                  'hide_results': hide_results, 'reply_to': reply_to,
                  'options_raw': opts_raw, 'correct': correct,
                  'period': period, 'close': close,
                  'explanation': explanation, 'description': description}


def _sendpoll_chat_question(ctx, args):
    """(chat, вопрос опроса) — перенос дословный из _agent_send_poll
    (чат + хвост аргументов → вопрос; внутри — _chat_and_rest и
    _sendpoll_question)."""
    chat, rest = _chat_and_rest(ctx, args)
    question = _sendpoll_question(rest)
    return chat, question


def _sendpoll_period(period):
    """--period: парсинг + окно валидации — перенос дословный из
    _agent_send_poll."""
    period_n = _int_arg([period], 0, '--period') if period else None
    if period_n is not None and not 5 <= period_n <= 2628000:
        raise CommandError(
            f'send-poll: --period {period_n} — лимит 5..2628000 секунд')
    return period_n


def _agent_send_poll(ctx, args, ui):
    """agent send-poll — нативный опрос Telegram (п138; п140 —
    актуализация под Bot API 10.5).

    send-poll <chat> <вопрос...> --options "A|B|C" [--public]
    [--quiz --correct N[,N]] [--period N] [--close TS] [--reply-to ID]
    [--silent] [--multi] [--revote] [--shuffle] [--hide-results]
    [--explanation TEXT] [--description TEXT]. Варианты — через «|»
    (вариант с «|» в CLI не поддерживается; тул survey харнеса
    принимает массив). --correct — 0-based индексы правильных
    вариантов викторины, несколько — через запятую. Лимиты — Bot API
    sendPoll 10.5: вопрос ≤300 симв., 2–12 опций по ≤100 симв.,
    период 5–2628000 сек (демон валидирует заново). Отправляет демон
    (сокет-команда send_poll; п180 — отправитель демон выбирает по
    чату: бот-зона → Bot API, зона аккаунта → MTProto от аккаунта
    владельца). Квитанция — JSON {"ok": true, "chat_id",
    "message_id", "date", "account", "options"}; message_id нужен
    для чтения результатов (тул survey_results, оп poll_results).
    """
    args, po = _sendpoll_opts(args)

    # варианты/вопрос/--correct/--close/тексты — в хелперах
    # (перенос дословный)
    options = _sendpoll_options(po['options_raw'])
    chat, question = _sendpoll_chat_question(ctx, args)
    correct_ids = _sendpoll_correct_ids(po['correct'], po['quiz'],
                                        po['multi'], options)
    period_n = _sendpoll_period(po['period'])
    close_ts = _sendpoll_close_ts(po['close'], period_n)
    reply_id = (_int_arg([po['reply_to']], 0, '--reply-to')
                if po['reply_to'] else None)
    # п140: пояснение викторины и описание опроса
    explanation_s, description_s = _sendpoll_texts(po['explanation'],
                                                   po['description'],
                                                   po['quiz'])

    from . import agentd
    resp = agentd.client_call(ctx.config, 'send_poll',
                              {'chat': chat, 'question': question,
                               'options': options,
                               'is_anonymous': not po['public'],
                               'quiz': po['quiz'],
                               'correct_option_ids': correct_ids,
                               'open_period': period_n,
                               'close_date': close_ts,
                               'reply_to': reply_id,
                               'silent': po['silent'],
                               'allows_multiple_answers': po['multi'],
                               'allows_revoting': po['revote'] or None,
                               'shuffle_options': po['shuffle'],
                               'hide_results_until_closes':
                                   po['hide_results'],
                               'explanation': explanation_s,
                               'description': description_s},
                              timeout=30.0)
    _agent_out({'ok': True, 'chat_id': chat,
                'message_id': resp.get('message_id'),
                'date': resp.get('date'),
                'account': resp.get('account'),
                'options': resp.get('options', len(options))})


def _msg_edit(ctx, chat, mid, tail):
    """Ветка edit: разметка (--md/--no-md) + client_call — перенос
    дословный из _agent_msg_op."""
    tail, md = _pop_flag(tail, ('--md',))
    tail, no_md = _pop_flag(tail, ('--no-md',))
    if md and no_md:
        raise CommandError('--md и --no-md одновременно не бывают')
    text = ' '.join(tail).strip()
    if not text:
        raise CommandError('edit: пустой новый текст сообщения')
    edit_kwargs = {}
    if (not no_md) and (md or ctx.config.send_md):
        text = md_to_html(text)
        edit_kwargs['parse_mode'] = 'HTML'
    from . import agentd
    resp = agentd.client_call(ctx.config, 'edit',
                              {'chat': chat, 'mid': mid, 'text': text,
                               'kwargs': edit_kwargs})
    _agent_out({'ok': True, 'chat_id': chat,
                'message_id': resp.get('message_id', mid),
                'date': resp.get('date')})


def _agent_msg_op(ctx, op, args, ui):
    """agent edit|delete|react — операции над отправленным сообщением.

    edit <chat> <message_id> <новый текст...>   — изменить текст;
    delete <chat> <message_id>                  — удалить;
    react <chat> <message_id> <эмодзи>          — поставить реакцию.
    У edit — разметка: --md форсирует markdown-конвертацию, --no-md —
    литеральный текст; по умолчанию конвертация как у send (конфиг
    send_md). Работают только на своих сообщениях (право Telegram).
    Отправляет демон (сокет-команда). Квитанция: {"ok": true, "chat_id",
    "message_id", ...}; ошибки — rc=1.
    """
    chat, rest = _chat_and_rest(ctx, args)
    if not rest:
        raise CommandError(f'{op}: не указан message_id')
    mid = _int_arg(rest, 0, 'message_id')
    _get_log().info('%s: chat=%s mid=%s', op, chat, mid)
    tail = rest[1:]
    from . import agentd
    config = ctx.config
    if op == 'edit':
        _msg_edit(ctx, chat, mid, tail)
    elif op == 'delete':
        agentd.client_call(config, 'delete', {'chat': chat, 'mid': mid})
        _agent_out({'ok': True, 'chat_id': chat, 'message_id': mid})
    else:  # react
        if not tail:
            raise CommandError('react: не указан эмодзи реакции')
        emoji = tail[0]
        agentd.client_call(config, 'react',
                           {'chat': chat, 'mid': mid, 'emoji': emoji})
        _agent_out({'ok': True, 'chat_id': chat, 'message_id': mid,
                    'reaction': emoji})

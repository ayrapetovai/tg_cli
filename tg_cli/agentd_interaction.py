"""Взаимодействие демона с чатами: голосовые квитанции, прерывание/
подтверждения, команды демона, журнал исходящих, рестарт; стоп-слово и
реестр команд демона определены здесь (реэкспорт из agentd.py сохранён).
Методы используют состояние демона через self."""

import json
import os
import queue
import threading
import time

from . import harness_tools
from . import __version__
from .agentd_mirror import mirror_bot_out
from .agentd_util import (CONFIRM_CANCEL_DATA, CONFIRM_OK_DATA,
                          CONFIRM_PREFIX, CONFIRM_PREVIEW_CHARS,
                          RESTART_CONT_ENV, RESTART_CONT_MARK,
                          RESTART_PORT_MARGIN, RESTART_REPORT_ENV,
                          RESTART_WAIT_ENV, SENT_TEXT_CAP,
                          _confirm_note, _harness_offer_common)
from .api import TelegramError
from .commands import (BOT_ADMIN_CHAT_COMMANDS, BOT_ADMIN_COMMANDS,
                       CommandError)


# ---- стоп-слово (прерывание хода) ---------------------------------------------

# Имя команды /stop — хранится как имена других команд (константа в
# коде: harness.WIPE_COMMANDS, harness.START_COMMANDS), а не в
# конфиге: параметр agent_interrupt_words удалён (решение владельца
# 2026-12-26, п123). Потребитель — _check_interrupt.
STOP_COMMANDS = frozenset({'/stop'})


# ---- команды демона (квитанции без LLM) -----------------------------------------

# Реестр собственных команд демона (п128, решение владельца
# 2026-12-26): команды-квитанции, НЕ требующие LLM/харнеса —
# обрабатываются самим демоном (_daemon_native_command в
# _process_updates) и работают при ЛЮБОМ состоянии харнеса. До п128
# /status жил в харнес-потоке (agentd_harness._harness_answer) и при
# harness.enabled=false молчал — живой кейс владельца 2026-12-26:
# бот не ответил на /status после свежей установки. Формат:
# команда → {'handler': имя метода демона, 'admin_only': гейт
# админа}. Расширение реестра — одна строка. /stop и /ok//cancel —
# отдельные механизмы (демон-level, п50/п95/п123), в реестр не
# входят; /wipe//start — команды харнеса (нужны сессия/LLM).
DAEMON_COMMANDS = {
    '/status': {'handler': '_daemon_cmd_status', 'admin_only': True},
}


class SentExtra:
    """Хвост журнала исходящих (п155 R0917): reply_to — номер
    цитируемого сообщения, media — тип медиа исходящей записи,
    account — кто отправил ('bot'|'user'). Группировка хвостовых
    аргументов _log_sent/_chathistory_record_out (7→5)."""

    def __init__(self, reply_to=None, media=None, account=None):
        self.reply_to = reply_to
        self.media = media
        self.account = account


class InteractionMixin:
    """Миксин AgentDaemon: методы работают с состоянием демона через self."""

    def _voice_apply_result(self, update):
        """Применение результата распознавания к записи + причина
        квитанции п129 (любая ошибка или тишина вместо речи).
        Перенос дословный из _voice_transcript_loop. Возврат
        receipt (None — тихо)."""
        # п152 (батч 3, паттерн п55.1): ленивое чтение фасада —
        # тесты патчат agentd._agent_voice_transcript.
        from . import agentd
        _agent_voice_transcript = agentd._agent_voice_transcript
        res = _agent_voice_transcript(self.ctx, update)
        receipt = None            # п129: причина квитанции (None — тихо)
        if res:
            if res.get('text'):
                update['transcript'] = res['text']
            if res.get('error'):
                update['transcript_error'] = res['error']
                receipt = res['error']         # п129: любая ошибка
            elif not res.get('text'):
                receipt = 'речь не услышана'   # п129: тишина вместо речи
        return receipt

    def _voice_harness_offer(self, cid_s, update):
        """Хвост голосового → очередь харнеса (ход стартует
        независимо от ёмкости inbox; п68: групповое не адресовано
        боту — хода нет). Перенос дословный из
        _voice_transcript_loop."""
        # п152 (батч 3, дедуп R0801 — решение владельца 2026-12-27,
        # прецедент батча 2): общий guard — agentd_util
        _harness_offer_common(self, cid_s, update, 'голосовое ')

    def _voice_receipt(self, cid_s, update, receipt):
        """п129: квитанция демона — исход виден отправителю
        всегда (групповой чат не адресован боту — тишина,
        как без хода харнеса). Перенос дословный из
        _voice_transcript_loop."""
        if receipt is None or not self._group_addressed(update):
            return
        mid = update.get('message_id')
        head = (f'🎤 Голосовое сообщение #{mid} не распознано'
                if mid is not None
                else '🎤 Голосовое сообщение не распознано')
        self.log.info('voice: чат=%s сообщение=%s — %s — '
                      'квитанция отправителю',
                      cid_s, mid, receipt)
        self._send_answer(cid_s, f'{head}: {receipt}')

    def _voice_drain_lost(self):
        """Демон остановлен: остаток очереди не теряем молча —
        каждая запись помечается в журнале (политика как у
        переполнения inbox). Перенос дословный из
        _voice_transcript_loop."""
        lost = 0
        while True:
            try:
                cid_s, update, _line_b, _room = self._core._voice_q.get_nowait()
            except queue.Empty:
                break
            lost += 1
            self.log.warning('voice: распознавание пропущено — демон '
                             'остановлен чат=%s сообщение=%s',
                             cid_s, update.get('message_id'))
        if lost:
            self.log.warning('voice: потеряно записей: %s — демон '
                             'остановлен', lost)

    def _voice_transcript_loop(self):
        """Voice-воркер (п55.4, решение владельца 2026-12-26):
        распознавание голосового + хвост записи (история → inbox →
        очередь харнеса).

        Один воркер = FIFO: два голосовых подряд распознаются и
        ставятся в очередь в порядке arrival (поток на сообщение
        порядок сломал бы). Главный цикл опроса распознаванием не
        блокируется. Демон остановлен: остаток очереди не теряется
        молча — каждая запись помечается в журнале (политика как у
        переполнения inbox); распознаваемое в этот момент —
        дорабатывает хвост.

        п129 (решение владельца 2026-12-26): нераспознанное
        голосовое — квитанция демона в чат (любая ошибка
        распознавания или тишина вместо речи): отправитель всегда
        знает исход; без LLM, при ЛЮБОМ состоянии харнеса
        (прецедент п128). Доставка — после хвоста (аудит не ждёт
        сети), в потоке воркера (принцип п55.4), штатной
        _send_answer (ретраи + очередь отложенной); групповой чат —
        гейт адресации; дедупликации нет — по одной на сообщение."""
        while not self.stop_event.is_set():
            try:
                item = self._core._voice_q.get(timeout=0.5)
            except queue.Empty:
                continue
            cid_s, update, line_b, room = item
            receipt = self._voice_apply_result(update)
            # Хвост — как хвост главного цикла для обычных сообщений:
            # история (постоянный аудит, независимо от ёмкости inbox;
            # ttl не персистим, п73.2), inbox (ёмкость перепроверяется
            # под lock — гонка harmless: запись отбрасывается со
            # счётчиком), очередь харнеса (ход стартует независимо от
            # ёмкости inbox; п68: групповое не адресовано боту — хода
            # нет) — перенос дословный в хелперы
            if self._store._chathistory is not None and not update.get('ttl'):
                self._store._chathistory.record(update)
            self._record_inbox(update, line_b, room)
            self._voice_harness_offer(cid_s, update)
            # п129: квитанция демона — исход виден отправителю всегда
            self._voice_receipt(cid_s, update, receipt)
        # Демон остановлен: остаток очереди не теряем молча
        self._voice_drain_lost()

    # ---- прерывание размышления агента ----------------------------------------

    def _check_interrupt(self, update, soft=True):
        """Стоп-слово: флаг прерывания (решение владельца,
        2026-12-17) + жёсткое прерывание хода харнеса (п50, решение
        владельца 2026-12-21).

        Триггер: текст сообщения (новое или правка) начинается со
        стоп-слова (STOP_COMMANDS — имя команды хранится в коде, как
        у других; параметр конфига удалён решением владельца
        2026-12-26). Регистр не важен, пробелы отбрасываются.
        Сообщение записывается в
        inbox как обычно; флаг доезжает до агента квитанцией
        следующего poll/wait (поле interrupt) и там потребляется.
        Жёсткое прерывание (п50) — только если стоп-слово прилетело
        из чата АКТИВНОГО хода харнеса (решение владельца:
        прерывание не должно трогать чужой ход): событие
        _harness_stop (чекпоинты цикла), разрыв блокирующего вызова
        модели (LLMAbort) и убийство дерева shell/python-процесса
        (kill_live_procs). История хода откачивается к mark, в чат
        уйдёт квитанция «⏹ Ход прерван…». Фича жёсткого прерывания
        сессии opencode удалена (решение владельца, 2026-12-21:
        больше не нужна).

        soft — soft-флаг (поле interrupt квитанции poll/wait):
        только админ (решение владельца 2026-12-22: /stop
        пользователя в личном чате — жёсткое прерывание без
        soft-флага; чужой стоп не должен дёргать квитанцию
        CLI-агента).

        Возврат: стоп-слово (hit), на которое упало сообщение,
        иначе None. Потребитель — _consume_commands: п157
        (решение владельца 2026-12-27) — сообщение со стоп-
        словом НЕ заводит ход харнеса (запись inbox — аудит,
        модель не вызывается): /stop = тишина + квитанция
        «⏹ Ход прерван…» прерванного хода."""
        text = (update.get('text') or '').strip().lower()
        if not text:
            return None
        hit = next((w for w in STOP_COMMANDS if text.startswith(w)), None)
        if hit is None:
            return None
        info = {'word': hit, 'at': time.time(),
                'chat_id': update.get('chat_id'),
                'message_id': update.get('message_id')}
        with self.lock:
            if soft:
                self._ui.interrupt = True
                self._ui.interrupt_info = info
                self.cond.notify_all()
            # п50: жёсткое прерывание — чат /stop == чат активного
            # хода? (_harness_turn_chat ставит воркер в начале хода;
            # идентификаторы — строки)
            cid_i = (str(info['chat_id'])
                     if info['chat_id'] is not None else None)
            hard = (self._core.harness is not None and cid_i is not None
                    and self._turn._harness_turn_chat == cid_i)
        if hard:
            self._turn._harness_stop.set()
            abort = self._turn._harness_abort
            if abort is not None:
                abort.fire()    # разрыв блокирующего вызова модели
            n_kill = harness_tools.kill_live_procs()   # shell/code-дерево
            # п95: жёсткий /stop снимает и задачу на подтверждение —
            # воркер висит на Event.wait, чекпоинты ему не светят
            self._confirm_cancel(hit)
            self.log.info('interrupt: жёсткое прерывание хода чат=%s '
                          'shell-процессов убито=%s', cid_i, n_kill)
        self.log.info('interrupt: слово=%r author_id=%s message_id=%s',
                      hit, update.get('author_id'), update.get('message_id'))
        return hit

    def _harness_interrupted(self):
        """Чекпоинт-колбэк харнеса (п50): активный ход прерван —
        /stop админа из чата хода. True — прервать. Событие
        chat-scoped: ставится только при совпадении чата (см.
        _check_interrupt), сбрасывается в начале хода (_harness_turn).
        """
        return self._turn._harness_stop.is_set()

    # ---- задачи на подтверждение (п95) ---------------------------------------

    def _confirm_chat(self):
        """Чат подтверждения: личка владельца (в личке chat_id
        == id пользователя; решение владельца 2026-12-22: конфиг-ключа
        нет — выводим по owner_id). None — владелец не задан
        (фича невыполнима: подтверждение пропускается с warning)."""
        return self._run.owner_id

    def _chat_label(self, chat):
        """Человекочитаемое имя чата для уведомления (п95, решение
        владельца 2026-12-22: сырой id ничего не говорит): getChat —
        группа/канал: title, личка: first_name; @username — по
        наличию («Принц (@elqelinho)»). Кэш: имена стабильны, getChat
        не долбить на каждый send; кэшируется и отказ. Сбой (сеть,
        нет доступа, бот не знает чат) — None: вызов покажет сырой
        id (best effort — уведомление не роняем)."""
        key = str(chat)
        cache = getattr(self._ui, '_chat_labels', None)
        if cache is None:
            cache = self._ui._chat_labels = {}
        if key in cache:
            return cache[key]
        label = None
        try:
            data = self.api.get_chat(key) or {}
            name = data.get('title') or data.get('first_name')
            if name:
                label = str(name)
                uname = data.get('username')
                if uname:
                    label += f' (@{uname})'
        except Exception:
            pass    # best effort: имя декоративно, id достаточно
        cache[key] = label
        return label


    def _confirm_exempt(self, chat):
        """Освобождение: целевой чат — личка владельца (группы не
        освобождаются: ID групп отрицательные, с ID владельца не
        совпадут)."""
        return str(chat) == self._run.owner_id

    def _confirm_request(self, kind, chat, preview, section='Текст'):
        """Задача на подтверждение: уведомление в чат подтверждения
        (кнопки ✅ Ок / ❌ Отмена — решение владельца 2026-12-22;
        section — заголовок блока содержимого: Текст/Медиа/
        Пересылка/Копия; None — без заголовка, превью идёт сразу
        после «В чат:» — правка владельца 2026-12-22 для schedule)
        + ожидание до потолка (harness.confirm_timeout;
        0 — вечно). Вызывается из worker-потока (ход харнеса) —
        блокирует вызов инструмента; резолвит поток опроса
        (_confirm_resolve), жёсткий /stop — _confirm_cancel.
        Возврат: 'ok' | 'cancel' | 'timeout'; 'ok' также при
        отсутствии owner_id (фича пропущена с warning)."""
        confirm_chat = self._confirm_chat()
        if confirm_chat is None:
            self.log.warning('confirm: owner_id не задан — '
                             'подтверждение пропущено (kind=%s)', kind)
            return 'ok'
        timeout = float(self.cfg.harness_confirm_timeout)
        self.log.info('confirm: задача kind=%s чат=%s превью=%d симв.',
                      kind, chat, len(preview))
        ev = threading.Event()
        task = {'kind': kind, 'chat': str(chat), 'event': ev,
                'result': None, 'msg_chat': str(confirm_chat),
                'msg_id': None}
        with self.lock:
            self._ui._confirm = task
        body = (preview if len(preview) <= CONFIRM_PREVIEW_CHARS
                else preview[:CONFIRM_PREVIEW_CHARS] + '…')
        # Имя чата — человекочитаемое (решение владельца 2026-12-22:
        # сырой id ничего не говорит о пункте назначения); сбой
        # getChat — сырой id. Строки-подсказки /ok /cancel в
        # уведомлении нет (решение владельца 2026-12-22: шум —
        # кнопки самодостаточны; команды /ok /cancel работают)
        chat_label = self._chat_label(chat) or str(chat)
        try:
            # reply_markup — JSON-строка (транспорт call — urlencode,
            # dict ушёл бы repr'ом; стиль commands.py --kb); текст
            # уведомления — _confirm_note (перенос дословный)
            sent = self.api.send_message(
                confirm_chat,
                _confirm_note(kind, chat_label, body, section),
                reply_markup=json.dumps(
                    {'inline_keyboard': [[
                        {'text': '✅ Ок',
                         'callback_data': CONFIRM_OK_DATA},
                        {'text': '❌ Отмена',
                         'callback_data': CONFIRM_CANCEL_DATA},
                    ]]}, ensure_ascii=False))
            with self.lock:
                if self._ui._confirm is task:
                    task['msg_id'] = (sent or {}).get('message_id')
        except TelegramError as e:
            with self.lock:
                if self._ui._confirm is task:
                    self._ui._confirm = None
            raise CommandError(f'не удалось уведомить владельца: {e}') from e
        if timeout > 0:
            timed_out = not ev.wait(timeout)
        else:
            ev.wait()
            timed_out = False
        with self.lock:
            result = task['result']
            if result is None:
                result = 'timeout' if timed_out else 'cancel'
                task['result'] = result
            if self._ui._confirm is task:
                self._ui._confirm = None
        if result == 'timeout':
            # кнопки гасятся и по таймауту (запрос владельца
            # 2026-12-22): задача протухла, жать уже нечего
            self._drop_confirm_kbd(task['msg_chat'], task['msg_id'])
        self.log.info('confirm: задача kind=%s чат=%s исход=%s',
                      kind, chat, result)
        return result

    def _confirm_resolve(self, update):
        """Резолв задачи на подтверждение (поток опроса; вызывается
        для сообщений админа). True — сообщение/нажатие поглощено
        механизмом (в inbox не кладётся и ход не запускает).
        Источники: текст /ok /cancel (точное совпадение после
        strip/lower) или кнопка (callback data confirm:ok /
        confirm:cancel). Просроченное нажатие (задачи нет) —
        поглощается молча (шум в inbox не нужен); чужие кнопки и
        /ok /cancel без задачи — как прежде (обычная обработка).
        После резолва кнопкой или текстом кнопки сообщения
        подтверждения гасятся (запрос владельца 2026-12-22: после
        нажатия обе исчезают); просроченное нажатие — гасит по
        id из самого колбэка."""
        data = str(update.get('data') or '')
        if data:
            if not data.startswith(CONFIRM_PREFIX):
                return False            # чужая кнопка — как прежде
            with self.lock:
                task = self._ui._confirm
                if task is None:
                    drop = (update.get('chat_id'), update.get('message_id'))
                else:
                    task['result'] = ('ok' if data == CONFIRM_OK_DATA
                                      else 'cancel')
                    task['event'].set()
                    drop = (task.get('msg_chat'), task.get('msg_id'))
            self._drop_confirm_kbd(*drop)
            return True
        text = (update.get('text') or '').strip().lower()
        if text not in ('/ok', '/cancel'):
            return False
        with self.lock:
            task = self._ui._confirm
            if task is None:
                return False            # задачи нет — обычный текст
            task['result'] = 'ok' if text == '/ok' else 'cancel'
            task['event'].set()
            drop = (task.get('msg_chat'), task.get('msg_id'))
        self._drop_confirm_kbd(*drop)
        return True

    def _daemon_command_entry(self, update):
        """Гейт собственной команды демона: обычное сообщение
        (текст «/»), наличие в реестре DAEMON_COMMANDS, гейт admin
        по реестру, гейт адресации в группе. Перенос дословный из
        _daemon_native_command (п153 R0911). Возвращает (text, entry)
        или None — не команда, обычный текст."""
        if update.get('type'):
            return None            # нажатие/реакция — не команда
        text = str(update.get('text') or '').strip()
        if not text.startswith('/'):
            return None
        entry = DAEMON_COMMANDS.get(text)
        if entry is None:
            return None
        if entry.get('admin_only') and not update.get('admin'):
            return None            # не-админу — обычный текст
        if not self._group_addressed(update):
            return None            # группа не адресована боту — как раньше
        return text, entry

    def _daemon_native_command(self, cid, update):
        """Диспетчер собственных команд демона (реестр
        DAEMON_COMMANDS, п128): команды-квитанции без LLM — работают
        при ЛЮБОМ состоянии харнеса (до п128 /status жил в
        харнес-потоке и при enabled=false молчал).

        Строгое совпадение текста после strip (как у команд харнеса:
        «/status плиз» — обычный текст; метку «[сообщение #N]» демон
        во вход не приклеивает — она живёт в харнес-вводе). Только
        обычные сообщения: нажатие кнопки — не команда (у callback
        text — текст ИСХОДНОГО сообщения, agentd_updates._agent_callback);
        реакция текста не несёт. Гейт admin — по реестру: не-админу
        команда — обычный текст (как раньше). Групповой чат — гейт
        адресации как у харнеса (_group_addressed): не адресовано
        боту — пропуск (прежняя семантика).

        Обработчик и доставка — в потоке: проба модели (до
        STATUS_MODEL_PROBE_SEC) и доставка с ретраями не должны
        блокировать опрос (принцип п55.4 — голосовые). Возвращает
        consumed: True — команда поглощена (в inbox не кладётся,
        харнес не получает; аудит — chat_history в _process_updates)."""
        got = self._daemon_command_entry(update)
        if got is None:
            return False
        text, entry = got
        handler = getattr(self, entry['handler'], None)
        if handler is None:
            self.log.error('п128: обработчик команды %s не найден: %s',
                           text, entry['handler'])
            return False
        self.log.info('п128: команда %s чат=%s — обработка демоном',
                      text, cid)

        def _run():
            try:
                answer = handler(cid, update)
            except Exception as e:
                self.log.error('п128: команда %s чат=%s сбой: %s',
                               text, cid, e)
                return
            if answer:
                self._send_answer(cid, answer)

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _daemon_cmd_status(self, cid, update):
        """п128: /status — сводка демона + проба модели (при
        включённом харнесе; при выключенном — «Харнес: выключен»,
        без пробы). Раньше — ветка харнес-хода (п91); теперь
        демон-level. Роль сессии командой больше не ставится: её
        ставят обычные ходы (решение владельца 2026-12-26 — полный
        перенос на демон-level)."""
        return self._status_summary(cid, update.get('author_id'))

    def _drop_confirm_kbd(self, chat_id, message_id):
        """Снять кнопки подтверждения (запрос владельца
        2026-12-22): пустая inline-клавиатура — обе кнопки
        исчезают, текст сообщения остаётся. Best-effort: сбой не
        фатален (задача уже решена/протухла), отметка в лог."""
        if chat_id is None or message_id is None:
            return
        try:
            self.api.edit_message_reply_markup(chat_id, message_id)
        except TelegramError as e:
            self.log.info('confirm: кнопки не сняты чат=%s msg=%s: %s',
                          chat_id, message_id, e)

    def _drop_poll_kbd(self, chat_id, mid):
        """п119 (решение владельца 2026-12-25): опрос отвечен —
        клавиатура сообщения гаснет: пустая inline-клавиатура
        (кнопки исчезают, текст остаётся; прецедент
        _drop_confirm_kbd; «вернуть обычную» Bot API не умеет —
        editMessageReplyMarkup правит только inline). Триггеры:
        нажатие кнопки (callback) и обычный текст-ответ на опрос
        (фикс владельца 2026-12-25: при текстовом ответе кнопки
        оставались). Реестр — только опросы модели (send с
        buttons); чужие кнопки (CLI --buttons) не трогаем.
        Best-effort: сбой — отметка в лог, ответ обрабатывается
        как обычно."""
        if chat_id is None or mid is None:
            return
        key = (str(chat_id), mid)
        with self.lock:
            if key not in self._ui._poll_kb:
                return
            self._ui._poll_kb.pop(key, None)
        try:
            self.api.edit_message_reply_markup(chat_id, mid)
        except TelegramError as e:
            self.log.info('опрос: кнопки не погашены чат=%s msg=%s: %s',
                          chat_id, mid, e)

    def _drop_poll_chat_kbd(self, chat_id):
        """Вариант 1 (решение владельца 2026-12-25): гасим
        клавиатуры ВСЕХ открытых опросов чата — любое сообщение в
        чате (кроме слэш-команд) означает, что ход пошёл дальше:
        опрос отвечен или завершён, кнопки больше не нужны (опрос —
        короткая сессия «вопрос→ответ»; ответ может быть голым
        текстом без цитаты — реестр reply_to не смотрит).
        Best-effort: сбой — отметка в лог, сообщение обрабатывается
        как обычно."""
        if chat_id is None:
            return
        prefix = str(chat_id)
        with self.lock:
            keys = [k for k in self._ui._poll_kb if k[0] == prefix]
            mids = [k[1] for k in keys]
            for k in keys:
                self._ui._poll_kb.pop(k, None)
        for mid in mids:
            try:
                self.api.edit_message_reply_markup(chat_id, mid)
            except TelegramError as e:
                self.log.info('опрос: кнопки не погашены чат=%s msg=%s: %s',
                              chat_id, mid, e)

    def _confirm_cancel(self, word):
        """Снять задачу на подтверждение (жёсткий /stop, п95):
        воркер висит на Event.wait — чекпоинты харнеса ему не
        светят, событие ставится напрямую."""
        with self.lock:
            # getattr: голые демоны тестов (__new__ без __init__) —
            # паттерн shutdown() (_mcp); у реального демона атрибут
            # всегда есть (__init__)
            task = getattr(self._ui, '_confirm', None)
            if task is None:
                return
            task['result'] = 'cancel'
            task['event'].set()
        self.log.info('confirm: задача снята жёстким /stop (%s)', word)

    def _mark_sent(self):
        """Метка ответа: всё до текущей строки inbox «отвечено» —
        поддержание индикатора гаснет."""
        with self.lock:
            self._inbox.sent_lines = len(self._inbox.inbox)

    def _log_sent(self, chat, msg, text, origin, extra=None):
        """Журнал исходящих (п43): запись при каждой УСПЕШНОЙ
        отправке; deque — старые записи вытесняются. origin — путь
        отправки (SENT_ORIGINS): по нему видно, КАК ушло сообщение.
        Текст усечён SENT_TEXT_CAP с пометкой многоточия (как у
        REPLY_TEXT_LIMIT — видно, что хвост обрезан). Хвост
        (reply_to/media/account) — SentExtra (п155 R0917).

        reply_to — номер цитируемого сообщения (отправка с ответ-
        цитатой); уходит в запись истории (решение владельца
        2026-12-20: исходящая запись обязана содержать цитату —
        иначе модель не видит своих ответов цитатой). RAM-кольцо
        (журнал отправлений) не меняется.

        media — тип медиа исходящей записи (send_media: photo/
        document/voice/sticker; решение владельца 2026-12-20 —
        структурный поиск по медиа, раньше был только caption/
        маркер '[фото]' в тексте). RAM-кольцо не меняется.

        account — кто отправил ('bot'|'user', авто-маршрутизация
        §5.2 rev): метка в RAM-журнале (sent) и в записи истории;
        автором записи истории для 'user' становится владелец
        аккаунта (не бот) — честное авторство в поиске.

        Дополнительно — персистентная история чата (фаза 3, решение
        владельца 2026-12-19): исходящие НЕ приходят в getUpdates
        (Telegram не отдаёт боту его собственные сообщения), поэтому
        без этой записи история была бы только входящей. Пиется
        ПОЛНЫЙ текст (кап усечения — только RAM-кольцо и выдача
        поиска); ошибки record() гасит внутри — конвейер жив."""
        full = str(text or '')
        text = full
        if len(text) > SENT_TEXT_CAP:
            text = text[:SENT_TEXT_CAP] + '…'
        rec = {'chat_id': chat,
               'message_id': (msg or {}).get('message_id'),
               'date': (msg or {}).get('date') or int(time.time()),
               'text': text,
               'origin': origin}
        account = extra.account if extra else None
        if account:
            rec['account'] = account
        with self.lock:
            self._store.sent_log.append(rec)
        # getattr: голые демоны тестов (__new__ без __init__) —
        # паттерн shutdown() (_mcp); у реального демона атрибут
        # всегда есть (__init__)
        if getattr(self._store, '_chathistory', None) is not None:
            self._chathistory_record_out(chat, msg, full, origin, extra)
        mirror_bot_out(self, rec, full, extra=extra)

    def _chathistory_record_out(self, chat, msg, text, origin,
                                extra=None):
        """Исходящее сообщение → история чата (фаза 3). Запись —
        форма входящей (record() не меняется): автор — бот, маркер
        out: true, origin — путь отправки. Правка (origin='edit') —
        с меткой edited, как входящие правки (_agent_msg). Хвост
        (reply_to/media/account) — SentExtra (п155 R0917).
        reply_to — номер цитируемого сообщения (отправка с ответ-
        цитатой, решение владельца 2026-12-20): в записи поле
        reply_to; без цитаты поля нет (не None — как у входящих,
        где reply_to есть только при ответе).
        media — тип медиа (send_media, решение владельца
        2026-12-20 — структурный поиск по медиа в истории): поле
        есть только у отправки медиа; без него поля нет.
        account — кто отправил (§5.2 rev): 'user' — автором записи
        становится владелец аккаунта (id/имя из get_me, кешируется;
        сбой — автор бота), плюс поле account в записи; 'bot'/None —
        автор — бот, поля account нет.
        ID — строки (согласованность с входящими: _id_str и
        convention «ID — строки» 2026-12-19): chat от вызывающего
        может прийти числом, bot_id — число из getMe.
        Гейт (_chathistory is not None) — на вызывающем."""
        msg = msg if isinstance(msg, dict) else {}
        reply_to = extra.reply_to if extra else None
        media = extra.media if extra else None
        account = extra.account if extra else None
        try:
            date = float(msg.get('date') or 0)
        except (TypeError, ValueError):
            date = 0.0
        if date <= 0:
            date = time.time()
        author_id = author = None
        if account == 'user':
            author_id, author = self._user_identity()
        if author_id is None and author is None:
            author_id, author = self._bot_identity()
        update = {'chat_id': str(chat) if chat is not None else None,
             'message_id': msg.get('message_id'),
             'author_id': str(author_id) if author_id is not None else None,
             'author': author,
             'date': date,
             'text': text,
             'out': True,
             'origin': origin}
        if account == 'user':
            update['account'] = 'user'
        if origin == 'edit':
            update['edited'] = True
        if reply_to is not None:
            update['reply_to'] = reply_to
        if media:
            update['media'] = media
        self._store._chathistory.record(update)

    def op_restart(self, req):
        """Перезапуск без гонки (фаза 16).

        Прямой «stop + serve» гонится: agent stop асинхронна (старый
        демон живёт ~2 с), serve сразу после получает «сессия уже
        работает» — и замена не поднимается. Здесь: квитанция уходит
        сразу, спавним detached-дочку с флагом ожидания (она ждёт
        освобождения порта и поднимает serve), этот демон
        останавливается после дренажа очереди харнеса — модель успевает
        доехать ответом-подтверждением в чат.

        п104′ (решение владельца 2026-12-25): аргумент continue (bool) —
        перезапуск с продолжением: ключ целевой сессии едет в ENV
        (RESTART_CONT_ENV), новый демон на старте инжектит в её очередь
        «Демон перезапущен (pid X → Y), продолжай работу» — модель
        просыпается и продолжает. Цель: сессия хода, откуда вызвали
        рестарт (в группе — «chat:author»); без контекста хода (сокет/
        CLI) — личка владельца (рестарт — дело админа). п141 (решение
        владельца 2026-12-27): continue — ОБЯЗАТЕЛЬНЫЙ аргумент (схема
        тула + отказ оп без него): глитч 2026-12-27 — restart вызвали
        с {} и план продолжения потерялся молча; дефолт не менялся —
        тихий перезапуск только явным false (отчёт о замене как
        раньше).
        """
        # п152 (батч 3, паттерн п55.1): ленивое чтение фасада —
        # тесты патчат agentd.spawn_detached.
        from . import agentd
        spawn_detached = agentd.spawn_detached
        # Оп получает весь запрос (сокет: params + op/auth; харнес:
        # аргументы инструмента) — «нет аргументов» = всё кроме
        # op/auth/continue (п104′)
        extra = sorted(k for k in (req or {})
                       if k not in ('op', 'auth', 'continue'))
        if extra:
            raise CommandError('у restart есть только аргумент continue '
                               '— обязательный (см. help agent)')
        # п141 (решение владельца 2026-12-27): continue — ОБЯЗАТЕЛЬНЫЙ
        # аргумент (схема тула + эта проверка): модель обязана передать
        # его явно; тихий перезапуск — только явный false
        if 'continue' not in (req or {}):
            raise CommandError(
                'restart: аргумент continue обязателен — true, если '
                'планируешь делать что-то сразу после перезапуска '
                '(новый демон разбудит этот чат записью «продолжай '
                'работу»), false — тихий перезапуск')
        cont = req['continue']
        if not isinstance(cont, bool):
            raise CommandError('restart: continue — логический аргумент '
                               '(true/false)')
        # п104′: цель продолжения — сессия вызывающего хода (в группе —
        # «chat:author»); без контекста хода — личка владельца. None
        # (владелец не задан) — рестарт без инжекта (warning в логе)
        cont_chat = None
        if cont:
            cont_chat = (getattr(self._turn_ctx, '_harness_session_key', None)
                         or getattr(self._turn_ctx, '_harness_chat', None)
                         or self._confirm_chat())
            cont_chat = str(cont_chat) if cont_chat is not None else None
            if cont_chat is None:
                self.log.warning('п104′: continue запрошен, но цель не '
                                 'определена (нет контекста хода и '
                                 'owner_id) — перезапуск тихий')
        with self.lock:
            if self._restart._restarting:
                # п46: информативный отказ — что держит дренаж и сколько
                # осталось до форс-стопа (сухое «уже выполняется»
                # модель принимала за вечное зависание)
                raise CommandError(self._restart_busy_hint())
            self._restart._restarting = True
            self._restart._restart_deadline = time.time() + self._run._drain_timeout
        try:
            # п46: значение флага — секунды ожидания порта для дочки
            # (дренаж + запас): дочка не сдаётся раньше, чем старый
            # демон гарантированно мёртв (координация потолков).
            # RESTART_REPORT_ENV: pid старого демона для отчёта замены
            # (фича 2026-12-22: отчёт на ЛЮБОЙ перезапуск — вызов
            # инструмента и CLI agent restart сходятся здесь)
            env = {RESTART_WAIT_ENV:
                   str(self._run._drain_timeout + RESTART_PORT_MARGIN),
                   RESTART_REPORT_ENV: str(os.getpid())}
            if cont_chat:
                # п104′: цель продолжения — новый демон инжектит
                # «продолжай работу» в её очередь на старте
                env[RESTART_CONT_ENV] = cont_chat
            proc = spawn_detached([], self.ctx, extra_env=env)
        except OSError as e:
            with self.lock:
                self._restart._restarting = False
            raise CommandError(
                f'не удалось запустить замену демона: {e}') from e
        # п105: замена сохраняется для handshake перед стопом
        # (_restart_stop): умерла — старый демон продолжает работу
        self._restart._restart_proc = proc
        self.log.info('демон: перезапуск запрошен pid=%s — замена pid=%s '
                      'ждёт порт; стоп после дренажа харнеса%s',
                      os.getpid(), proc.pid,
                      f'; продолжение → сессия {cont_chat}' if cont_chat
                      else '')
        threading.Thread(target=self._restart_stop, daemon=True).start()
        return {'restarting': True, 'pid': os.getpid(),
                'child_pid': proc.pid, 'port': self.cfg.agent_port,
                'drain_sec': self._run._drain_timeout,
                'continuation': cont_chat}

    def _inject_continuation(self):
        """п104′ (решение владельца 2026-12-25): перезапуск с
        продолжением — новый демон на старте кладёт в очередь харнеса
        запись «Демон перезапущен (pid X → Y), продолжай работу»
        (прецедент задания-задачи _schedule_task: прямой put,
        admin=True — автономный ход с инструментами).

        Значение флага (RESTART_CONT_ENV) — ключ сессии вызывающего
        хода: личный чат — «chat», групповой — «chat:author» (п101).
        Очередь харнеса ключуется chat_id, а сессионный ключ ход
        собирает из chat_type+author_id (_harness_turn) — разбираем:
        составной ключ → group-запись с автором (ход пойдёт в админ-
        сессию группы), одиночный — личка. Вызывается из run();
        без флага — no-op. Харнес выключен — warning, перезапуск
        тихий (запись некуда положить)."""
        chat = self._restart._restart_continue_chat
        if not chat:
            return    # обычный старт/тихий перезапуск — продолжения нет
        if self._core.harness is None or self._turn._harness_q is None:
            self.log.warning('п104′: флаг продолжения есть, но харнес '
                             'выключен — запись потеряна (чат=%s)', chat)
            return
        chat = str(chat)
        if ':' in chat:
            cid, aid = chat.rsplit(':', 1)
            chat_type = 'group'
        else:
            cid, aid = chat, chat
            chat_type = None
        old = self._restart._restart_report_from or '?'
        text = (RESTART_CONT_MARK
                + f'Демон перезапущен (pid {old} → {os.getpid()}), '
                  'продолжай работу.')
        update = {'text': text,
             'admin': True,
             'author_id': aid,          # псевдо-автор (прецедент п54)
             'message_id': None,
             'date': time.time()}
        if chat_type:
            update['chat_type'] = chat_type  # групповой ключ → сессия хода
        self._turn._harness_q.put((cid, update))
        self.log.info('п104′: продолжение инжектнуто — очередь харнеса '
                      'чат=%s', chat)

    def _report_restart(self):
        """Отчёт о перезапуске демона в чат бота (фича, решение
        владельца 2026-12-22: демон перезапущен — замена подаёт отчёт;
        охват — ЛЮБОЙ перезапуск: вызов инструмента restart и CLI
        agent restart сходятся в op_restart, который ставит флаг
        RESTART_REPORT_ENV). Канал — _confirm_chat() (личка
        владельца, тот же канал, что у задач на подтверждение).
        Вызывается из run() в фоне. Сбой отправки — warning в лог
        (отчёт декоративен, демон от него не падает)."""
        if not self._restart._restart_report_from:
            return    # обычный старт — отчёт не нужен
        chat = self._confirm_chat()
        if chat is None:
            self.log.warning('отчёт о перезапуске: owner_id не задан '
                             '— отчёт пропущен')
            return
        note = (f'🔄 Демон перезапущен: pid {self._restart._restart_report_from}'
                f' → pid {os.getpid()}, версия v{__version__}')
        try:
            self.api.send_message(chat, note)
            self.log.info('отчёт о перезапуске: отправлен в чат %s', chat)
        except Exception as e:
            self.log.warning('отчёт о перезапуске: сбой отправки: %s', e)

    def _push_bot_menu(self):
        """Пуш меню команд бота на старте (решение владельца
        2026-12-22: ручной setcommands удалён — меню пушится само).
        Двухуровневая схема (уточнение владельца 2026-12-22,
        v1.48.193 — утреннее решение v1.48.188 убирало /status у
        ВСЕХ, а нужно было только у обычных пользователей):
        базовое меню (stop/wipe) — все личные чаты
        (scope=all_private_chats — в группах не светим); личный чат
        владельца (BotCommandScopeChat — приоритет выше
        all_private_chats) — базовое + /status. /start в меню не
        светится ни у кого (решение владельца 2026-12-22, п99;
        команда работает — harness.START_COMMANDS). Описания
        по-русски.
        Best-effort: сбой каждого вызова — warning в лог, демон жив
        (меню не критично для конвейера), базовый пуш не блокирует
        админские. Идемпотентно — перезапуск перезатирает меню тем
        же списком. Вызывается из run() в фоне (прецедент
        _report_restart)."""
        try:
            self.api.set_my_commands([dict(cmd) for cmd in BOT_ADMIN_COMMANDS],
                                     scope='all_private_chats',
                                     language_code='ru')
            base_names = ', '.join('/' + cmd['command']
                                   for cmd in BOT_ADMIN_COMMANDS)
            self.log.info('демон: меню бота запушено: %s (личные чаты)',
                          base_names)
        except Exception as e:
            self.log.warning('демон: меню бота не запушено: %s', e)
        # Меню личного чата владельца: базовое + /status.
        # Bot API ждёт chat_id Integer — ID владельца в конфиге
        # строка; сбой конвертации/вызова — warning.
        aid = self._run.owner_id
        if aid:
            try:
                self.api.set_my_commands(
                    [dict(cmd) for cmd in BOT_ADMIN_CHAT_COMMANDS],
                    scope={'type': 'chat', 'chat_id': int(aid)},
                    language_code='ru')
                admin_names = ', '.join('/' + cmd['command']
                                        for cmd in BOT_ADMIN_CHAT_COMMANDS)
                self.log.info('демон: меню владельца запушено (чат %s): %s',
                              aid, admin_names)
            except Exception as e:
                self.log.warning('демон: меню владельца не запушено '
                                 '(чат %s): %s', aid, e)

    def _restart_busy_hint(self):
        """Подсказка при повторном restart (п46): что держит дренаж
        (занятый ход / размер очереди) и сколько до форс-стопа.
        Вызывается под lock не обязана — состояния берёт под lock."""
        with self.lock:
            busy = self._turn._harness_busy
            pending = (self._turn._harness_q.qsize()
                       if self._turn._harness_q is not None else 0)
            deadline = self._restart._restart_deadline
        hold = []
        if busy:
            hold.append('занят ход харнеса')
        if pending:
            hold.append(f'очередь: {pending}')
        left = (deadline - time.time()) if deadline else 0.0
        if left > 0:
            return ('перезапуск уже выполняется: демон дренирует харнес'
                    + (f' ({", ".join(hold)})' if hold else '')
                    + f' — форс-стоп через ~{left:.0f} с')
        return ('перезапуск уже выполняется: потолок дренажа превышен — '
                'демон завершается (форс-стоп)')

    def _restart_stop(self):
        """Стоп после дренажа: пока worker отвечает или очередь не пуста
        — ждём (ответ-подтверждение должен доехать в чат); потолок
        self._run._drain_timeout (п46: конфиг harness.restart_drain_timeout;
        п50 ч.2: эффективный потолок = max(конфиг, SHELL_MAX_TIMEOUT) —
        «при остановке демон выбирает больший таймаут», решение
        владельца 2026-12-22) — потом форс-стоп (демон не висит вечно).
        """
        deadline = time.time() + self._run._drain_timeout
        while time.time() < deadline:
            with self.lock:
                busy = self._turn._harness_busy
                pending = (self._turn._harness_q.qsize()
                           if self._turn._harness_q is not None else 0)
            if not busy and not pending:
                break
            time.sleep(0.2)
        else:
            self.log.warning('демон: перезапуск — харнес не опустел за '
                             '%g с — форс-стоп', self._run._drain_timeout)
        # Handshake перед стопом (п105, решение владельца
        # 2026-12-24): если замена уже умерла — перезапуск
        # отменяется, старый демон продолжает работу (иначе
        # система оставалась без демона: авто-перезапуск при
        # падении удалён — решение владельца 2026-12-22). Окно
        # grace: замена могла ещё стартовать (валидация/импорты)
        # — смерть в окне есть вердикт; жива после grace — ждёт
        # порт (без нас не продолжит), стоп как раньше. Стаб без
        # poll() (старые тесты) — проверки нет. Остаточный риск:
        # смерть замены в окне между проверкой и освобождением
        # порта — приемлемо (задокументировано в п105).
        proc = self._restart._restart_proc
        poll = getattr(proc, 'poll', None) if proc is not None else None
        if callable(poll):
            deadline = time.time() + self._restart._restart_handshake_grace
            while True:
                rc = poll()
                if rc is not None:
                    with self.lock:
                        self._restart._restarting = False
                        self._restart._restart_deadline = None
                        self._restart._restart_proc = None
                    self.log.warning(
                        'демон: замена не поднялась (код возврата %s) — '
                        'перезапуск отменён: старый демон продолжает '
                        'работу', rc)
                    self._notify_restart_aborted(rc)
                    return
                if time.time() >= deadline:
                    break
                time.sleep(0.2)
        self._restart._stop_reason = 'перезапуск: дренаж завершён'
        self.stop_event.set()

    def _notify_restart_aborted(self, rc):
        """Уведомление об отмене перезапуска (п105): замена демона не
        поднялась — старый демон продолжает работу. Канал —
        _confirm_chat() (личка первого админа, тот же канал, что у
        отчёта п96). Сбой отправки — warning в лог (демон от него не
        падает: отмена уже свершилась)."""
        chat = self._confirm_chat()
        if chat is None:
            self.log.warning('перезапуск отменён: админы не настроены — '
                             'уведомление пропущено')
            return
        note = (f'⚠️ Перезапуск не удался: демон-замена не поднялся '
                f'(код возврата {rc}) — старый демон '
                f'(pid {os.getpid()}) продолжает работу; '
                f'подробности — logs.jsonl')
        try:
            self.api.send_message(chat, note)
            self.log.info('перезапуск отменён: уведомление отправлено '
                          'в чат %s', chat)
        except Exception as e:
            self.log.warning('перезапуск отменён: сбой отправки: %s', e)

"""Voice-воркер демона (п55.4) — вынесен из agentd_interaction.py
(п214, C0302/R0901: семейство голосовых — модульные функции с
демоном аргументом, паттерн п200; тонкие обёртки _voice_* — в
InteractionMixin: run()/shutdown и тесты зовут через self).

Конвейер голосовых: _process_updates ставит голосовое в очередь
(п55.4 — распознавание вне главного цикла опроса), воркер
распознаёт и выполняет хвост записи (история → inbox → очередь
харнеса), квитанция п129 — исход виден отправителю всегда.

п214 (решение владельца 2027-01-02): ограниченный дренаж на стопе
(shutdown ждёт воркер в пределах VOICE_DRAIN_TIMEOUT_SEC),
удержание offset на нераспознанном голосовом (persist_offset в
agentd_util — повторная доставка на рестарте вместо потери) и
журнал фаз (постановка — _voice_queue_put в agentd_util;
скачивание/разбор — там же и voice.py)."""

import queue
import time

from .agentd_util import _harness_offer_common


def voice_apply_result(daemon, update):
    """Применение результата распознавания к записи + причина
    квитанции п129 (любая ошибка или тишина вместо речи).
    Перенос дословный из _voice_transcript_loop. Возврат
    receipt (None — тихо)."""
    # п152 (батч 3, паттерн п55.1): ленивое чтение фасада —
    # тесты патчат agentd._agent_voice_transcript.
    from . import agentd
    _agent_voice_transcript = agentd._agent_voice_transcript
    res = _agent_voice_transcript(daemon.ctx, update)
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


def voice_harness_offer(daemon, cid_s, update):
    """Хвост голосового → очередь харнеса (ход стартует
    независимо от ёмкости inbox; п68: групповое не адресовано
    боту — хода нет). Перенос дословный из
    _voice_transcript_loop."""
    # п152 (батч 3, дедуп R0801 — решение владельца 2026-12-27,
    # прецедент батча 2): общий guard — agentd_util
    _harness_offer_common(daemon, cid_s, update, 'голосовое ')


def voice_receipt(daemon, cid_s, update, receipt):
    """п129: квитанция демона — исход виден отправителю
    всегда (групповой чат не адресован боту — тишина,
    как без хода харнеса). Перенос дословный из
    _voice_transcript_loop."""
    if receipt is None or not daemon._group_addressed(update):
        return
    mid = update.get('message_id')
    head = (f'🎤 Голосовое сообщение #{mid} не распознано'
            if mid is not None
            else '🎤 Голосовое сообщение не распознано')
    daemon.log.info('voice: чат=%s сообщение=%s — %s — '
                    'квитанция отправителю',
                    cid_s, mid, receipt)
    daemon._send_answer(cid_s, f'{head}: {receipt}')


def voice_drain_lost(daemon):
    """Демон остановлен: остаток очереди не теряем молча —
    каждая запись помечается в журнале (политика как у
    переполнения inbox). Перенос дословный из
    _voice_transcript_loop."""
    lost = 0
    while True:
        try:
            # п214: предмет очереди — 5-элементный кортеж
            # (update_id — 5-й элемент)
            (cid_s, update, _line_b, _room,
             _upd_id) = daemon._core._voice_q.get_nowait()
        except queue.Empty:
            break
        lost += 1
        daemon.log.warning('voice: распознавание пропущено — демон '
                           'остановлен чат=%s сообщение=%s',
                           cid_s, update.get('message_id'))
    if lost:
        daemon.log.warning('voice: потеряно записей: %s — демон '
                           'остановлен', lost)


def voice_transcript_loop(daemon):
    """Voice-воркер (п55.4, решение владельца 2026-12-26):
    распознавание голосового + хвост записи (история → inbox →
    очередь харнеса).

    Один воркер = FIFO: два голосовых подряд распознаются и
    ставятся в очередь в порядке arrival (поток на сообщение
    порядок сломал бы). Главный цикл опроса распознаванием не
    блокируется. Демон остановлен: остаток очереди не теряется
    молча — каждая запись помечается в журнале (политика как у
    переполнения inbox); распознаваемое в этот момент —
    дорабатывает хвост (п214: стоп ждёт воркер в пределах
    VOICE_DRAIN_TIMEOUT_SEC — ограниченный дренаж в shutdown).

    п129 (решение владельца 2026-12-26): нераспознанное
    голосовое — квитанция демона в чат (любая ошибка
    распознавания или тишина вместо речи): отправитель всегда
    знает исход; без LLM, при ЛЮБОМ состоянии харнеса
    (прецедент п128). Доставка — после хвоста (аудит не ждёт
    сети), в потоке воркера (принцип п55.4), штатной
    _send_answer (ретраи + очередь отложенной); групповой чат —
    гейт адресации; дедупликации нет — по одной на сообщение.

    п214 (решение владельца 2027-01-02): журнал фаз (взятие в
    распознавание — здесь; скачивание/разбор — agentd_util и
    voice.py): форензика «где застрял» стала видимой (живой
    кейс 2027-01-02: голосовое потеряно в окне перезапуска,
    журнал молчал). Сбой обработки предмета воркер не роняет:
    warning в журнал, следующий предмет обрабатывается (иначе
    один сбой молча убивал бы всю очередь). update_id
    голосового — в предмете очереди (5-й элемент): пока
    голосовое не разобрано, offset демона удерживается на нём
    (persist_offset в agentd_util) — на рестарте оно приедет
    повторной доставкой; разбор освобождает pending (FIFO-голова)."""
    while not daemon.stop_event.is_set():
        try:
            item = daemon._core._voice_q.get(timeout=0.5)
        except queue.Empty:
            continue
        cid_s, update, line_b, room, upd_id = item
        mid = update.get('message_id')
        # п214: маркер in-flight — если дренаж стопа не уложился
        # в таймаут, честный журнал пишет, что именно держит
        # воркер (живой кейс: стоп убил процесс посреди предмета)
        daemon._core._voice_inflight = (cid_s, mid)
        _t0 = time.time()
        daemon.log.info('voice: чат=%s сообщение=%s — взят в '
                        'распознавание', cid_s, mid)
        try:
            receipt = voice_apply_result(daemon, update)
            # Хвост — как хвост главного цикла для обычных
            # сообщений: история (постоянный аудит, независимо от
            # ёмкости inbox; ttl не персистим, п73.2), inbox
            # (ёмкость перепроверяется под lock — гонка harmless:
            # запись отбрасывается со счётчиком), очередь харнеса
            # (ход стартует независимо от ёмкости inbox; п68:
            # групповое не адресовано боту — хода нет) — перенос
            # дословно в хелперы
            if daemon._store._chathistory is not None and not update.get('ttl'):
                daemon._store._chathistory.record(update)
            daemon._record_inbox(update, line_b, room)
            voice_harness_offer(daemon, cid_s, update)
            # п129: квитанция демона — исход виден отправителю всегда
            voice_receipt(daemon, cid_s, update, receipt)
            daemon.log.info('voice: чат=%s сообщение=%s — обработка '
                            'завершена (%.1f с)', cid_s, mid,
                            time.time() - _t0)
        except Exception as e:   # noqa: BLE001 — п214: сбой предмета
            # воркер жив: один сбой не убивает очередь (иначе
            # остаток терялся бы молча — та же политика честности,
            # что у стопа, только без остановки)
            daemon.log.warning('voice: чат=%s сообщение=%s — сбой '
                               'обработки: %s: %s', cid_s, mid,
                               type(e).__name__, e)
        finally:
            # п214: pending освобождается ВСЕГДА (и при успехе, и
            # при ошибке — иначе offset навсегда залип бы на этом
            # голосовом). Воркер один, очередь FIFO — голова
            # pending и есть этот предмет; на случай расхождения
            # (прямая постановка мимо FIFO) — удаление по значению
            with daemon.lock:
                _pending = daemon._core._voice_pending
                if upd_id is not None and upd_id in _pending:
                    _pending.remove(upd_id)
            daemon._core._voice_inflight = None
    # Демон остановлен: остаток очереди не теряем молча
    voice_drain_lost(daemon)

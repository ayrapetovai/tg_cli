"""Ход харнеса демона: очередь, окно объединения, ход, ответ, доставка,
картинки, typing (вынесено из agentd_harness.py — п152 батч 3, 2026-12-27;
миксин AgentDaemon). Хелперы сводки/разбивки (_split_tg_text,
_TURN_SUMMARY_*) — в agentd_harness.py, импортируются отсюда.
Методы используют состояние демона через self."""

import base64
import queue
import threading
import time
from collections import deque

from .agentd_harness import (_TURN_SUMMARY_ARROW, _TURN_SUMMARY_DELIVERY,
                             _TURN_SUMMARY_TOTAL_CAP, _split_tg_text,
                             _turn_summary_line, _turn_summary_tools)
from .agentd_util import (HARNESS_ERROR_TEXT, HARNESS_MERGE_HARD_CAP,
                          HARNESS_MERGE_MAX, HARNESS_SEND_RETRIES,
                          HARNESS_SEND_RETRY_DELAY,
                          HARNESS_TYPING_SAFETY_CAP, HARNESS_VISION_MIME,
                          _agent_image_info, _chat_not_found,
                          _msg_plural)
from .api import TelegramError
from .harness import (HandleHooks, HandleOpts, LLMError, TurnInterrupted, interrupt_text)


class HarnessTurnMixin:
    """Миксин AgentDaemon: методы работают с состоянием демона через self."""

    # Контракт с хостом: значение задаёт AgentDaemon.__init__; pylint не
    # связывает миксин с хост-классом (иначе ложный no-member на
    # aug-присваивании self._inbox.harness_dropped в _harness_enqueue). Дефолт
    # 0 — страховка; атрибут экземпляра хоста перекрывает это значение.
    harness_dropped: int = 0

    def _harness_loop(self):
        """Worker: очередь → окно объединения (п64) → ход с steering
        (_harness_turn: сообщения, пришедшие во время хода, — в
        steer-inbox чата, HARNESS.md «Steering»). Обработка
        последовательная: порядок сообщений чата важен; сообщения
        того же чата/автора, пришедшие близкими, сливаются в один
        ход (_merge_burst). Любой сбой внутри _harness_answer
        логируется и не убивает worker."""
        while not self.stop_event.is_set():
            try:
                item = self._turn._harness_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            cid, d = item
            # busy — для дренажа перезапуска (оп restart): старый демон
            # не останавливается, пока ответ не доехал в чат (ожидание
            # окна объединения — тоже busy: рестарт не уходит посреди
            # пачки)
            self._turn._harness_busy = True
            try:
                mgr = getattr(self._core, '_mcp', None)
                if mgr is not None:
                    # MCP grace (HARNESS.md «MCP: план поддержки», фаза 4):
                    # ждем первую попытку подключения нового сервера
                    # (до 2 с от старта демона) — тулы медленного
                    # сервера попадут в схемы первого хода; на
                    # backoff-повторах не ждем
                    mgr.wait_grace()
                self._harness_turn(cid, self._merge_burst(cid, d))
            except Exception as e:
                self.log.error('harness: сбой обработки чата=%s: %s', cid, e)
            finally:
                self._turn._harness_busy = False

    def _harness_enqueue(self, cid_s, d):
        """Сообщение → харнес: обычная очередь ИЛИ steer-inbox.

        Пока ход этого чата активен (воркер внутри _harness_answer),
        сообщение уходит в steer-inbox чата — харнес внедряет его в
        текущий ход на границе следующего шага (opencode; HARNESS.md
        «Steering»). Фильтр v1: только текст (text/транскрипт) —
        медиа и слэш-команды ждут хода в обычной очереди (внедрение
        медиа посреди хода требует механизма _with_images, команды
        обрабатываются на входе handle — отдельный ход).

        Гейт по автору (п101, решение владельца 2026-12-22): steer —
        только в ход ТОГО ЖЕ автора. Сообщение члена группы во время
        хода владельца в очередь (свой ход, своя сессия) — иначе
        модель видела бы чужие слова как свои (поверхность
        инъекции). Автор неизвестен с обеих сторон (None — записи
        без from.id, фикстуры тестов) — как раньше: steer.

        Флаг и inbox под self.lock — гонки с воркером нет; промах
        гонки harmless: сообщение уходит в очередь и обрабатывается
        следующим ходом (не теряется). Потолок очереди (п52, решение
        владельца 2026-12-26): harness_queue_max записей; переполнение
        — отбрасывание НОВОГО (порядок сообщений чата важен) со
        счётчиком harness_dropped, аудитом и уведомлением в чат
        происхождения."""
        aid = d.get('author_id')
        if (self.cfg.harness_steer and self._steerable(d)
                and self._turn._harness_turn_chat == cid_s
                and aid == getattr(self._turn, '_harness_turn_author', None)):
            with self.lock:
                if (self._turn._harness_turn_chat == cid_s
                        and aid == getattr(self._turn, '_harness_turn_author',
                                           None)):
                    self._turn._harness_steer.setdefault(cid_s, deque()).append(d)
                    self.log.info('harness: steering чат=%s сообщение=%s '
                                  '— в текущий ход', cid_s,
                                  d.get('message_id'))
                    return
        # Потолок очереди (п52): отбрасываем НОВОЕ сообщение. Гонка
        # qsize+put между потоками (опрос и voice-воркер) harmless:
        # потолок — мягкая граница, перебор на единицу допустим
        cap = self.cfg.harness_queue_max
        if 0 < cap <= self._turn._harness_q.qsize():
            with self.lock:
                self._inbox.harness_dropped += 1
                n_dropped = self._inbox.harness_dropped
            self.log.info('harness: очередь переполнена (потолок=%d): '
                          'сообщение отброшено чат=%s автор=%s '
                          'всего=%d', cap, cid_s, aid, n_dropped)
            self._notify_queue_dropped(cid_s, cap)
            return
        self._turn._harness_q.put((cid_s, d))

    def _notify_queue_dropped(self, cid, cap):
        """Уведомление в чат происхождения о недоставке сообщения
        (п52, решение владельца 2026-12-26): очередь харнеса
        переполнена — сообщение до LLM не дошло, отправитель должен
        повторить. Best-effort (прецедент _report_restart): сбой
        отправки — warning в лог, демон жив. Безопасно: входящий
        флуд уже отсекается спам-лимитом (spam_max_per_min)."""
        text = ('⚠️ Сообщение не доставлено ассистенту: очередь '
                f'харнеса переполнена (потолок {cap}) — отправьте '
                'сообщение ещё раз.')
        try:
            self.api.send_message(cid, text)
            self.log.info('harness: уведомление о переполнении очереди '
                          'отправлено чат=%s', cid)
        except Exception as e:
            self.log.warning('harness: уведомление о переполнении '
                             'очереди: сбой отправки чат=%s: %s', cid, e)

    @staticmethod
    def _steerable(d):
        """Фильтр steering v1: текст (или расшифровка голосового),
        без медиа, не слэш-команда. Медиа/команды — обычная
        очередь (см. _harness_enqueue). п119 (решение владельца
        2026-12-25): нажатие кнопки — НЕ steer: обычная очередь
        (в конец, после текущего хода); text у такой записи —
        текст сообщения-контекста, внедрять его в ход не нужно."""
        if d.get('type') == 'callback':
            return False
        text = (d.get('transcript') or d.get('text') or '').strip()
        if not text or d.get('media') or text.startswith('/'):
            return False
        return True

    def _steer_take(self, cid):
        """Steer-inbox → список записей (потреблены; под lock)."""
        out = []
        while True:
            with self.lock:
                dq = self._turn._harness_steer.get(cid)
                if not dq:
                    break
                out.append(dq.popleft())
                if not dq:
                    self._turn._harness_steer.pop(cid, None)
        return out

    def _steer_put_front(self, cid, records):
        """Записи обратно в голову steer-inbox (откат хода —
        LLMError; опencode: «Resume steering input...»). Пустой
        список — no-op (не создаём пустой deque: restore вызывается
        и когда box пуст — LLMError до первой границы шага)."""
        if not records:
            return
        with self.lock:
            dq = self._turn._harness_steer.setdefault(cid, deque())
            for r in reversed(records):
                dq.appendleft(r)

    def _harness_turn(self, cid, d):
        """Ход сообщения + steer-остаток (HARNESS.md «Steering»).

        Ход идёт с steer-inbox чата (воркер-колбэки _harness_answer);
        после хода остаток — сообщения, пришедшие во время финальной
        генерации LLM (тулов уже не было — границ шага не наступит) —
        становится НЕМЕДЛЕННЫМ новым ходом (аналог doorbell opencode:
        pending между ходами запускает следующий drain). Цикл
        завершается: каждый ход потребляет inbox на границах;
        новые сообщения во время остаточного хода — снова steer.
        Аномальный крах хода (не LLMError): остаток не обрабатывается
        и не возвращается в очередь (петля падений) — warning в лог;
        сами сообщения переживают в истории чата (аудит)."""
        while True:
            with self.lock:
                self._turn._harness_turn_chat = cid
                # п101-фикс (v1.48.201): автор сообщения хода — для
                # гейта _harness_enqueue (steer — только в ход того же
                # автора). До фикса НЕ устанавливался: гейт всегда
                # видел None — steering перестал работать для реальных
                # сообщений (живой кейс владельца 2026-12-22: вопросы
                # во время хода ждали очереди 4,5 минуты). Слитая
                # пачка/остаток наследуют author_id (п64)
                self._turn._harness_turn_author = d.get('author_id')
            # п50: сброс жёсткого прерывания — событие и ручка
            # разрыва живут только текущий ход (после установки
            # чата хода: /stop между здесь и чекпоинтами поймаётся)
            self._turn._harness_stop.clear()
            _abort = self._turn._harness_abort
            if _abort is not None:
                _abort.reset()
            crashed = False
            # п100: потреблённые ходом steer-записи (drain внутри
            # _harness_answer) — для курсора «прочитано»; restore
            # (откат LLMError/прерывание) сам очищает список —
            # возвращённые записи повторит следующий ход
            steer_out = []
            try:
                self._harness_answer(cid, d, steer_out)
            except Exception:
                # аномальный сбой хода (LLMError _harness_answer гасит
                # сам — сюда не доходит): остаток не переживёт падение
                crashed = True
                raise
            finally:
                with self.lock:
                    self._turn._harness_turn_chat = None
                    self._turn._harness_turn_author = None   # п101: гейт снят
                    leftover = self._turn._harness_steer.pop(cid, None)
                if crashed and leftover:
                    # обратно в очередь НЕ кладём: падение детерминиро-
                    # вано — остаток зациклил бы воркер; фиксируем
                    # честно (сообщение в истории чата — аудит)
                    self.log.warning('harness: steering чат=%s остаток=%s '
                                     '— ход упал, остаток не обработан',
                                     cid, len(leftover))
            # п100: ход завершён — курсор «прочитано» вперёд по
            # обработанным записям (батч+sources и потреблённый
            # steer). До строки при крахе не доходим: бэклог
            # остаётся видимым
            self._harness_mark_read(self._turn_records(d) + steer_out)
            if not leftover:
                return
            self.log.info('harness: steering чат=%s остаток=%s — '
                          'новый ход', cid, len(leftover))
            d = (self._merge_records(list(leftover))
                 if len(leftover) > 1 else leftover[0])

    def _merge_burst(self, cid, d):
        """Окно объединения сообщений (п64): сообщения того же чата и
        автора, пришедшие в течение harness.merge_window после первого,
        сливаются в один ход.

        Зачем ожидание, а не группировка на приёме: long-polling
        Bot API возвращается на ПЕРВОМ апдейте, поэтому пачка («сохрани
        этот файл» + картинка в одну секунду) попадает в РАЗНЫЕ батчи
        опроса; простаивающий воркер хватает первое сообщение раньше,
        чем второе ляжет в очередь. Индикатор «печатает…» в фазе
        ожидания НЕ поднимается (_harness_typing стартует в
        _harness_answer — когда ход реально начался; решение
        владельца 2026-12-19). Чужие чаты не ждут: их записи
        возвращаются в очередь (порядок внутри чата сохранён — он
        важен; перекрёстный порядок чатов не важен: сессии
        независимы)."""
        # п110 (решение владельца 2026-12-25): реакция — всегда
        # отдельный ход, не сливается ни с сообщениями, ни наоборот
        if d.get('type') == 'reaction':
            return d
        win = self._ui._merge_window
        if win <= 0:
            return d
        deadline = time.time() + min(win, HARNESS_MERGE_HARD_CAP)
        sources = [d]
        held = []
        while (len(sources) < HARNESS_MERGE_MAX
               and not self.stop_event.is_set()):
            remain = deadline - time.time()
            if remain <= 0:
                break
            try:
                nxt = self._turn._harness_q.get(timeout=min(remain, 0.5))
            except queue.Empty:
                continue
            if nxt is None:            # сигнал остановки — не теряем
                self._turn._harness_q.put(nxt)
                break
            ncid, nd = nxt
            if (ncid == cid
                    and nd.get('author_id') == d.get('author_id')
                    and nd.get('type') != 'reaction'):   # п110
                sources.append(nd)
            else:
                held.append(nxt)
        for h in held:
            self._turn._harness_q.put(h)
        if len(sources) == 1:
            return d
        self.log.info('harness: слитно чат=%s сообщений=%s',
                      cid, len(sources))
        return self._merge_records(sources)

    @staticmethod
    def _merge_records(sources):
        """Склейка пачки в одну запись хода (п64).

        Текст и картинки берутся из ВСЕХ сообщений (_harness_input_text
        и _harness_images работают по sources — порядок прихода
        сохранён). Осевой — последнее сообщение: message_id/reply_to/
        медиа-поля указывают на самое свежее (save_media «текущее
        сообщение» п58.2-п58.3 и контекст ответа — про него).
        ask_slot — у каждого ask-сообщения свой: собираем в ask_slots
        (ответ уйдёт всем CLI-клиентам пачки)."""
        merged = dict(sources[-1])
        merged.pop('ask_slot', None)
        slots = [s['ask_slot'] for s in sources if s.get('ask_slot')]
        if slots:
            merged['ask_slots'] = slots
        merged['sources'] = sources
        return merged

    def _send_answer(self, cid, text):
        """Доставка ответа харнеса в чат с ретраями (сетевые сбои Telegram
        transient): при TelegramError повтор через HARNESS_SEND_RETRY_DELAY,
        всего HARNESS_SEND_RETRIES попыток. Длинный текст (> TG_TEXT_CAP —
        лимит sendMessage Telegram) делится на части по границам строк
        (_split_tg_text, п147 — инцидент 2026-12-27: постоянный отказ
        «message is too long» ретраи не лечат): каждая часть — своё
        сообщение со своим ретраем; недоставленный остаток (начиная
        с не ушедшей части) уходит в очередь отложенной отправки
        отдельными записями —
        ответ не теряется молча, очередь сама дошлёт через минуту или
        пометит error в статусе.

        Markdown-политика как у инструмента send (_md_kwargs): конфиг
        send_md по умолчанию true — ответ модели конвертируется в HTML
        с parse_mode=HTML, иначе Telegram показывает разметку как есть."""
        kwargs, need_md = self._md_kwargs({})
        orig_text = text      # для журнала — оригинал до md-конвертации
        text = self._md_text(text, need_md)
        chunks = _split_tg_text(text,
                                tag_safe=bool(kwargs.get('parse_mode')))
        total = len(chunks)

        def _send_chunk(chunk, idx):
            """Одна часть: цикл ретраев (backoff; 429 retry_after —
            уважается, п73.3). True — доставлена."""
            delay = HARNESS_SEND_RETRY_DELAY
            for attempt in range(1, HARNESS_SEND_RETRIES + 1):
                try:
                    msg = self.api.send_message(cid, chunk, **kwargs)
                    self._log_sent(cid, msg, orig_text if total == 1
                                   else chunk, 'answer')
                    return True
                except TelegramError as e:
                    self.log.error('harness: не отправлен ответ чат=%s '
                                   '(попытка %s/%s)%s: %s',
                                   cid, attempt, HARNESS_SEND_RETRIES,
                                   f' часть {idx + 1}/{total}'
                                   if total > 1 else '', e)
                    if attempt == 1 and _chat_not_found(e):
                        # п102 (решение владельца 2026-12-25): отдельная
                        # пометка — сырой ошибки API недостаточно для
                        # диагностики; один раз (дальнейшие попытки — та
                        # же ошибка, шум не нужен)
                        self.log.warning('harness: чат=%s — chat not found: '
                                         'чат, вероятно, удалён или бот '
                                         'исключён', cid)
                    if attempt < HARNESS_SEND_RETRIES:
                        # 429: серверная пауза (п73.3) — не жать, уважать её
                        ra = getattr(e, 'retry_after', None)
                        if ra and ra > delay:
                            delay = ra
                        time.sleep(delay)
                        delay *= 2
            return False

        for idx, chunk in enumerate(chunks):
            if _send_chunk(chunk, idx):
                continue
            # Часть не ушла (попытки исчерпаны) — остаток (с этой) в
            # очередь отложенной отправки: по записи на часть (каждая
            # ≤ TG_TEXT_CAP), порядок сохраняется; доставленные части
            # не дублируются
            with self.lock:
                for rest in chunks[idx:]:
                    self._run.queue.append({
                        'send_at': time.time() + 60,
                        'chat': cid, 'text': rest,
                        'kwargs': dict(kwargs),
                        'tries': 2
                    })
                # Реестр (п108.2): страховка переживает рестарт
                self._rt_save_queue()
            self.log.warning('harness: ответ чат=%s не доставлен, передан в '
                             'очередь отложенной отправки', cid)
            return False
        return True

    def _live_summary_hook(self, cid):
        """п118.1 (решение владельца 2026-12-25): verbose — ЖИВАЯ
        сводка активности хода. Callback передаётся харнесу
        (handle(on_activity=...)) и вызывается на каждой границе
        итерации с тулзами (до исполнения тулзов): демон ведёт
        сообщение-сводку в чате БЕЗ участия LLM.

        Первая строка создаёт отдельное сообщение (send); следующие
        строки растут правкой (edit_message_text — полный блок всех
        строк). Решение владельца: «в виде отдельного сообщения-
        сводки, которое растёт» — дописываем в уже созданное в ходе
        сообщение, если оно есть. Соседний повтор (та же строка
        дважды) — не тихий пропуск, а счётчик: у предыдущей строки
        ×N (решение владельца 2026-12-25, вариант 1: статистика
        вызовов на каждом шаге — суффикс состава тулзов в скобках
        _turn_summary_tools + счётчик повторов). Каждая строка
        блока начинается со стрелки «→ » (_TURN_SUMMARY_ARROW,
        уточнение 2026-12-25): наррации многострочные, без маркера
        границы строк не читаются. Рендер — та же
        markdown-политика, что у ответа (_md_kwargs/_md_text).

        п118.2 (решение владельца 2026-12-25, вариант 1): доставка
        посреди хода — отчёт модели (send/send_media/forward)
        ЗАКРЫВАЕТ сводку: следующая строка начинает НОВОЕ сообщение
        под отчётом (только новые строки; старая сводка остаётся
        записью ранних шагов). Иначе сводка росла бы правкой НАД
        отчётом — хронология рвалась бы (наблюдение владельца в
        живом тесте).

        Сводка — мета, не контент: в chat_history и sent_log не
        пишется (история хранит ответ). Провалы (сеть/Telegram,
        сообщение удалено, лимит 4096) — журнал, рост сводки
        прекращается, ход НЕ роняем (hook вызывается из цикла
        харнеса). Потолок суммы — _TURN_SUMMARY_TOTAL_CAP."""
        state = {'mid': None, 'lines': [],
                 'dead': False, 'capped': False, 'reopen': False}

        def hook(act):
            if state['dead'] or state['capped']:
                return
            line = _turn_summary_line(act)
            # п118.2 (решение владельца 2026-12-25, вариант 1):
            # доставка посреди хода — отчёт модели (send/send_media/
            # forward) ЗАКРЫВАЕТ сводку: следующая строка начинает
            # НОВОЕ сообщение-сводку под отчётом (старая остаётся
            # записью ранних шагов, в новой — только новые строки).
            # Иначе сводка росла бы ПРАВКОЙ над отчётом — хронология
            # рвалась бы (свежий контент выше свежего отчёта). Хук
            # зовётся ДО исполнения тулзов — доставочный тул в act
            # означает, что доставка будет сразу после этого вызова.
            delivered = any(str(t or '') in _TURN_SUMMARY_DELIVERY
                            for t in (act.get('tools') or ()))
            if not line:
                if delivered:
                    state['reopen'] = True
                return   # вклад пуст (доставочные тулзы)
            reopened = state['reopen']
            if reopened:
                state['reopen'] = False
                state['mid'] = None      # новое сообщение — только
                state['lines'] = []     # новые строки хода
            if state['lines'] and state['lines'][-1][0] == line:
                state['lines'][-1][1] += 1   # соседний повтор — ×N
            else:
                state['lines'].append([line, 1])
            joined = '\n'.join(
                _TURN_SUMMARY_ARROW + l + (f' ×{c}' if c > 1 else '')
                for l, c in state['lines'])
            if len(joined) > _TURN_SUMMARY_TOTAL_CAP:
                state['capped'] = True
                self.log.info('harness: сводка хода чат=%s — сумма '
                              'строк легла в потолок (%s), сообщение '
                              'не растёт', cid, _TURN_SUMMARY_TOTAL_CAP)
                return
            kwargs, need_md = self._md_kwargs({})
            block = self._md_text(joined, need_md)
            try:
                if state['mid'] is None:
                    msg = self.api.send_message(cid, block, **kwargs)
                    state['mid'] = msg.get('message_id')
                    self.log.info('harness: сводка хода чат=%s создана%s, '
                                  'сообщение=%s', cid,
                                  ' (после отчёта модели)' if reopened
                                  else '', state['mid'])
                else:
                    self.api.edit_message_text(cid, state['mid'], block,
                                               **kwargs)
                if delivered:
                    # отчёт модели уйдёт НИЖЕ текущей сводки —
                    # следующая строка начинает новое сообщение
                    state['reopen'] = True
            except TelegramError as e:
                # Провал (сеть, сообщение удалено, лимит) — журнал,
                # рост прекращаем: сводка косметика, ход продолжается
                self.log.warning('harness: сводка хода чат=%s сбой: %s '
                                 '— рост сводки прекращён', cid, e)
                state['dead'] = True
                return

        return hook

    def _harness_images(self, cid, d):
        """Картинка сообщения → (images, notes) для харнеса (п58).

        Слитный ход п64 (sources): картинка каждого сообщения пачки —
        сбой/пропуск одного не мешает другим.

        images: [{'name', 'mime', 'url'}] — url data-URL base64;
        notes: честные пометки о пропуске/сбое (нет file_id, потолок
        размера, ошибка скачивания) — текст уходит модели, ответ
        остаётся честным, а не молчанием. Не-картинка → ([], []).

        Скачивание ТОЛЬКО В ПАМЯТЬ (п58.1): bytes → base64 → data-URL,
        на диск ничего не пишется (чувствительные образы не должны
        оставлять следов; уборка temp-каталога при жёстком убийстве
        процесса — best effort). bot: fetch_file по file_id;
        user-режим (MTProto) — fetch_message (чат, message_id);
        дисковые download_file/download_message не трогаем (agent
        download, транскрипция голосовых — движку нужен путь файла).
        Потолок размера — HARNESS_VISION_MAX_BYTES (data-URL
        раздувает payload и повторяется каждый раунд хода);
        mime — по расширению записи (photo — JPEG от Telegram,
        документ — расширение file_name).

        п58.2: байты успешно скачанных картинок копятся в
        self._turn_ctx._harness_media (сброс в начале каждого хода) — для
        инструмента save_media: модель может записать картинку
        текущего сообщения на диск по явному запросу (автоматически
        на диск ничего не пишется — privacy п58.1 сохраняется).
        """
        # п152 (батч 3, паттерн п55.1): ленивое чтение — тесты
        # патчат agentd_harness.HARNESS_VISION_MAX_BYTES.
        from . import agentd_harness
        HARNESS_VISION_MAX_BYTES = agentd_harness.HARNESS_VISION_MAX_BYTES
        self._turn_ctx._harness_media = []   # п58.2: байты только текущего хода
        images, notes = [], []
        for s in (d.get('sources') or [d]):
            info = _agent_image_info(s)
            if info is None:
                continue
            name, ext = info
            try:
                if hasattr(self.api, 'download_message'):   # user-режим
                    data = self.api.fetch_message(s['chat_id'],
                                                  s['message_id'])
                elif s.get('file_id'):                      # bot: file_id
                    data = self.api.fetch_file(s['file_id'])
                else:
                    data = None
                if data is None:
                    notes.append(f'изображение {name}: нет file_id — '
                                 'модели не отправлено')
                    continue
                size = len(data)
                if size > HARNESS_VISION_MAX_BYTES:
                    mib = 1024 * 1024
                    notes.append(f'изображение {name}: {size // mib} МБ — '
                                 f'потолок {HARNESS_VISION_MAX_BYTES // mib} '
                                 'МБ, модели не отправлено')
                    self.log.warning('harness: изображение пропущено '
                                     'чат=%s сообщение=%s: размер %s байт',
                                     cid, s.get('message_id'), size)
                    continue
                mime = HARNESS_VISION_MIME.get(ext, 'image/jpeg')
                images.append({'name': name, 'mime': mime,
                               'url': f'data:{mime};base64,{base64.b64encode(data).decode("ascii")}'})
                self._turn_ctx._harness_media.append(
                    {'name': name, 'mime': mime, 'data': data,
                     'message_id': s.get('message_id')})   # п58.2: save_media
                self.log.info('harness: изображение чат=%s сообщение=%s '
                              'имя=%s mime=%s байт=%s',
                              cid, s.get('message_id'), name, mime, size)
            except Exception as e:   # noqa: BLE001 — сбой скачивания сессию не рвёт
                notes.append(f'изображение {name}: не удалось скачать '
                             f'({type(e).__name__}: {e})')
                self.log.warning('harness: изображение пропущено чат=%s '
                                 'сообщение=%s: %s',
                                 cid, s.get('message_id'), e)
        return images, notes

    def _forward_marker(self, d):
        """Маркер пересылки для модели (запрос владельца 2026-12-22):
        «[переслано: ...]». С источником — «[переслано: оригинал —
        чат C, сообщение #M, от <имя>]» (forward_chat/forward_mid — из
        Bot API для каналов, из зеркала для личного чата — фикс
        v1.48.180; автор — решение владельца 2026-12-22: из записи
        зеркала, автор ОРИГИНАЛА); без источника — честное
        «[переслано: источник оригинала не определён]» — модель не
        спутает копию с оригиналом."""
        if not d.get('forwarded'):
            return ''
        if (d.get('forward_chat') is not None
                and d.get('forward_mid') is not None):
            src = (f'[переслано: оригинал — чат {d["forward_chat"]}, '
                   f'сообщение #{d["forward_mid"]}')
            author = d.get('forward_author')
            if author:
                src += f', от {author}'
            return src + '] '
        return '[переслано: источник оригинала не определён] '

    @staticmethod
    def _author_tag(d):
        """Автор в маркере сообщения (п101, слой идентичности —
        решение владельца 2026-12-22): в ГРУППОВЫХ чатах модель
        должна видеть, чьи слова — команды даёт только владелец
        (пометка «владелец»; авторитет — в правиле промпта).
        Личный чат — '' (один участник: метка была бы шумом).
        author_id — из Telegram (подделать нельзя); имя —
        отображаемое имя записи (_agent_msg); когда имя совпало с
        id (фолбэк _agent_msg) — только id без кавычек."""
        if d.get('chat_type') not in ('group', 'supergroup'):
            return ''
        aid = d.get('author_id')
        aid_s = str(aid) if aid is not None else None
        name = d.get('author')
        owner = ', владелец' if d.get('admin') else ''
        if aid_s and name and name != aid_s:
            return f' — автор «{name}» ({aid_s}{owner})'
        if aid_s:
            return f' — автор {aid_s}{owner}'
        if name:
            return f' — автор «{name}»'
        return ' — автор неизвестен'

    def _media_label(self, d):
        """Метка медиа без текста («[видео: IMG_1885.mp4]») — для
        пересланных медиа-сообщений: модель должна видеть, что за
        сообщение (запрос владельца 2026-12-22). Ключи — как в
        записи (Bot API); метки русские (как _REPLY_TYPE_LABELS,
        п63); неизвестный тип — сырое значение."""
        media = d.get('media')
        if not media:
            return ''
        labels = {'photo': 'изображение', 'document': 'документ',
                  'video_note': 'голосовое сообщение',
                  'voice': 'голосовое сообщение', 'audio': 'аудио',
                  'animation': 'анимация', 'video': 'видео',
                  'sticker': 'стикер'}
        label = labels.get(media, media)
        name = d.get('file_name')
        return f'[{label}: {name}]' if name else f'[{label}]'

    def _input_text_batch(self, srcs):
        """Слитный ход п64 (sources): текст каждого сообщения — своей
        строкой в порядке прихода; для пачки > 1 — заголовок «[пачка:
        ...]» (решение владельца 2026-12-22: демон сам связывает
        склеенные сообщения; выбор модели через agent ask — ссылки
        вперёд/назад дублировали бы порядок прихода и засоряли
        строки; заголовок даёт факт пачки + установку «одно
        непрерывное сообщение» для ссылок вида «это/то сообщение»).
        Перенос дословный из _harness_input_text."""
        lines = [p for p in (self._harness_input_text(s)
                             for s in srcs) if p]
        if not lines:
            return ''          # пачка без текста (всё медиа) — пусто
        if len(srcs) > 1:
            n = len(srcs)
            ids = ', '.join(f'#{s["message_id"]}'
                            for s in srcs
                            if s.get('message_id') is not None)
            seg = f'{n} {_msg_plural(n)} пришли слитно'
            if ids:
                seg += f', порядок: {ids}'
            head = (f'[пачка: {seg} — воспринимай как одно '
                    'непрерывное сообщение]')
            return '\n'.join([head] + lines)
        return '\n'.join(lines)

    def _reaction_text(self, d):
        """п110 (решение владельца 2026-12-25): реакция — строка для
        модели (кто на какое сообщение какую реакцию поставил);
        перенос дословный из _harness_input_text."""
        mid = d.get('message_id')
        who = d.get('author')
        aid = d.get('author_id')
        if who and aid:
            who_s = f'«{who}» ({aid})'
        elif who:
            who_s = f'«{who}»'
        elif aid:
            who_s = str(aid)
        else:
            who_s = '?'
        head = f'[сообщение #{mid}: ' if mid is not None else '['
        emo = (d.get('reaction') or '').strip()
        if emo:
            return f'{head}реакция от {who_s} — {emo}]'
        return f'{head}{who_s} убрал реакцию]'

    def _harness_input_text(self, d):
        """Текст сообщения для харнеса: расшифровка голосового, иначе
        текст; метка номера сообщения «[сообщение #N]» (решение
        владельца 2026-12-20: mid для react модель берёт сразу, без
        поиска по истории; для слитного хода — по одной на каждый
        source; п101 2026-12-22: в групповых чатах метка несёт
        автора — «[сообщение #N — автор «Имя» (id, владелец)]»);
        маркер пересылки «[переслано: ...]» с источником
        оригинала (запрос владельца 2026-12-22); если админ ответил на
        сообщение — префикс с номером и цитатой (reply_to/reply_text
        есть в записи inbox), чтобы модель видела, на что указал
        админ. Медиа без текста — '' (молча пропускаем); исключение —
        пересылка: маркер + метка медиа (модель должна видеть
        пересланное сообщение). Слитный ход п64 (sources): текст
        каждого сообщения — своей строкой в порядке прихода
        (маркеры/расшифровки — как у одиночного); для пачки > 1 —
        заголовок «[пачка: ...]» (решение владельца 2026-12-22:
        демон сам связывает склеенные сообщения; выбор модели через
        agent ask — ссылки вперёд/назад дублировали бы порядок
        прихода и засоряли строки; заголовок даёт факт пачки +
        установку «одно непрерывное сообщение» для ссылок вида
        «это/то сообщение»). п110 (решение владельца 2026-12-25):
        реакция (type=reaction) — строка «кто на какое сообщение
        чем отреагировал»; реакции всегда отдельный ход (не сливаются
        в п64, не идут в steer); системный промпт не меняется."""
        srcs = d.get('sources')
        if srcs:
            # слитный ход п64 — _input_text_batch (перенос дословный)
            return self._input_text_batch(srcs)
        # п110 (решение владельца 2026-12-25): реакция — строка для
        # модели — _reaction_text (перенос дословный);
        # _harness_answer больше не съедает её пустым текстом
        if d.get('type') == 'reaction':
            return self._reaction_text(d)
        # п119 (решение владельца 2026-12-25): нажатие опросной
        # кнопки — строка для модели (номер варианта + сообщение-
        # контекст); клавиатуру демон гасит на приёме
        # (_drop_poll_kbd). Без ветки запись была бы дублем текста
        # сообщения-контекста — data кнопки терялась бы
        if d.get('type') == 'callback':
            return self._input_text_callback(d)
        return self._input_text_plain(d)

    def _input_text_callback(self, d):
        """Строка нажатия опросной кнопки (п119): номер варианта +
        сообщение-контекст; без message_id — короткая метка. Перенос
        дословный из _harness_input_text (п153 R0911)."""
        mid = d.get('message_id')
        data = str(d.get('data') or '').strip()
        if mid is not None:
            head = (f'[нажатие кнопки «{data}» на сообщении #{mid}'
                    if data else
                    f'[нажатие кнопки на сообщении #{mid}')
            return head + self._author_tag(d) + ']'
        return '[нажатие кнопки]'

    def _input_text_plain(self, d):
        """Текст сообщения: расшифровка голосового, иначе текст;
        метка «[сообщение #N]» (п101), маркер пересылки, префикс
        ответа; медиа без текста — '' (молчаливый пропуск), кроме
        пересланного (маркер + метка медиа). Перенос дословный из
        _harness_input_text (п153 R0911)."""
        text = (d.get('transcript') or d.get('text') or '').strip()
        fwd = self._forward_marker(d)
        if not text:
            if fwd:
                # пересланное медиа без текста — строка с маркером и
                # меткой (молчаливый пропуск скрыл бы сообщение от
                # модели — запрос владельца 2026-12-22)
                mid0 = d.get('message_id')
                head0 = (f'[сообщение #{mid0}'
                         f'{self._author_tag(d)}] '
                         if mid0 is not None else '')
                return head0 + fwd + self._media_label(d)
            return ''
        mid = d.get('message_id')
        # п101: в групповых чатах маркер несёт автора сообщения
        head = (f'[сообщение #{mid}{self._author_tag(d)}] '
                if mid is not None else '')
        head += fwd
        if d.get('reply_to'):
            frag = d.get('reply_text') or ''
            head += (f'[ответ на #{d["reply_to"]}: «{frag}»] ' if frag
                     else f'[ответ на #{d["reply_to"]}] ')
        return head + text

    def _harness_answer(self, cid, d, steer_out=None):
        """Сообщение → LLM → ответ в чат. «Печатает…» держится всё
        время хода (решение владельца 2026-12-18); ошибка модели —
        честный ответ в чат (детали — в logs.jsonl, провайдер в чат не
        светится).

        steer_out (п100) — список для потреблённых ходом steer-
        записей (курсор «прочитано» двигает _harness_turn); restore
        (откат) список очищает — возвращённые записи повторит
        следующий ход.

        Текст сообщения: _harness_input_text (расшифровка голосового /
        текст + контекст ответа). Картинка (п58): _harness_images —
        частями запроса модели; пометки о пропуске/сбое (потолок
        размера, скачивание) — честный текст для модели. Медиа без
        текста, кроме картинок, — не на что отвечать (молча
        пропускаем, как раньше). Слитный ход п64 (sources): текст и
        картинки всех сообщений пачки — один ход модели.
        """
        turn = self._harness_turn_input(cid, d)
        if turn is None:
            return
        text, images = turn
        self._harness_turn_context(cid, d)
        done = threading.Event()
        threading.Thread(target=self._harness_typing, args=(cid, done),
                         daemon=True).start()
        r = None
        # п64: ask-слот у каждого сообщения пачки свой — ответ уйдёт всем
        ask_slots = (d.get('ask_slots')
                     or ([d['ask_slot']] if d.get('ask_slot') else []))
        # Steering (HARNESS.md «Steering»): колбэки steer-inbox для
        # границ шага хода (harness._loop). box — потреблённые записи
        # хода: при откате LLMError restore кладёт их обратно в голову
        # inbox (следующий ход повторит); при успехе box просто
        # умирает вместе с вызовом
        steer_box = []
        # п100: потреблённые записи — также в steer_out (для курсора);
        # restore их очищает (записи вернулись в inbox чата —
        # следующий ход повторит, «прочитано» их ещё не пометило)

        def _steer_drain():
            items = self._steer_take(cid)
            if not items:
                return []
            steer_box.extend(items)
            if steer_out is not None:
                steer_out.extend(items)
            parts = [t for t in (self._harness_input_text(x)
                                 for x in items) if t]
            # несколько сообщений — одна user-строка (стиль п64)
            return ['\n'.join(parts)] if parts else []

        def _steer_restore():
            self._steer_put_front(cid, steer_box)
            steer_box.clear()
            if steer_out is not None:
                steer_out.clear()

        err = False
        try:
            # п118.1: verbose — живая сводка активности хода:
            # callback харнесу (on_activity), вызывается на каждой
            # границе итерации с тулзами. Гейт: только ход админа
            # (user-роли всегда dialog — решение 2026-12-25).
            # /status до сюда не доходит (п128: команду потребляет
            # демон до очереди харнеса)
            verb = getattr(self.cfg, 'harness_verbosity', 'dialog')
            on_activity = (self._live_summary_hook(cid)
                           if self._turn_ctx._harness_is_admin
                           and verb == 'verbose' else None)
            r = self._core.harness.handle(
                cid, text,
                opts=HandleOpts(is_admin=bool(d.get('admin')),
                                author_id=d.get('author_id'),
                                images=images or None, chat_title=d.get('chat'),
                                session_key=self._turn_ctx._harness_session_key),
                hooks=HandleHooks(steer_drain=_steer_drain,
                                  steer_restore=_steer_restore,
                                  on_activity=on_activity))
            answer = r.get('text') or ''
        except LLMError as e:
            self.log.error('harness: ошибка модели чат=%s: %s', cid, e)
            answer = HARNESS_ERROR_TEXT
            err = True    # п66/п84: сбой модели — системное уведомление,
                          # доставляется всегда
        except TurnInterrupted as e:
            # п50: страховка — handle сам гасит прерывание и
            # возвращает квитанцию; сюда доходит лишь фаза вне
            # чекпоинтов цикла. Квитанция — системная (доставка
            # всегда); история уже откачена внутри handle
            self.log.info('harness: ход прерван чат=%s: %s', cid, e)
            answer = interrupt_text(e)
            err = True
        finally:
            done.set()
            self._turn_ctx._harness_media = []   # п58.2: байты не держим после хода
            self._turn_ctx._harness_msg = None   # п58.3: запись хода тоже
        for slot in ask_slots:
            # ask (п42): результат уходит сокет-клиенту (CLI). done.set()
            # ДО _send_answer — CLI не блокируется ретраями доставки в
            # чат; ход при этом обычный (вариант А: ответ доедет и в
            # чат). Ветка LLMError: CLI получает ту же ошибку, что чат.
            # Аномальные сбои (не LLMError) слот не заполняют — CLI
            # получит timed_out (безопасно by design, п42).
            slot['result'] = {
                'text': answer,
                'iterations': (r or {}).get('iterations'),
                'usage': (r or {}).get('usage')}
            slot['done'].set()
        self._harness_deliver(cid, d, r, answer, err)

    def _harness_turn_input(self, cid, d):
        """Текст хода + картинки: расшифровка/текст с контекстом ответа
        (_harness_input_text), пометки о картинках (_harness_images),
        картинка без текста — метка вложения. None — на что отвечать
        не на что (молча пропускаем). Перенос дословный из
        _harness_answer."""
        text = self._harness_input_text(d)
        images, notes = self._harness_images(cid, d)
        if notes:
            text = (text + '\n' if text else '') + '\n'.join(notes)
        if not text and images:
            # картинка без текста: метка вложения — модель видит
            # изображение частями запроса, в истории остаётся метка;
            # метка номера сообщения — как у текста (mid для react;
            # п101: в группах — с автором)
            mid = d.get('message_id')
            mark = (f'[сообщение #{mid}{self._author_tag(d)}] '
                    if mid is not None else '')
            text = mark + '[приложено изображение: ' + ', '.join(
                im['name'] for im in images) + ']'
        if not text:
            return None
        return text, images

    def _harness_turn_context(self, cid, d):
        """Контекст хода перед запросом: чат для shell (TGCLI_CHAT_ID),
        ключ сессии (п101: изоляция в группах), админ-флаг (п56),
        запись хода (п58.3), лог запроса. Перенос дословный из
        _harness_answer."""
        self._turn_ctx._harness_chat = cid    # контекст для shell (TGCLI_CHAT_ID)
        # Ключ сессии хода (п101, изоляция в группах — решение
        # владельца 2026-12-22): ход члена группы и ход владельца
        # живут в РАЗНЫХ сессиях (истории не смешиваются: чужие
        # тул-результаты и чужой текст не видны админ-ходу и
        # наоборот). Личный чат — chat_id, как раньше (один
        # участник). _harness_session/cd — про эту сессию
        self._turn_ctx._harness_session_key = cid
        if d.get('chat_type') in ('group', 'supergroup'):
            aid_s = d.get('author_id')
            if aid_s is not None:
                self._turn_ctx._harness_session_key = f'{cid}:{aid_s}'
        self._turn_ctx._harness_is_admin = bool(d.get('admin'))    # п56: cd только админу
        self._turn_ctx._harness_msg = d       # п58.3: reply_to для save_media
        n_src = len(d.get('sources') or ())
        self.log.info('harness: запрос чат=%s сообщение=%s админ=%s%s',
                      cid, d.get('message_id'), bool(d.get('admin')),
                      f' слитно={n_src}' if n_src else '')

    def _harness_deliver(self, cid, d, r, answer, err):
        """Доставка финального текста в чат + лог итога хода. Пустой
        ответ — молча выход. Перенос дословный из _harness_answer."""
        if not answer:
            return
        # Доставка (п84, решение владельца 2026-12-21; п85 — стиль):
        # системные ответы (сбой модели, квитанция /wipe, потолок
        # токенов) доставляются всегда — модель их не видела и не
        # отправит тулом. Ход модели: если в последнем тул-раунде был
        # успешный доставочный вызов (r['sent']), финальный текст
        # внутренний (единый канал, без дублей); иначе демон
        # доставляет финальный текст сам — п85: это обычный путь
        # админ-хода (просто текст), send остаётся для контроля
        # (другой чат, цитата, account, квитанция). У user-роли
        # тулов нет — их финал демон доставляет всегда.
        is_admin_turn = bool(d.get('admin'))
        r_sent = bool((r or {}).get('sent'))
        system_answer = err or (r or {}).get('system')
        if system_answer or not r_sent:
            self._send_answer(cid, answer)
            # доставка демоном в админском чате — наблюдаемое
            # событие в логе (п85: обычный путь финала без send;
            # п87: маркер переименован — «доставка=страховка» →
            # «доставка=демон»: после п85 это норма, не страховка;
            # старые записи лога остаются со старым именем)
            mark = (' доставка=демон' if is_admin_turn and not r_sent
                    and not system_answer else '')
        else:
            # п69: итог доставлен send-тулом — финальный текст
            # внутренний (единый канал, без дублей)
            mark = ' доставка=тул'
        # п71: токены — нетто (вал минус кэш-чтения), кэш отдельно
        u = (r or {}).get('usage') or {}
        cached = u.get('cached_tokens') or 0
        net = max(0, (u.get('total_tokens') or 0) - cached)
        self.log.info('harness: ответ чат=%s длина=%s итераций=%s токенов=%s (кэш=%s)%s',
                      cid, len(answer), (r or {}).get('iterations'),
                      net, cached, mark)

    def _harness_typing(self, cid, done, cap=None):
        """Поддержание «печатает…» на всё время жизни хода (решение
        владельца 2026-12-18): первый вызов сразу (задача взята в
        работу), затем продление раз в AGENT_TYPING_REFRESH секунд —
        пока ход жив (событие done), а не wall-clock потолок.
        HARNESS_TYPING_SAFETY_CAP — страховка от аномального зависания.
        Команды «стоп печатает» у Telegram нет: после прекращения
        продлений индикатор естественно угасает за ~5 секунд."""
        # п152 (батч 3, паттерн п55.1): ленивое чтение — тесты
        # патчат agentd_harness.AGENT_TYPING_REFRESH.
        from . import agentd_harness
        AGENT_TYPING_REFRESH = agentd_harness.AGENT_TYPING_REFRESH
        if cap is None:
            cap = HARNESS_TYPING_SAFETY_CAP
        try:
            self.api.send_chat_action(cid)
        except TelegramError:
            pass
        deadline = time.time() + cap
        while not done.wait(AGENT_TYPING_REFRESH):
            if time.time() >= deadline:
                return
            try:
                self.api.send_chat_action(cid)
            except TelegramError:
                pass

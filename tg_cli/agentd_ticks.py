"""Тики демона: индикатор «печатает…», очередь отложенной
отправки, планировщик заданий и счётчик (вынесено из agentd.py
2026-12-22 — миксин AgentDaemon).

Миксин: состояние демона не дублируется — методы работают с его
атрибутами через self (lock, cursor, очередь — AgentDaemon.__init__)."""

import time

from .api import TelegramError
from .agentd_util import (AGENT_TYPING_CAP, AGENT_TYPING_REFRESH,
                          SCHED_TASK_MARK, SCHED_TEXT_MARK,
                          _chat_not_found, _sched_late_note)


class TicksMixin:
    """Миксин AgentDaemon: методы работают с состоянием демона через self."""

    # ---- поддержание индикатора и очередь отложенной отправки ------------------

    def _typing_raise(self, msgs):
        """Best-effort «печатает…» для чатов из сообщений (poll/wait --typing).

        Индикатор поднимается только по явному флагу вызывающей стороны:
        сообщение принято в работу. Ошибка sendChatAction не фатальна —
        счётчик поднятого попадает в квитанцию (typing).
        """
        raised = 0
        for cid in dict.fromkeys(m.get('chat_id') for m in msgs
                                 if m.get('chat_id') is not None):
            try:
                self.api.send_chat_action(cid)
                raised += 1
            except TelegramError:
                pass
        return raised

    def _typing_tick(self):
        """Поддержание «печатает…» (вызывается каждый виток).

        Пока окно «взято в работу, но ещё не отвечено» активно (cursor
        прошёл сообщения после метки ответа) — продлевает индикатор раз
        в AGENT_TYPING_REFRESH секунд; потолок AGENT_TYPING_CAP страхует
        от вечного тления, если ответа не будет. Состояние времени — в tk.
        В харнес-режиме ветка cursor выключена (п100): «печатает…»
        держит _harness_typing всё время хода, а курсор здесь двигает
        харнес по завершённых ходах — ветка дала бы фантомное
        «печатает…» после доставки ответа.
        """
        with self.lock:
            # getattr: голые демоны тестов (__new__ без __init__) —
            # атрибут harness есть только у реального демона
            active = (getattr(self, 'harness', None) is None
                      and len(self.inbox) > self.sent_lines
                      and self.cursor > self.sent_lines)
            chats = []
            if active:
                for m in self.inbox[self.sent_lines:]:
                    cid = m.get('chat_id')
                    if cid is not None and cid not in chats:
                        chats.append(cid)
        now = time.time()
        if not active:
            self.tk['since'] = None
            return
        if self.tk['since'] is None:
            self.tk['since'] = now
        if now - self.tk['since'] >= AGENT_TYPING_CAP:
            return
        if now - self.tk['last_fire'] < AGENT_TYPING_REFRESH:
            return
        self.tk['last_fire'] = now
        for cid in chats:
            try:
                self.api.send_chat_action(cid)
            except TelegramError:
                pass

    def _queue_tick(self):
        """Очередь отложенной отправки: отправить наступившее (виток).

        Ошибка отправки — tries+=1 и повтор через минуту; после трёх
        попыток запись получает поле error и больше не пробуется (видно
        в agent status). Отправленные записи уходят из очереди.
        Состояние очереди переживает рестарт — реестр runtime.db
        (п108.2): синхронизация после тика с изменениями."""
        now = time.time()
        with self.lock:
            todo = [r for r in self.queue
                    if not r.get('error') and r.get('send_at', 0) <= now]
        done = set()
        changed = False
        for rec in todo:
            if 'chat' not in rec or 'text' not in rec:
                rec['error'] = 'запись очереди повреждена'
                done.add(id(rec))
                continue
            try:
                msg = self.api.send_message(rec['chat'], rec['text'],
                                            **rec.get('kwargs', {}))
                done.add(id(rec))
                self._log_sent(rec['chat'], msg, rec['text'], 'queue',
                               (rec.get('kwargs') or {}).get('reply_to'))
            except TelegramError as e:
                if _chat_not_found(e) and not rec.get('gone'):
                    # п102 (решение владельца 2026-12-25): отдельная
                    # пометка (чат, вероятно, удалён или бот исключён);
                    # один раз на запись — флаг в памяти (схема
                    # реестра фиксирована, лишние поля не едут)
                    rec['gone'] = True
                    self.log.warning('очередь: чат=%s — chat not found: '
                                     'чат, вероятно, удалён или бот '
                                     'исключён', rec['chat'])
                rec['tries'] = rec.get('tries', 0) + 1
                changed = True
                if rec['tries'] >= 3:
                    rec['error'] = f'не отправлено за {rec["tries"]} попыток'
                else:
                    rec['send_at'] = now + 60
        if done or changed:
            with self.lock:
                if done:
                    self.queue = [r for r in self.queue
                                  if id(r) not in done]
                self._rt_save_queue()

    def _schedule_tick(self):
        """Планировщик заданий (п29 v1 + п54 v2): наступившие →
        действие по типу задания.

        type='text' (напоминание, v1) — текст в чат с пометкой
        SCHED_TEXT_MARK («[по расписанию]»): админ и модель (через
        контекст ответа) видят, что сообщение инициировано
        планировщиком. type='task' (задача для харнеса, v2) —
        _schedule_task: событие «[scheduled] Задача: …» в очередь
        харнеса чата (автономный ход, HARNESS.md «Версия 2»).

        Статус задания меняется при тике (до отправки — иначе при
        сбое сети интервал зациклится на каждом витке); результат
        доставки — confirm_delivered: ok — разовое уходит в fired
        (TTL-чистка в планировщике), сбой — задание остаётся активным
        (разовое повторится на следующем тике; интервал — when уже
        сдвинут, повтор через интервал, не шквал)."""
        if self.scheduler is None:
            return
        try:
            fired = self.scheduler.tick()
        except Exception as e:
            self.log.error('планировщик: сбой тика: %s', e)
            return
        for rec in fired:
            try:
                if rec.get('type') == 'task':
                    self._schedule_task(rec)
                    continue
                marked = SCHED_TEXT_MARK + rec['text'] + _sched_late_note(rec)
                kwargs, need_md = self._md_kwargs({})
                msg = self.api.send_message(
                    rec['chat'], self._md_text(marked, need_md),
                    **kwargs)
                self.scheduler.confirm_delivered(rec['id'], True)
                self._log_sent(rec['chat'], msg, marked, 'schedule')
                self.log.info('планировщик: сработало задание %s '
                              'chat=%s', rec['id'], rec['chat'])
            except Exception as e:   # сеть/формат — задание не роняет
                # виток; confirm(False) вернёт разовое в активные
                self.log.error('планировщик: не отправлено задание %s: %s',
                               rec['id'], e)
                if _chat_not_found(e):
                    # п102 (решение владельца 2026-12-25): отдельная
                    # пометка (чат, вероятно, удалён или бот исключён)
                    self.log.warning('планировщик: чат=%s — chat not '
                                     'found: чат, вероятно, удалён или '
                                     'бот исключён', rec['chat'])
                try:
                    self.scheduler.confirm_delivered(rec['id'], False)
                except Exception:
                    pass

    def _counter_tick(self):
        """Периодическое сохранение счётчиков токенов (п92, владелец
        2026-12-22): каждые harness.counter_update_interval минут
        (дефолт 30; 0 — выключено). Помимо shutdown: жёсткое
        убийство демона теряет расход с последнего сохранения —
        решение владельца принято осознанно."""
        h = getattr(self, 'harness', None)
        if h is None or h.usage_store is None:
            return
        interval = self.cfg.harness_counter_update_interval * 60
        if interval <= 0:
            return
        now = time.time()
        if now - self._last_counter_save < interval:
            return
        self._last_counter_save = now
        h.persist_usage()

    def _schedule_task(self, rec):
        """Задание-задача (п54 v2): событие → очередь харнеса чата.

        Put ПРЯМОЙ в очередь (мимо _harness_enqueue): занятый ход чата
        не прерывается и не драйвится steering'ом — событие ждёт
        конца текущего хода и становится следующим автономным ходом
        (решение владельца 2026-12-21, п54 п.5; в отличие от
        steering, в активный ход событие не внедряется). Ход
        админский (admin=True): задачу создал админ (CLI/инструмент),
        исполнять её надо инструментами.

        Фолбэк (решение владельца 2026-12-21, п54 п.d): харнес
        выключен — текст в чат как напоминание + warning. При
        текущей конструкции ветка недостижима (планировщик
        создаётся только при harness_enabled — __init__) — страховка
        на случай расхождения гейтов."""
        text = SCHED_TASK_MARK + rec['text'] + _sched_late_note(rec)
        if self.harness is None:
            self.log.warning('планировщик: харнес выключен — задание-'
                             'задача %s уходит в чат как текст '
                             '(фолбэк)', rec['id'])
            kwargs, need_md = self._md_kwargs({})
            msg = self.api.send_message(
                rec['chat'], self._md_text(text, need_md), **kwargs)
            self.scheduler.confirm_delivered(rec['id'], True)
            self._log_sent(rec['chat'], msg, text, 'schedule')
            return
        self._harness_q.put((str(rec['chat']), {
            'text': text,
            'admin': True,
            'author_id': str(rec['chat']),   # ID — строки (2026-12-19)
            'message_id': None,
            'date': time.time()}))
        self.scheduler.confirm_delivered(rec['id'], True)
        self.log.info('планировщик: задание-задача %s → очередь харнеса '
                      'чат=%s', rec['id'], rec['chat'])

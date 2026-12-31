# -*- coding: utf-8 -*-
"""Ядро цикла харнеса: класс Harness (п152, C0302: дословный
перенос из harness.py). Сообщение → модель → tool_calls → op →
повтор; дневной токен-потолок, компактификация контекста, фоновое
саммари. Вспомогательные функции и константы — harness_logic.py,
промпты — harness_prompts.py; ре-экспорт наружу — harness.py
(фасад).
"""

import json
import threading

from .harness_llm import LLMError, TurnInterrupted, interrupt_text
from .harness_logic import (BG_JOIN_TIMEOUT, BUDGET_TEXT, CHECKPOINT_FORMAT,
                            CHECKPOINT_MARK, NUDGE, PRECOMPUTED_TAIL_SHARE,
                            PRECOMPUTE_LEAD, PRECOMPUTE_MAX_FAILURES,
                            START_COMMANDS, START_PROMPT,
                            SUMMARY_FRAME_PRIMARY, SUMMARY_FRAME_UPDATE,
                            WIPE_COMMANDS, WIPE_TEXT_DONE, WIPE_TEXT_EMPTY,
                            WRAP_UP_NOTE, _DELIVERY_TOOLS, _budget_key,
                            _chat_context,
                            _est_image_tokens, _est_msg_tokens, _est_msgs,
                            _est_tokens, _has_heading, _is_context_overflow,
                            _render_history, _shrink_transcript, _sum_usage,
                            _summary_prompt, _tool_cancelled, _tool_execute,
                            _tool_failed, _tool_result_content, _turn_msgs,
                            collect_instructions, system_prompt)
from .harness_session import SessionStore
from .harness_state import (CompactOpts, CtxOpts, HandleHooks, HandleOpts,
                            InstrOpts, LoopOpts, RunOpts,
                            _HarnessCompaction, _HarnessInstructions,
                            _HarnessLLM, _HarnessTools, _HarnessUsage)
from .logging_setup import get_logger

_log = get_logger()


class Harness:
    """Ядро цикла: сообщение → модель → tool_calls → op → повтор.

    Лимит итераций инструментов (max_iters) — защита от зациклившегося
    tool-call; при исчерпании — честный ответ в чат, не тишина. За три
    итерации до лимита — доводка (WRAP_UP_NOTE): модель завершает
    честным статусом, а не обрывается на полуслове.
    Ошибка модели (LLMError) пробрасывается наверх (маршрутизация
    честно ответит в чат), сессия остаётся согласованной:
    неотвеченные сообщения откатываются.
    """

    def __init__(self, client, sessions=None, run=None, ctx=None,
                 instr=None):
        # Холдеры параметров (п155 R0917): хвост сгруппирован в
        # объекты — RunOpts (генерация + тулзы), CtxOpts (бюджет +
        # компактификация), InstrOpts (инструкции); client/sessions —
        # прямые параметры (самые частые). Дефолты — дословно из
        # старой сигнатуры.
        run = run or RunOpts()
        ctx = ctx or CtxOpts()
        instr = instr or InstrOpts()
        # Холдеры атрибутов (п154 R0902): 22 атрибута сгруппированы
        # в 5 классов состояния (≤7 полей каждый); sessions — прямой
        # (самый часто адресуемый).
        # LLM-клиенты и параметры генерации: client (LLMClient или
        # FakeLLM), summary_client (фаза 5 — второй клиент тем же
        # endpoint; None — клиент сессии), reasoning_effort (п111/п112:
        # шлётся ТОЛЬКО ходами админа — handle вычисляет effort по
        # роли), max_iters (максимум раундов тулзов — защита от
        # зациклившегося tool-call), prompts (override системных
        # промптов).
        self._llm = _HarnessLLM(client, run.summary_client,
                                run.reasoning_effort, run.max_iters,
                                run.prompts)
        # Тулзы: executor fn(name, arguments) -> результат, схемы
        # (фаза 8), чекпоинт жёсткого прерывания (п50: колбэк демона —
        # True, если /stop админа прилетел из чата АКТИВНОГО хода;
        # None — выключено).
        self._tools = _HarnessTools(run.executor, run.tool_schemas,
                                    run.interrupt_check)
        # Окна контекста по ролям хода (п98: user/admin) и
        # компактификация (фаза 4: background — held-саммари на
        # chat_key, ОЗУ; рестарт — теряется; _bg — там же).
        self._compaction = _HarnessCompaction(
            ctx.context_tokens_user, ctx.context_tokens_admin,
            ctx.compact_keep, ctx.compact_buffer, ctx.background)
        # Учёт токенов: дневной потолок (TokenBudget или None),
        # служебный расход (суммаризация — в потолок пользователя НЕ
        # входит, п71: сплит нетто/кэш), реестр (п92 → runtime.db;
        # None — чистая память (тесты)).
        self._usage = _HarnessUsage(ctx.budget, ctx.usage_store)
        # Инструкции AGENTS.md (2026-12-21, вариант А) и рабочая
        # директория (приоритет — Session.workdir, инструмент cd).
        self._instructions = _HarnessInstructions(
            instr.agents_md, instr.agents_md_global,
            instr.agents_md_extra, instr.workdir)
        self.sessions = sessions if sessions is not None else SessionStore()
        if ctx.usage_store:
            self._load_usage()

    def _load_usage(self):
        """Восстановить счётчики из реестра (п92; runtime.db —
        решение владельца 2026-12-25): отсутствует/битый — чистый
        старт без падения. Потрачки — в TokenBudget (restore),
        служебные — в service_usage."""
        data = self._usage.usage_store.get_usage()
        if not isinstance(data, dict):
            return
        if self._usage.budget is not None:
            self._usage.budget.restore(data.get('users'))
        svc = data.get('service')
        if isinstance(svc, dict):
            with self._usage._usage_lock:
                for k in self._usage.service_usage:
                    try:
                        self._usage.service_usage[k] = max(0, int(svc.get(k) or 0))
                    except (TypeError, ValueError):
                        pass

    def persist_usage(self):
        """Записать снимок счётчиков в реестр (п92; runtime.db —
        решение владельца 2026-12-25): пользователя (нетто + кэш) и
        служебные (суммаризация). usage_store None — no-op (чистая
        память). Сбой записи — не фатален: счётчики доживут до
        следующего сохранения (реестр предупреждает внутри)."""
        if self._usage.usage_store is None:
            return
        users = self._usage.budget.snapshot() if self._usage.budget is not None else {}
        with self._usage._usage_lock:
            service = dict(self._usage.service_usage)
        self._usage.usage_store.set_usage({'users': users, 'service': service})

    def _agents_md_text(self, session):
        """Блок инструкций AGENTS.md для хода сессии ('' — выключено или
        файлов нет). Выключено/пусто — системный промпт не меняется.
        Обход вверх по директориям — от рабочей директории сессии
        (Session.workdir — cd) или дефолта harness.workdir."""
        if not self._instructions.agents_md:
            return ''
        workdir = (getattr(session, 'workdir', None) or self._instructions.workdir)
        return collect_instructions(workdir=workdir,
                                    global_path=self._instructions.agents_md_global,
                                    extra=self._instructions.agents_md_extra)

    def _wipe_answer(self, chat_id, skey, own_only):
        """Стирание сессии /wipe — перенос дословный из handle (ветки
        п101): own_only — член группы стирает ТОЛЬКО свою сессию
        (изоляция: чужие истории не трогает); иначе админ (и личный
        чат — там один участник) стирает ВСЕ сессии чата (группа — у
        каждого автора; точный ключ покрывает legacy-запись).
        Возврат — системная квитанция (п66: доставка всегда)."""
        if own_only:
            count = self.sessions.delete(skey)
            self._compaction._bg.pop(skey, None)
        else:
            count = self.sessions.delete_chat(chat_id)
            # held-саммари (фаза 4) больше не описывает сессию
            for k in [k for k in self._compaction._bg
                      if k == chat_id
                      or str(k).startswith(f'{chat_id}:')]:
                self._compaction._bg.pop(k, None)
        answer = (WIPE_TEXT_DONE.format(n=count) if count
                  else WIPE_TEXT_EMPTY)
        return {'text': answer, 'iterations': 0,
                'usage': {'prompt_tokens': 0, 'completion_tokens': 0,
                          'total_tokens': 0, 'cached_tokens': 0},
                'limited': False, 'sent': False, 'system': True}

    def _rollback_turn(self, session, mark, steer_restore):
        """Откат истории хода — перенос дословный из handle (ветки
        LLMError/TurnInterrupted): неотвеченное — откат
        (согласованность); если компактификация за ход подменила
        историю — mark устарел, чекпоинт не трогаем.
        Steering (opencode: «Resume steering input...»): внедрённые
        за ход сообщения откачены вместе с историей — возвращаем их
        в inbox демона, следующий ход повторит (иначе сообщение
        потерялось бы для модели: из очереди оно уже извлечено)."""
        cur = session.history
        rolled = False
        if mark < len(cur):
            m0 = cur[mark]
            if (m0.get('role') == 'user' and not str(
                    m0.get('content') or ''
                    ).startswith(CHECKPOINT_MARK)):
                del cur[mark:]
                rolled = True
        if rolled and steer_restore is not None:
            steer_restore()

    def _budget_add(self, bkey, usage):
        """Засчитать расход хода в дневной потолок — перенос дословный
        из handle (все места: START/LLMError/TurnInterrupted/успех).
        Бюджет-модуля нет — тишина. п71: потолок считает нетто
        (total − кэш-чтения)."""
        if self._usage.budget is not None:
            self._usage.budget.add(bkey, usage['total_tokens'],
                            usage['cached_tokens'])

    def handle(self, chat_id, text, opts=None, hooks=None):
        """Обработать одно сообщение до конца. Возврат:
        {'text': ответ, 'iterations': раундов, 'usage': {токены},
         'limited': попалась на потолок или нет, 'sent': доставочный
         вызов (send/send_media/forward) был в последнем тул-раунде,
         'activity': п118 — активность итераций с тулзами для
         сводки хода (verbose): [{'text': текст модели рядом с
         вызовами или None, 'tools': [имена тулзов]}]}.
        'sent' — сигнал гейта п84: демон доставляет финальный
        текст, если sent=False (модель отчиталась не тулом — ответ не
        потерялся); system-ответы доставляются всегда (гейт демона).
        LLMError пробрасывается — сессия откатана к состоянию до вызова.
        TurnInterrupted (п50: /stop админа) НЕ пробрасывается:
        история хода откачена (как при LLMError), steer-сообщения
        возвращены в inbox, вместо ответа — квитанция прерывания
        {'interrupted': True, 'system': True, 'text': ⏹ ...}.

        on_activity — п118.1: callback живой сводки хода (verbose).
        Вызывается на каждой границе итерации с тулзами (ДО
        исполнения тулзов) с dict {'text', 'tools'} — демон ведёт
        сообщение-сводку в чате без участия LLM. Провал callback
        хода не роняет (сводка — косметика).

        images — картинки сообщения (п58): список {'name', 'mime',
        'url'} (url — data-URL base64). В историю сессии НЕ попадают —
        подставляются частями запроса в каждом вызове хода
        (_with_images); в истории остаётся текст сообщения.

        author_id — ключ дневного счётчика токенов (нет — chat_id);
        при исчерпании потолка модель не вызывается, возвращается
        честный ответ. Потолок НЕ действует на админа (решение
        владельца 2026-12-18): ключ конфига token_cap_per_day —
        только для остальных пользователей; расход админа
        всё равно учитывается (наблюдаемость: tokens_today в
        статусе). Команды чата (WIPE_COMMANDS: /wipe — стирание
        сессии, решение владельца 2026-12-18; п88: дубль «/стереть»
        удалён) перехватываются ДО бюджет-гейта: команда токены не
        тратит и в историю не попадает — модель её не видит.
        START_COMMANDS (/start — приветствие, п89) перехватывается
        ПОСЛЕ бюджет-гейта (вызов реальный): модель получает запрос
        «Скажи привет.», история сессии и инструменты не участвуют.

        chat_title (п68) — заголовок чата хода: добавляется в контекст
        системного промпта админа (модель видит, в какой чат
        работает; личка/ask — без заголовка, просто id).

        session_key (п101, изоляция сессий в группах — решение
        владельца 2026-12-22) — ключ сессии, если он ОТЛИЧАЕТСЯ от
        chat_id: в групповых чатах демон ставит «chat_id:author_id»
        (ход члена группы и ход владельца — разные сессии, истории
        не смешиваются). None — ключ chat_id (личный чат, ask).
        На chat_id всегда остаются: бюджет (ключ — author_id),
        /wipe админа (стирает все сессии чата), контекст промпта.

        steer_drain/steer_restore — steering (HARNESS.md «Steering:
        сообщения во время хода — в LLM», opencode): колбэки демона.
        На границе каждой итерации (перед отправкой) steer_drain()
        вычитывает сообщения, пришедшие во время хода, — они
        добавляются в историю как user-сообщения, следующий вызов
        LLM их видит. При LLMError с откатом истории steer_restore()
        возвращает внедрённые сообщения в inbox демона (следующий
        ход повторит).

        Хвосты — холдеры (п155 R0917): opts — HandleOpts
        (is_admin/author_id/images/chat_title/session_key), hooks —
        HandleHooks (steer_drain/steer_restore/on_activity);
        None — дефолты (обычный ход)."""
        opts = opts or HandleOpts()
        hooks = hooks or HandleHooks()
        cmd = text.strip()
        # метка «[сообщение #N]» в тексте (agentd, решение владельца
        # 2026-12-20): команды ловим по сырому тексту — срезаем ведущую
        # метку (для слитного хода из нескольких сообщений команда не
        # соберётся — как и раньше)
        if cmd.startswith('[сообщение #') and '] ' in cmd:
            cmd = cmd.split('] ', 1)[1].strip()
        # п101: ключ сессии (группы — «chat_id:author_id» от демона;
        # иначе — chat_id)
        skey = (opts.session_key if opts.session_key is not None
                else chat_id)
        # Ранние квитанции (/wipe, бюджет-потолок, /start) и основной
        # ход — в хелперах (п156 R0914; порядок проверок — дословно)
        early = self._early_receipt(cmd, chat_id, skey, opts)
        if early is not None:
            return early
        return self._turn_main(chat_id, text, skey, opts, hooks)

    def _early_receipt(self, cmd, chat_id, skey, opts):
        """Ранние квитанции хода: /wipe, бюджет-потолок, /start —
        перенос дословный из handle (п156 R0914). None — обычный ход."""
        if cmd in WIPE_COMMANDS:
            # system: текст сгенерирован демоном (модель не вызывалась
            # и не отправит его через send) — п66: доставка всегда
            return self._wipe_answer(
                chat_id, skey,
                opts.session_key is not None and not opts.is_admin)
        bkey = _budget_key(chat_id, opts)
        if (self._usage.budget is not None and not opts.is_admin
                and not self._usage.budget.allowed(bkey)):
            # system: то же — квитанция потолка достижима только
            # через демона (п66: доставка всегда)
            return {'text': BUDGET_TEXT, 'iterations': 0,
                    'usage': {'prompt_tokens': 0, 'completion_tokens': 0,
                              'total_tokens': 0, 'cached_tokens': 0},
                    'limited': True, 'sent': False, 'system': True}
        if cmd in START_COMMANDS:
            # п89: /start — приветствие: ОДИН вызов модели (без
            # истории сессии и без инструментов); расход — в потолок
            # (вызов реальный). Ответ уходит в чат как обычный
            # (sent=False — демон доставляет текст, п85)
            usage = {'prompt_tokens': 0, 'completion_tokens': 0,
                     'total_tokens': 0, 'cached_tokens': 0}
            resp = self._complete_checked(
                [{'role': 'user', 'content': START_PROMPT}], None, 0)
            _sum_usage(usage, resp.get('usage'))
            self._budget_add(bkey, usage)
            return {'text': resp.get('text') or '', 'iterations': 0,
                    'usage': usage, 'limited': False, 'sent': False}
        return None

    def _turn_main(self, chat_id, text, skey, opts, hooks):
        """Основной ход: сессия → _loop → квитанция; откаты/бюджет/
        персист — перенос дословный из handle (п156 R0914)."""
        bkey = _budget_key(chat_id, opts)
        session = self.sessions.get(skey)
        mark = len(session.history)
        # Роль хода — для context_usage (status); system_prompt
        # читает её же (один источник, п156 R0914: без отдельной
        # переменной)
        session.role = 'admin' if opts.is_admin else 'user'
        sys_text = system_prompt(session.role, self._llm.prompts)
        if opts.is_admin:
            # контекст админ-хода — _admin_context (перенос дословный)
            sys_text = self._admin_context(session, chat_id,
                                           opts.chat_title, sys_text)
        tools = None
        if (opts.is_admin and self._tools.executor
                and self._tools.tool_schemas):
            tools = self._tools.tool_schemas
        user_msg = {'role': 'user', 'content': text}
        session.history.append(user_msg)
        usage = {'prompt_tokens': 0, 'completion_tokens': 0,
                 'total_tokens': 0, 'cached_tokens': 0}
        try:
            try:
                # Уровень усилия размышлений (п111): только ходы
                # админа (параметр только для админа — решение
                # владельца 2026-12-24); None — провайдеру не передаём
                res = self._loop(session, sys_text, usage,
                                 loop=LoopOpts(
                                     tools=tools,
                                     img_msg=(user_msg if opts.images
                                              else None),
                                     images=opts.images, chat_key=skey,
                                     steer_drain=hooks.steer_drain,
                                     effort=(self._llm.reasoning_effort
                                             if opts.is_admin else None),
                                     on_activity=hooks.on_activity))
            except LLMError as e:
                # неотвеченное — откат (согласованность); если компактификация
                # за ход подменила историю — mark устарел, чекпоинт не трогаем
                self._rollback_turn(session, mark, hooks.steer_restore)
                # Вторая линия защиты после переполнения (основное
                # восстановление — ретрай в _loop): компактифицируем
                # историю, чтобы следующий ход не падал снова
                # (инцидент 2026-12-18: петля падений тяжёлых ходов)
                if _is_context_overflow(e):
                    self.maybe_compact(
                        session, sys_text=sys_text,
                        opts=CompactOpts(tools=tools, force=True,
                                         chat_key=skey))
                # Расход до сбоя реальный — в потолок засчитываем
                # (решение владельца 2026-12-23, п55.2: как у
                # TurnInterrupted — токены успешных итераций
                # упавшего хода не теряются из дневного счётчика)
                self._budget_add(bkey, usage)
                raise
            except TurnInterrupted as e:
                # Жёсткое прерывание хода (п50: /stop админа): откат
                # истории — как у LLMError (mark устарел при
                # компактификации — чекпоинт не трогаем);
                # steer-сообщения — обратно в inbox демона
                self._rollback_turn(session, mark, hooks.steer_restore)
                # Токены до прерывания потрачены — в потолок засчитать
                self._budget_add(bkey, usage)
                # system: квитанция сгенерирована демоном (п66:
                # доставляется всегда) — модель её не видела
                return {'text': interrupt_text(e),
                        'iterations': e.iterations or 0,
                        'usage': usage, 'limited': False, 'sent': False,
                        'interrupted': True, 'system': True}
            self._budget_add(bkey, usage)
            self.maybe_compact(session, sys_text=sys_text,
                               opts=CompactOpts(tools=tools,
                                                chat_key=skey))
            # Фоновая компактификация (фаза 4): контекст близко к потолку
            # — саммари пишется заранее, на потолке подменится без вызова
            self._bg_start(session, skey, sys_text=sys_text, tools=tools)
            return {'text': res['text'], 'iterations': res['iterations'],
                    'usage': usage, 'limited': False, 'sent': res['sent'],
                    # п118: активность итераций с тулзами (сводка
                    # verbose): [{'text': текст модели рядом с
                    # вызовами или None, 'tools': [имена]}]; пустой
                    # список — тулзов не было
                    'activity': res['activity']}
        finally:
            # Сохранение покрывает все исходы: успех (включая
            # компактификацию — история к этому моменту переписана)
            # и откат при LLMError
            self.sessions.persist(skey, session)

    def _admin_context(self, session, chat_id, chat_title, sys_text):
        """Контекст админ-хода: инструкции AGENTS.md + контекст чата —
        перенос дословный из handle."""
        # Инструкции AGENTS.md (2026-12-21): после системного промпта
        # и до рантайм-контекста чата — как у opencode (agent system →
        # instructions). User-роль — без инструментов, не инжектим
        instr = self._agents_md_text(session)
        if instr:
            sys_text += '\n\n' + instr
        # п68: контекст текущего чата — модель знает, в какой чат
        # отправлять ответ (инцидент 2026-12-19: ответ из групповой
        # сессии ушёл в личку). User-роль — без инструментов, не нужен
        return _chat_context(sys_text, chat_id, chat_title)

    def _check_interrupt(self, kind, iterations, tool=None):
        """Жёсткое прерывание (п50): /stop админа из чата активного
        хода — raise TurnInterrupted на границе итерации ('boundary')
        или перед исполнением тула ('tool'). Перенос дословный из
        _loop (обе проверки)."""
        if self._tools.interrupt_check is not None and self._tools.interrupt_check():
            raise TurnInterrupted(kind, iterations=iterations, tool=tool)

    def _drain_steering(self, session, steer_drain):
        """Дренаж steering — перенос дословный из _loop: сообщения,
        пришедшие во время предыдущей итерации, — в историю перед
        отправкой: следующий вызов LLM их видит. Граница — между
        итерациями (тулы исполнены), текущий вызов LLM не
        прерывается."""
        if steer_drain is not None:
            for text in steer_drain():
                session.history.append({'role': 'user',
                                        'content': text})

    def _note_activity(self, activity, on_activity, resp, calls):
        """п118/п118.1: итерация с тулзами — в активность хода
        (сводка verbose): текст модели рядом с вызовами + имена
        тулзов; живая сводка — callback на границе итерации (ДО
        исполнения тулзов): демон ведёт сообщение-сводку в чате.
        Провал callback хода не роняет (сводка — косметика).
        Перенос дословный из _loop (п156 R0914)."""
        act = {'text': resp.get('text'),
               'tools': [call.get('name') for call in calls]}
        activity.append(act)
        if on_activity is not None:
            try:
                on_activity(act)
            except Exception:
                pass

    def _strip_wrap_note(self, session, wrap_note):
        """Доводка живёт только внутри хода: в истории не остаётся
        (компактификация могла подменить историю за ход — ищем по
        содержимому в текущем списке). Перенос дословный из finally
        _loop."""
        if wrap_note is not None:
            for i in range(len(session.history) - 1, -1, -1):
                msg = session.history[i]
                if (msg.get('role') == 'user'
                        and msg.get('content') == wrap_note):
                    del session.history[i]
                    break

    def _loop(self, session, sys_text, usage, loop=None):
        # Хвост — холдер (п155 R0917; п156 R0914 — схемы тулзов):
        # картинки хода, ключ сессии, steering, усилие, живая сводка
        loop = loop or LoopOpts()
        iterations = 0
        wrap_note = None
        tool_imgs = []   # п62: картинки view_image — видимы в ходу
        sent = False     # п84: доставочный вызов в последнем раунде
        # п118/п118.1: активность итераций с тулзами — для сводки
        # хода (verbose, agentd_harness._live_summary_hook, callback
        # on_activity): текст модели рядом с вызовами + имена тулзов.
        # При ошибке/прерывании ход откачен — активность не нужна
        # (возврат только на успешном пути)
        activity = []
        try:
            while True:
                # Жёсткое прерывание (п50): /stop админа из чата
                # активного хода — граница итерации: прерываем ДО
                # дренажа steering (сообщения вернёт демон через
                # steer_restore — ход откачен)
                self._check_interrupt('boundary', iterations)
                # Steering (HARNESS.md «Steering: сообщения во время
                # хода — в LLM», opencode step boundary): дренаж —
                # в _drain_steering (перенос дословный)
                self._drain_steering(session, loop.steer_drain)
                # авто-триггер (opencode): перед каждой отправкой — бюджет
                # запроса ЦЕЛИКОМ; дорос — компактификация до отправки
                # (инцидент 2026-12-18: длинный ход переполнял окно
                # посреди хода — проверка была только между ходами;
                # картинки хода п58/п62 — в оценке запроса)
                self.maybe_compact(
                    session, sys_text=sys_text,
                    opts=CompactOpts(tools=loop.tools,
                                     chat_key=loop.chat_key,
                                     images=loop.images,
                                     tool_imgs=tool_imgs))
                try:
                    resp = self._complete_checked(
                        _turn_msgs(session.history, sys_text,
                                   loop.img_msg, loop.images, tool_imgs),
                        loop.tools, iterations, loop.effort)
                except LLMError as e:
                    if not _is_context_overflow(e):
                        raise
                    # Восстановление после переполнения (opencode):
                    # компактифицировали — ПОВТОРИЛИ запрос один раз;
                    # второй отказ — честная ошибка. Инцидент 2026-12-18
                    # был петлёй падений; ретрай разрывает её внутри хода.
                    self.maybe_compact(
                        session, sys_text=sys_text,
                        opts=CompactOpts(tools=loop.tools, force=True,
                                         chat_key=loop.chat_key,
                                         images=loop.images,
                                         tool_imgs=tool_imgs))
                    resp = self._complete_checked(
                        _turn_msgs(session.history, sys_text,
                                   loop.img_msg, loop.images, tool_imgs),
                        loop.tools, iterations, loop.effort)
                _sum_usage(usage, resp.get('usage'))
                calls = resp.get('tool_calls') or []
                if not calls:
                    session.history.append(
                        {'role': 'assistant',
                         'content': resp.get('text') or ''})
                    return {'text': resp.get('text') or '',
                            'iterations': iterations, 'sent': sent,
                            'activity': activity}
                if iterations >= self._llm.max_iters:
                    # лимит: сообщение ассистента с tool_calls не клаём
                    # (иначе в истории висит вызов без результата)
                    return {'text': f'Лимит итераций инструментов '
                                    f'исчерпан ({self._llm.max_iters}): '
                                    'вопрос остался без ответа.',
                            'iterations': iterations, 'sent': sent,
                            'activity': activity}
                iterations += 1
                session.history.append({'role': 'assistant',
                                        'content': resp.get('text'),
                                        'tool_calls': calls})
                # п118/п118.1: итерация с тулзами — в активность хода
                # (сводка verbose: текст модели рядом с вызовами +
                # имена тулзов; наррация — данные уже есть, доп.
                # вызов LLM не нужен) + живой callback на границе
                # итерации (ДО исполнения тулзов) — в _note_activity
                # (перенос дословный)
                self._note_activity(activity, loop.on_activity, resp, calls)
                sent = False   # п84: счётчик сбрасывается на раунд
                for call in calls:
                    # Жёсткое прерывание (п50): перед исполнением
                    # каждого тула — /stop успел: дерево shell-процесса
                    # демон уже убил (kill_live_procs), ход прерываем
                    self._check_interrupt('tool', iterations,
                                          call.get('name'))
                    result = self._run_tool(call, loop.chat_key)
                    if (call.get('name') in _DELIVERY_TOOLS
                            and not _tool_failed(result)
                            and not _tool_cancelled(result)):
                        sent = True   # п84: итог ушёл в чат этим тулом
                    # п62 view_image: картинка — в ход (видна на
                    # следующих раундах), в историю — текстовая метка
                    # результата — _tool_result_content (перенос
                    # дословный)
                    session.history.append(
                        {'role': 'tool',
                         'tool_call_id': call.get('id'),
                         'content': _tool_result_content(result,
                                                         tool_imgs)})
                    # Проверка бюджета после КАЖДОГО tool-результата
                    # (не только на границе итерации): N тулов за раунд
                    # растят историю быстрее одного сообщения — длинный
                    # раунд мог переполнить окно посреди группы
                    # (инцидент 2026-12-18, тот же класс, что steer).
                    # Компактификация историю подменит — следующий
                    # вызов LLM соберётся из новой (_turn_msgs);
                    # tool_imgs живут в цикле — картинки не теряются.
                    self.maybe_compact(
                        session, sys_text=sys_text,
                        opts=CompactOpts(tools=loop.tools,
                                         chat_key=loop.chat_key,
                                         images=loop.images,
                                         tool_imgs=tool_imgs))
                if iterations == max(1, self._llm.max_iters - 3):
                    # доводка: остаток виден модели заранее (один раз);
                    # порог — за 3 итерации до лимита
                    wrap_note = WRAP_UP_NOTE.format(
                        n=self._llm.max_iters - iterations)
                    session.history.append({'role': 'user',
                                            'content': wrap_note})
        finally:
            self._strip_wrap_note(session, wrap_note)

    def _complete_checked(self, msgs, tools, iterations, effort=None):
        """Вызов модели со штампом итераций для TurnInterrupted (п50):
        транспорт (обрыв сокета при /stop) не знает прогресс цикла —
        исключение получает число завершённых раундов инструментов.
        effort (п111) передаётся клиенту только когда задан: вызовы
        complete(messages, tools=None) без нового kw не ломаются
        (FakeLLM тестов). п161: timings ответа — в окно скоростей."""
        try:
            if effort is not None:
                resp = self._llm.client.complete(msgs, tools=tools,
                                                 effort=effort)
            else:
                resp = self._llm.client.complete(msgs, tools=tools)
            self._usage.speed.add(resp.get('timings'))
            return resp
        except TurnInterrupted as e:
            if e.iterations is None:
                e.iterations = iterations
            raise

    def _run_tool(self, call, chat_key=None):
        """Один вызов инструмента; сбой — строкой модели и
        WARNING-журнал (п159). Тело — _tool_execute (harness_logic:
        ядро у потолка C0302)."""
        return _tool_execute(self._tools, call, chat_key)

    # ---- компактификация (фаза 7) --------------------------------------------

    def _buffer_tokens(self, value, window):
        """compact_buffer → токены (opencode calculateCeiling): строка
        «20%» (или «20») — процент окна; число — токены. None — мусор/
        не задан: отрицательное и нечисловое ('nan'/'inf') — тоже
        мусор (потолок не должен выходить за окно)."""
        if value is None:
            return None
        try:
            if isinstance(value, str):
                tokens = round(window * float(value.strip().rstrip('%')) / 100)
            elif (isinstance(value, (int, float))
                    and not isinstance(value, bool)):
                tokens = int(value)
            else:
                return None
        except (ValueError, OverflowError):
            return None
        return tokens if tokens >= 0 else None

    def _window(self, role):
        """Окно контекста по роли хода (п98): 'admin' — окно админа,
        иначе — окно обычных пользователей."""
        return (self._compaction.context_tokens_admin if role == 'admin'
                else self._compaction.context_tokens_user)

    def _ceiling(self, role):
        """Потолок компактификации: окно роли минус буфер — как
        calculateCeiling у opencode. Буфер — зазор под ответ модели и
        ошибку оценки (инцидент 2026-12-18: порог, равный окну, —
        переполнение посреди хода). compact_buffer (фаза 5): «20%» или
        токены; буфер, от которого не остаётся места (>= окна),
        игнорируется; дефолт — 15% окна, но для окон >= 32k не менее
        16k токенов."""
        w = self._window(role)
        buf = self._buffer_tokens(self._compaction.compact_buffer, w)
        if buf is None or buf >= w:
            buf = w * 3 // 20
            if w >= 32000:
                buf = max(buf, 16000)
        return max(1, w - buf)

    def _summary_target(self, frame, role):
        """Бюджет запроса суммаризации: окно роли минус промпт, NUDGE
        и запас на ошибку оценки (sys/схемы инструментов в запрос не
        входят)."""
        return (self._window(role) - _est_tokens(_summary_prompt(frame))
                - _est_tokens(NUDGE) - 16)

    def _est_request(self, sys_text, tools, history, images=None,
                     tool_imgs=None):
        """Оценка запроса ЦЕЛИКОМ: системный промпт + схемы инструментов +
        история (полная сериализация сообщений, включая tool_calls) +
        картинки хода (п58/п62: data-URL parts запроса — в историю не
        попадают, но в каждом вызове модели присутствуют).
        Инцидент 2026-12-18: оценка считала только content истории —
        триггер срабатывал поздно даже по содержимому."""
        total = _est_tokens(sys_text)
        if tools:
            total += _est_tokens(json.dumps(tools, ensure_ascii=False))
        for msg in history:
            total += _est_msg_tokens(msg)
        for im in (images or []):
            total += _est_image_tokens(im)
        for im in (tool_imgs or []):
            total += _est_image_tokens(im)
        return total

    def context_usage(self, chat_id):
        """Оценка заполненности контекста сессии (agent status): запрос
        ЦЕЛИКОМ (системный промпт + тулзы + история) против ОКНА РОЛИ из
        конфига (context_tokens_user/admin; п196 — знаменатель статуса,
        не потолок компактификации: триггер по-прежнему _ceiling).
        AGENTS.md в оценке НЕ ищется (решение владельца
        2026-12-25: инструкции собираются только на активном ходе) — при
        наличии инструкций оценка чуть занижена. Промпт/тулзы — как ход
        роли последнего хода сессии (session.role); блок Current chat —
        без заголовка чата (вне хода он неизвестен). Оценка — по символам
        (_est_tokens), та же, что триггерит компактификацию: приближение,
        не токены провайдера. Нет сессии — None."""
        session = self.sessions.chats().get(chat_id)
        if session is None:
            return None
        is_admin = session.role == 'admin'
        sys_text = system_prompt('admin' if is_admin else 'user',
                                 self._llm.prompts)
        if is_admin:
            # AGENTS.md в оценке НЕ ищется: инструкции собираются только
            # на активном ходе (решение владельца 2026-12-25) — agent
            # status не трогает диск ради оценки; расхождение: при
            # наличии инструкций оценка чуть занижена
            sys_text = _chat_context(sys_text, chat_id)
        tools = None
        if is_admin and self._tools.executor and self._tools.tool_schemas:
            tools = self._tools.tool_schemas
        est = self._est_request(sys_text, tools, session.history)
        win = self._window(session.role)
        # Окно из конфига может быть 0 (минимум _harness_num — 0):
        # pct без деления; потолок компактификации при этом max(1, …)
        pct = round(est * 100.0 / win, 1) if win > 0 else 0.0
        return {'est': est, 'window': win, 'pct': pct}

    def maybe_compact(self, session, sys_text='', opts=None):
        """Проверка бюджета контекста: оценка запроса целиком; достигнут
        потолок (окно минус буфер) — компактификация; при любом сбое —
        фолбэк-обрезка (сессия должна выжить). force — обязательная
        обработка (восстановление после переполнения: провайдер отказал
        «слишком длинно»). Возврат: была ли обработка.

        Ранний выход «оценка >= окна → сразу обрезка» убран (фаза 3):
        запрос суммаризации sys/схемы инструментов НЕ содержит —
        его размер меряется внутри _compact ступенями (opencode
        deliver), голая обрезка — последний резерв.

        chat_key (фаза 4) — ключ сессии для held-саммари: на потолке
        оно подменяется без вызова модели (_bg_swap).

        images/tool_imgs — картинки хода (п58/п62): в историю не
        попадают, но присутствуют в каждом вызове модели — оценка
        запроса ЦЕЛИКОМ их учитывает (иначе триггер недосчитывает).

        Хвост — холдер (п155 R0917): opts — CompactOpts (tools/
        force/chat_key/images/tool_imgs); None — дефолты."""
        opts = opts or CompactOpts()
        est = self._est_request(sys_text, opts.tools, session.history,
                                images=opts.images,
                                tool_imgs=opts.tool_imgs)
        if not opts.force and est < self._ceiling(session.role):
            return False
        if self._bg_swap(session, opts.chat_key):
            return True
        ok = False
        try:
            ok = self._compact(session)
        except Exception:
            ok = False        # компактификация не роняет цикл
        if not ok:
            self._truncate(session)
        return True

    def _tail_cut(self, msgs):
        """Граница хвоста: сообщения с конца до compact_keep токенов.
        Чекпоинт (первое сообщение, если есть) не режется; самое
        свежее сообщение — никогда не выбрасывается (даже если само
        больше хвоста). Граница не попадает внутрь группы tool_calls:
        хвост не начинается с осиротевшего tool-результата."""
        keep = self._compaction.compact_keep
        start = 1 if (msgs and str(msgs[0].get('content') or '')
                      .startswith(CHECKPOINT_MARK)) else 0
        cut = len(msgs)
        acc = 0
        for i in range(len(msgs) - 1, start - 1, -1):
            size = _est_msg_tokens(msgs[i])
            if acc + size > keep and cut < len(msgs):
                break          # не влезает — граница после него
            acc += size
            cut = i
        # сдвиг границы на весь вызов: осиротевший tool-результат в
        # хвосте сервер отвергнет (инцидент 2026-12-18 — обрезка
        # посреди группы tool_calls при компактификации посреди хода)
        while start < cut < len(msgs) and msgs[cut].get('role') == 'tool':
            cut -= 1
        return cut

    def _compact(self, session):
        """Старшая история → чекпоинт-резюме. True — успех; False —
        сбой (вызовет фолбэк-обрезку).

        Промпт суммаризации — последним сообщением; запрос меряется
        ступенями (opencode deliver): 1) ВЕСЬ диалог (включая хвост)
        + промпт, если влезает в бюджет (неизменяемый префикс
        сохраняет prompt-кэш); 2) иначе история БЕЗ хвоста (хвост и
        так остаётся дословно в чекпоинте); 3) иначе транскрипт со
        сжатием обменов (старые первыми). Голая обрезка — последний
        резерв (вызов). Окно не помещает даже промпт (target <= 0) —
        запрос уходит как есть (старое поведение). Валидация: хотя бы
        один заголовок шаблона; нет — одно напоминание (NUDGE);
        снова нет — сбой.
        """
        msgs = session.history
        if len(msgs) < 2:
            return False
        cut = self._tail_cut(msgs)
        if cut <= 0:
            return False      # всё влезает в хвост — суммаризовать нечего
        old, tail = msgs[:cut], msgs[cut:]
        has_checkpoint = str(old[0].get('content') or '').startswith(
            CHECKPOINT_MARK)
        frame = (SUMMARY_FRAME_UPDATE if has_checkpoint
                 else SUMMARY_FRAME_PRIMARY)
        prompt = _summary_prompt(frame)
        start = 1 if has_checkpoint else 0
        # Бюджет запроса суммаризации: окно минус промпт, NUDGE и запас
        # на ошибку оценки (sys/схемы инструментов в запрос не входят)
        target = self._summary_target(frame, session.role)
        prompt_msgs = list(msgs) + [{'role': 'user', 'content': prompt}]
        if 0 < target < _est_msgs(prompt_msgs):
            # Ступень 2: история без хвоста (opencode withoutTail)
            prompt_msgs = (list(msgs[:cut])
                           + [{'role': 'user', 'content': prompt}])
            if _est_msgs(prompt_msgs) > target:
                # Ступень 3: транскрипт со сжатием обменов
                lead = msgs[:start]
                transcript = _shrink_transcript(msgs[start:cut],
                                                target - _est_msgs(lead))
                if transcript is None:
                    return False    # не влезает и так — голая обрезка
                prompt_msgs = (list(lead) + transcript
                               + [{'role': 'user', 'content': prompt}])
        text = self._summary_text(prompt_msgs)
        if text is None:
            return False
        session.history = [{'role': 'user',
                            'content': CHECKPOINT_FORMAT.format(
                                summary=text.strip(),
                                recent=_render_history(tail))}]
        return True

    def _summary_text(self, prompt_msgs):
        """Вызов суммаризации + валидация + NUDGE. Текст резюме или
        None (сбой: модель недоступна / шаблон не заполнен дважды).
        Служебные токены — в отдельный учёт (не потолок пользователя).

        Решение владельца 2026-12-26: после валидации ВЕСЬ заполненный
        шаблон пишется в журнал (полным текстом, без превью — сводка
        есть структурированная мета, правило усечённых превью касалось
        кода/команд LLM).
        """
        resp = self._summary_call(prompt_msgs)
        text = (resp or {}).get('text') or ''
        if not _has_heading(text):
            # шаблон не заполнен — одно напоминание
            resp = self._summary_call(
                prompt_msgs + [{'role': 'user', 'content': NUDGE}])
            text = (resp or {}).get('text') or ''
        if _has_heading(text):
            _log.info('harness: сводка компактификации после валидации '
                      '(%s симв.):\n%s', len(text), text)
            return text
        return None

    def _summary_call(self, messages):
        client = self._llm.summary_client or self._llm.client   # фаза 5: модель саммари
        try:
            resp = client.complete(messages, tools=None)
        except LLMError:
            return None
        with self._usage._usage_lock:
            # лок: фоновая компактификация (фаза 4) пишет из своего потока
            _sum_usage(self._usage.service_usage, resp.get('usage'))
        return resp

    def _truncate(self, session):
        """Фолбэк при сбое компактификации: простая обрезка — старые
        сообщения опускаются целиком, чекпоинт (если был) и самое
        свежее сообщение остаются. Сессия должна выжить."""
        msgs = session.history
        cut = self._tail_cut(msgs)
        if cut <= 0:
            return
        head = msgs[:1] if str(msgs[0].get('content') or '').startswith(
            CHECKPOINT_MARK) else []
        session.history = head + msgs[cut:]

    # ---- фоновая компактификация (фаза 4, opencode compaction.ts) -------------

    def _bg_valid(self, hold, msgs):
        """Hold ещё описывает этот разговор: старт истории не изменился
        (первое сообщение то же — /wipe или компактификация подменили
        историю) и граница реза в пределах истории."""
        if not msgs or msgs[0] != hold['first']:
            return False
        return hold['cut'] <= len(msgs)

    def _bg_start(self, session, chat_key, sys_text='', tools=None):
        """Проверка конца хода (opencode precompute): контекст близко к
        потолку — запуск фонового саммари. Саммари пишется потоком и
        держится в ОЗУ (held); на потолке подменяется без вызова модели
        (maybe_compact → _bg_swap). Валидный hold не дублируется."""
        if not self._compaction.background or chat_key is None:
            return
        # Окно не помещает промпт суммаризации — фон бессмыслен
        # (вырожденное окно; тесты используют крошечные окна)
        if self._summary_target(SUMMARY_FRAME_PRIMARY,
                                session.role) <= 0:
            return
        est = self._est_request(sys_text, tools, session.history)
        ceiling = self._ceiling(session.role)
        # Опережение: фиксированные 60k, но не больше половины пути до
        # потолка (opencode: на малом окне саммари всё равно покрывает
        # больше предыдущего; у нас нет измеренных токенов провайдера —
        # cycleStart = 0)
        lead = min(PRECOMPUTE_LEAD, max(1, ceiling // 2))
        if est < ceiling - lead:
            return
        msgs = session.history
        cut = self._tail_cut(msgs)
        if cut <= 0:
            return                      # суммаризовать нечего
        hold = self._compaction._bg.get(chat_key)
        failures = 0
        if hold is not None:
            failed = hold['done'].is_set() and not hold['text']
            if self._bg_valid(hold, msgs) and not failed:
                return                  # валидный hold (пишется/написан)
            failures = hold.get('failures', 0) + (1 if failed else 0)
            if failures >= PRECOMPUTE_MAX_FAILURES:
                # Останов: hold остаётся в карте (счётчик виден
                # следующим ходам — новые старты не нужны до следующей
                # компактификации, как у opencode)
                hold['failures'] = failures
                return
            self._compaction._bg.pop(chat_key, None)
        else:
            failures = 0
        hold = {'first': dict(msgs[0]), 'cut': cut,
                'snapshot': list(msgs[:cut]), 'failures': failures,
                'done': threading.Event(), 'text': None, 'failed': False}
        self._compaction._bg[chat_key] = hold
        hold['thread'] = threading.Thread(
            target=self._bg_run, args=(hold,), daemon=True,
            name=f'harness-bg-{chat_key}')
        hold['thread'].start()

    def _bg_run(self, hold):
        """Фоновый поток: саммари снятого снимка (тот же промпт, что у
        синхронной компактификации). Сбой — hold['failed'] (счётчик
        подхватится при следующем старте)."""
        try:
            msgs = hold['snapshot']
            has_cp = str(msgs[0].get('content') or '').startswith(
                CHECKPOINT_MARK)
            frame = (SUMMARY_FRAME_UPDATE if has_cp
                     else SUMMARY_FRAME_PRIMARY)
            prompt_msgs = list(msgs) + [{'role': 'user',
                                         'content': _summary_prompt(frame)}]
            hold['text'] = self._summary_text(prompt_msgs)
            hold['failed'] = hold['text'] is None
        except Exception:
            hold['failed'] = True
        finally:
            hold['done'].set()

    def _bg_swap(self, session, chat_key):
        """Подмена held-саммари на потолке (opencode usePrecomputed):
        валидный hold — чекпоинт без вызова модели; поток не закончился
        — ждём (кап BG_JOIN_TIMEOUT). Отброс: старт истории изменился /
        хвост вырос сверх доли потолка / сбой — False (обычная
        компактификация)."""
        if chat_key is None:
            return False
        hold = self._compaction._bg.pop(chat_key, None)
        if hold is None:
            return False
        msgs = session.history
        if not self._bg_valid(hold, msgs):
            return False                # старт истории изменился — отброс
        tail = msgs[hold['cut']:]
        if _est_msgs(tail) > int(self._ceiling(session.role)
                                 * PRECOMPUTED_TAIL_SHARE):
            return False                # хвост вырос слишком — суммаризация заново
        hold['thread'].join(BG_JOIN_TIMEOUT)
        text = hold['text']
        if not text:
            return False                # сбой — обычная компактификация
        session.history = [{'role': 'user',
                            'content': CHECKPOINT_FORMAT.format(
                                summary=text.strip(),
                                recent=_render_history(tail))}]
        return True

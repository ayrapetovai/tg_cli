"""Маршрутизация харнеса демона: сессии, тулзы, расписание, превью,
медиа (вынесено из agentd.py 2026-12-22 — миксин AgentDaemon). Ход
харнеса (очередь/объединение/ход/ответ/доставка/typing/картинки) —
agentd_harness_turn.py (HarnessTurnMixin, п152 батч 3 — 2026-12-27).
Хелперы сводки и разбивки текста — здесь (импортируются ход-миту).
Методы используют состояние демона через self. Поведение не менялось
(п50, п64, HARNESS.md)."""

import os
import json
import re
import time

from . import harness_tools
from . import scheduler as scheduler_mod
from .commands import CommandError
from .mcp import MCP_TOOL_PREFIX
# AGENT_TYPING_REFRESH — ре-экспорт: agentd_harness_turn.py читает
# agentd_harness.AGENT_TYPING_REFRESH (тест test_harness_typing мутирует
# атрибут этого модуля); внутри модуля не используется
from .agentd_util import AGENT_TYPING_REFRESH  # noqa: F401  # pylint: disable=unused-import
from .agentd_util import (HARNESS_VISION_MAX_BYTES, TG_TEXT_CAP,
                          _agent_image_info)
from .agentd_tools import HARNESS_TOOL_NAMES, HARNESS_TOOL_OP_ALIAS
from .harness_proc import shell_tool_name


# п118: verbose — категории тулзов → фразы сводки активности (решение
# владельца 2026-12-25: строка только текст, демон делает её БЕЗ
# участия LLM). Приоритет: если модель написала текст рядом с
# вызовами — строкой служит этот текст (наррация: данные уже есть в
# ответе, доп. вызов LLM не нужен); иначе — фраза категории.
# Неизвестный тул — «использую <имя>».
_TURN_SUMMARY_SHELL = {'shell', shell_tool_name()}   # имя платформы (п113) + алиас
# Доставочные тулзы (send/send_media/forward — механизм доставки п84)
# не считаются рабочей активностью: сводка описывает работу, доставка
# — не работа (итог от тула остаётся как есть — решение владельца
# 2026-12-25). Текст-наррация рядом с таким вызовом строкой остаётся.
_TURN_SUMMARY_DELIVERY = frozenset({'send', 'send_media', 'forward',
                                    'survey', 'postponed_send'})
_TURN_SUMMARY_CATEGORIES = (
    (('read', 'glob', 'grep', 'view_image'), 'изучаю файлы'),
    (('python',), 'выполняю код'),
    (('write', 'edit'), 'правлю файлы'),
    (('webfetch', 'websearch'), 'изучаю веб'),
    (('edit_message', 'delete', 'react', 'pin', 'unpin', 'pinned'),
     'управляю сообщениями'),
)
_TURN_SUMMARY_LINE_CAP = 500   # потолок длины строки (символов)
# п118.1: потолок суммы строк сообщения-сводки (символов) — сообщение
# не растёт за лимит Telegram 4096 (рендер HTML ≈ сумма строк + разметка)
_TURN_SUMMARY_TOTAL_CAP = 3000
# п118.1-уточнение (решение владельца 2026-12-25): маркер границ —
# стрелка в начало КАЖДОЙ строки-отчёта. Живой тест показал: строки-
# наррации многострочные, без маркера «где строка заканчивается» не
# читается. Маркер у начала строки-отчёта (send/правка), внутренние
# переносы наррации — без маркера.
_TURN_SUMMARY_ARROW = '→ '
# п118.1-уточнение 2 (решение владельца 2026-12-25): статистика
# вызовов инструментов на каждом шаге — суффикс состава тулзов в
# скобках (_turn_summary_tools) + счётчик ×N соседнего повтора
# вместо тихого дедупа.


def _turn_summary_tools(act):
    """Состав тулзов шага — суффикс строки сводки в скобках: имена в
    порядке первого вхождения, повторы ×N; доставочные тулзы не
    считаются рабочей активностью (как фразы категорий). Пустая
    строка — состава нет (тулзы доставочные или их нет)."""
    counts = {}
    order = []
    for name in (act.get('tools') or ()):
        n = str(name or '')
        if not n or n in _TURN_SUMMARY_DELIVERY:
            continue
        if n not in counts:
            counts[n] = 0
            order.append(n)
        counts[n] += 1
    return ', '.join(f'{n} ×{counts[n]}' if counts[n] > 1 else n
                     for n in order)


def _turn_summary_line(act):
    """Одна строка сводки за итерацию хода: текст модели (с усечением
    до потолка) или фразы категорий тулзов (без дублей) + суффикс
    состава тулзов в скобках (п118.1-уточнение 2: статистика вызовов
    на каждом шаге, как бейджи opencode). Пустая строка — итерация не
    даёт вклада (тулзы доставочные, текста нет)."""
    act = act or {}
    text = str(act.get('text') or '').strip()
    comp = _turn_summary_tools(act)
    suffix = f' ({comp})' if comp else ''
    if text:
        if len(text) + len(suffix) > _TURN_SUMMARY_LINE_CAP:
            text = (text[:max(0, _TURN_SUMMARY_LINE_CAP - len(suffix))]
                    .rstrip() + '…')
        return text + suffix
    phrases = []
    for name in (act.get('tools') or ()):
        n = str(name or '')
        if not n or n in _TURN_SUMMARY_DELIVERY:
            continue
        if n in _TURN_SUMMARY_SHELL:
            phrase = 'выполняю команды'
        else:
            phrase = None
            for names, p in _TURN_SUMMARY_CATEGORIES:
                if n in names:
                    phrase = p
                    break
            if phrase is None:
                phrase = f'использую {n}'
        if phrase not in phrases:
            phrases.append(phrase)
    return ', '.join(phrases) + suffix


# ---- дробление длинного текста для sendMessage (п147) -------------------------
# Границы — по переносам строк; строка длиннее потолка (без переносов —
# base64, минифицированный код) — жёсткий разрез (_tg_units). Открытые
# теги на границе закрываются в конце части и открываются заново в
# начале следующей (многострочный <pre> — блоки кода и таблицы
# md_to_html — может разрезаться по границе): каждая часть самодостаточна
# для парсинга Telegram. Вставки — только при границе с открытым стеком;
# текст без тегов дробление не искажает (''.join частей == оригинал).

# Теги md_to_html (<b>, <i>, <s>, <code>, <pre>, <a href> — с атрибутами
# class/href): для закрытия/переоткрытия на границах частей.
_TG_TAG = re.compile(r'</?(?:b|i|s|code|pre|a)(?:\s[^>]*)?>')


def _tg_scan(stack, text):
    """Обновление стека открытых тегов фрагментом (на месте): открывающий
    тег кладётся, закрывающий снимает верхушку. Вывод конвертера
    добросовестно вложен (вложенность не поддерживается — md_to_html);
    непарный закрывающий при пустом стеке пропускается."""
    for m in _TG_TAG.finditer(text):
        tok = m.group(0)
        if tok.startswith('</'):
            if stack:
                stack.pop()
        else:
            stack.append(tok)
    return stack


def _tg_close(stack):
    """Закрывающие теги открытых (в обратном порядке): пары <b>…</b>."""
    return ''.join('</' + re.match(r'</?(\w+)', tok).group(1) + '>'
                   for tok in reversed(stack))


def _tg_units(line, cap):
    """Строка → куски для упаковки: строка ≤ cap — [строка]; иначе
    жёсткий разрез по cap, не внутрь <тега> (откат к его '<'); тег
    длиннее cap — разрез принудительный (куски могут порвать тег —
    патология: такой тег в сообщение всё равно не влезет)."""
    if len(line) <= cap:
        return [line]
    units = []
    while len(line) > cap:
        cut = cap
        lt = line.rfind('<', 0, cap)
        if lt > line.rfind('>', 0, cap) and lt > 0:
            cut = lt          # рез внутри тега — откат к его началу
        units.append(line[:cut])
        line = line[cut:]
    if line:
        units.append(line)
    return units


def _tg_pieces(text, cap):
    """Текст → куски для упаковки: переносы строк — отдельными кусками
    (восстановление склейки), строки длиннее cap — жёсткий разрез
    (_tg_units)."""
    pieces = []
    lines = text.split('\n')
    for i, line in enumerate(lines):
        if i:
            pieces.append('\n')
        pieces.extend(_tg_units(line, cap))
    return pieces


def _tg_head_fit(piece, budget, stack, tag_safe, avail):
    """Жёсткий дробый рез куска, не влезающего в свежую часть: самый
    длинный префикс, влезающий вместе с opens/closes границы (avail —
    остаток места в части: cap - cur_len; рез не внутрь <тега> —
    _tg_units). Возврат (head, стек_head, closes_head)."""
    while True:
        head = _tg_units(piece, budget)[0]
        stack_head = _tg_scan(list(stack), head) if tag_safe else []
        closes_head = len(_tg_close(stack_head))
        if len(head) + closes_head <= avail or budget <= 1:
            return head, stack_head, closes_head
        budget -= 1      # закрытия head больше, чем у куска — жмём


def _split_tg_text(text, tag_safe=True, cap=TG_TEXT_CAP):
    """Текст для sendMessage → части ≤ cap (лимит Telegram — TG_TEXT_CAP).

    Границы — по переносам строк; строка длиннее cap режется жёстко
    (_tg_units). tag_safe (parse_mode=HTML): открытые теги на границе
    закрываются в конце части и переоткрываются в начале следующей
    (многострочный <pre> — код/таблицы — делится на самодостаточные
    части). Гарантия «часть ≤ cap даже с вставками»: кусок, который не
    влезает в новую часть вместе с opens/closes, дробится жёстко
    (_tg_head_fit; префикс — в текущую, остаток — в следующую).
    Plain-текст (tag_safe=False) — без теговой обработки. Короткий
    текст — одноэлементный список."""
    if len(text) <= cap:
        return [text]
    pieces = _tg_pieces(text, cap)
    chunks = []
    cur = []
    cur_len = 0
    stack = []
    idx = 0
    while idx < len(pieces):
        piece = pieces[idx]
        idx += 1
        stack_p = _tg_scan(list(stack), piece) if tag_safe else []
        closes_p = len(_tg_close(stack_p))
        if cur and cur_len + len(piece) + closes_p > cap:
            # граница: часть уходит с закрытием открытых тегов;
            # следующая начинается с переоткрытия
            chunks.append(''.join(cur) + _tg_close(stack))
            cur = list(stack)
            cur_len = sum(map(len, cur))
        if cur_len + len(piece) + closes_p > cap:
            # кусок не влезает в свежую часть (opens + кусок + closes):
            # жёсткий дробный рез — префикс в текущую, остаток в
            # следующую
            head, stack_p, closes_p = _tg_head_fit(
                piece, max(cap - cur_len - closes_p, 1), stack,
                tag_safe, cap - cur_len)
            pieces.insert(idx, piece[len(head):])
            piece = head
        cur.append(piece)
        cur_len += len(piece)
        stack = stack_p
    if cur:
        chunks.append(''.join(cur) + _tg_close(stack))
    return chunks


class HarnessMixin:
    """Миксин AgentDaemon: методы работают с состоянием демона через self."""

    # Контракт с хостом: значение задаёт AgentDaemon.__init__; pylint не
    # связывает миксин с хост-классом (иначе ложный no-member). Дефолт
    # 0 — страховка; атрибут экземпляра хоста перекрывает это значение
    harness_dropped: int = 0

    # ---- маршрутизация харнеса (фаза 5) ---------------------------------------

    def _harness_session(self):
        """Текущая LLM-сессия хода (п56.2): один чат = одна сессия
        (ключ — id чата; сессии изолированы). п101-фикс: ключ хода
        в групповом чате — «chat_id:author_id» (_harness_session_key
        ставит _harness_answer рядом с _harness_chat) — cd/workdir
        пишут в СЕССИЮ ХОДА, не в ghost-ключ чата. None — харнес
        выключен или нет контекста хода."""
        cid = getattr(self._turn_ctx, '_harness_chat', None)
        if cid is None or self._core.harness is None:
            return None
        skey = getattr(self._turn_ctx, '_harness_session_key', None)
        return self._core.harness.sessions.get(skey if skey is not None
                                         else cid)

    def _harness_cwd(self):
        """Рабочая директория текущего хода (п56.2): живёт в сессии
        (Session.workdir), меняется инструментом cd; дефолт — из
        конфига (harness.workdir)."""
        session = self._harness_session()
        if session is not None and session.workdir:
            return session.workdir
        return self.cfg.harness_workdir

    def _tool_mcp(self, name, op, arguments):
        """MCP-инструмент (HARNESS.md «MCP: план поддержки», фаза 3):
        имена тулов серверов динамические — в статический белый
        список не попадут никогда; диспетчеризация — по реестру
        менеджера. Только админ (страж как у cd). Перенос дословный
        из _harness_tool."""
        mgr = getattr(self._core, '_mcp', None)
        if mgr is None:
            raise CommandError(f'неизвестный инструмент: {name}')
        if not getattr(self._turn_ctx, '_harness_is_admin', False):
            raise CommandError(
                'MCP-инструменты доступны только администратору')
        return mgr.call(op, arguments,
                        chat_id=getattr(self._turn_ctx, '_harness_chat', None))

    def _default_chat(self, op, req):
        """п68/п70/п138: нет chat — текущий чат хода (страховка:
        модель знает текущий чат из контекста и может не указывать
        id; survey/survey_results — тот же принцип). Перенос
        дословный из _harness_tool. Возврат req (возможно, копия с
        chat)."""
        if op in ('send', 'pin', 'unpin', 'pinned', 'survey',
                  'survey_results', 'chat_info', 'chat_members',
                  'postponed_send') and 'chat' not in req:
            cur = getattr(self._turn_ctx, '_harness_chat', None)
            if cur is None:
                raise CommandError(f'{op}: нет chat и нет контекста '
                                   'текущего чата')
            req = dict(req)
            req['chat'] = cur
        return req

    def _tool_files(self, op, arguments, req):
        """Файлово-оболочечный инструмент (модуль harness_tools) —
        перенос дословный из _harness_tool. cd — только админ (п56),
        смена живёт в сессии (п56.2)."""
        if op == 'cd':
            # п56: смена рабочей директории — только админ
            # (решение владельца 2026-12-18). Админ-ход
            # гарантирован: неадмин получает промпт без
            # инструментов (harness.handle), но проверяем явно.
            # п56.2: смена живёт в сессии — сессии изолированы
            # (один чат = одна сессия).
            if not getattr(self._turn_ctx, '_harness_is_admin', False):
                raise CommandError(
                    'cd доступен только администратору')
            session = self._harness_session()
            new_wd = harness_tools.cd_workdir(
                req, self._harness_cwd(),
                chat_id=getattr(self._turn_ctx, '_harness_chat', None))
            if session is not None:
                session.workdir = json.loads(new_wd)['workdir']
            return new_wd
        return harness_tools.execute(
            op, arguments, self._harness_cwd(),
            opts=harness_tools.ExecOpts(
                chat_id=getattr(self._turn_ctx, '_harness_chat', None),
                read_line_limit=self.cfg.harness_read_line_limit,
                store=self._store.snapshots,
                diff_context=self.cfg.harness_edit_diff_context,
                diff_enabled=self.cfg.harness_edit_diff))

    def _tool_web(self, op, arguments):
        """Веб-инструмент (webfetch/websearch, п48) — перенос
        дословный из _harness_tool. websearch — под дневным
        потолком (_web_search_budget)."""
        if op == 'websearch':
            if not self._core._web_search_budget.allowed():
                raise CommandError(
                    'дневной потолок websearch исчерпан '
                    f'({self._core._web_search_budget.used_today()}/'
                    f'{self._core._web_search_budget.cap}) — сообщи '
                    'владельцу')
            # Попытка учитывается сразу (включая упавшие —
            # наблюдаемость, как расход токенов у админа)
            self._core._web_search_budget.add()
        return harness_tools.web_execute(
            op, arguments,
            opts=harness_tools.WebOpts(
                provider=self.cfg.harness_websearch_provider,
                api_key=self.cfg.harness_websearch_api_key,
                fetch_max_chars=self.cfg.harness_webfetch_max_chars,
                chat_id=getattr(self._turn_ctx, '_harness_chat', None),
                allow_private=self.cfg.harness_webfetch_allow_private))

    def _harness_tool(self, name, arguments):
        """Вызов инструмента моделью: имя → op демона, MCP-тул
        (mcp__сервер__тул, план «MCP», фаза 3), файлово-оболочечный
        инструмент (модуль harness_tools) или веб-инструмент
        (webfetch/websearch, п48). Безопасность — как у сокет-
        протокола: проверка набора символов + белый список (вне
        subset админских инструментов модель не имеет доступа:
        poll/wait/stop и прочее); MCP-имена динамические — ветка
        стоит ДО обоих гейтов, диспетчеризация по реестру менеджера;
        файловые/оболочные — по всей системе (относительные пути — от
        harness.workdir); веб-поиск — под дневным потолком
        (_web_search_budget). Ошибка — исключение: харнес превратит
        его в строку для модели, цикл не падает."""
        op = str(name or '').strip()
        if op.startswith(MCP_TOOL_PREFIX):
            # MCP (HARNESS.md «MCP: план поддержки», фаза 3):
            # диспетчеризация — по реестру менеджера (перенос
            # дословный в _tool_mcp)
            return self._tool_mcp(name, op, arguments)
        if not op or not all(c.isalnum() or c == '_' for c in op):
            raise CommandError(f'неизвестный инструмент: {name!r}')
        if op not in HARNESS_TOOL_NAMES:
            raise CommandError(f'инструмент модели недоступен: {op}')
        req = arguments if isinstance(arguments, dict) else {}
        # п68/п70/п138: нет chat — текущий чат хода
        req = self._default_chat(op, req)
        return self._harness_tool_dispatch(op, arguments, req)

    def _harness_tool_dispatch(self, op, arguments, req):
        """Диспетчеризация проверенного имени инструмента → результат
        (файлы/веб/подтверждение/schedule/save_media/op_*-алиас).
        Перенос дословный из _harness_tool (п153 R0911)."""
        if op in harness_tools.TOOL_NAMES:
            # файлово-оболочечный инструмент (вкл. cd) — _tool_files
            return self._tool_files(op, arguments, req)
        if op in harness_tools.WEB_TOOL_NAMES:
            # веб-инструмент (websearch — под дневным потолком)
            return self._tool_web(op, arguments)
        if op in ('send', 'send_media', 'forward', 'send_later',
                  'survey', 'postponed_send'):
            # п95: задача на подтверждение (решение владельца
            # 2026-12-22: все доставочные тулы — send/send_media/
            # forward/send_later; send_later подтверждается при
            # постановке в очередь; op_* — прямой путь CLI; п138:
            # survey — доставочный (опрос уходит в чат)); п167:
            # postponed_send — доставочный (подтверждение при
            # вызове; в момент отправки демон не участвует)
            return self._harness_confirm_dispatch(op, req)
        if op == 'schedule':
            # п95: подтверждение — постановка задания (add; решение
            # владельца 2026-12-22) и правка на лету (reschedule/
            # skip; решение владельца 2026-12-25); del/list — напрямую
            if str(req.get('action') or '').strip().lower() \
                    in ('add', 'reschedule', 'skip'):
                return self._harness_confirm_dispatch('schedule', req)
        if op == 'save_media':
            # п58.2: картинка текущего сообщения → файл на диске
            # (ветка демона, не harness_tools: нужны байты хода)
            return self._harness_save_media(req)
        fn = getattr(self, 'op_' + HARNESS_TOOL_OP_ALIAS.get(op, op),
                     None)
        if fn is None or not callable(fn):
            raise CommandError(f'неизвестный инструмент: {op}')
        return fn(req)

    def _harness_send(self, req):
        """send-тул с задачей на подтверждение (п95): делегат
        единого гейта _harness_confirm_dispatch. CLI agent send —
        op_send напрямую (без подтверждения)."""
        return self._harness_confirm_dispatch('send', req)

    def _confirm_preview(self, op, req):
        """(chat, section, preview) по тулу — перенос дословный из
        _harness_confirm_dispatch (цепочка if/elif по op): целевой
        чат и превью по тулу. send/send_later — текст; send_media —
        тип/файл/подпись; survey (п138) — вопрос + варианты;
        postponed_send (п167) — текст + время отправки;
        forward — номер/источник (человекочитаемое имя, если
        резолвится); schedule — инструкция + время."""
        if op in ('send', 'send_later'):
            chat = req.get('chat')
            section, preview = 'Текст', req.get('text') or ''
            # п119: кнопки опроса — в превью подтверждения (иначе
            # владелец подтверждает вслепую)
            btns = req.get('buttons')
            if btns:
                preview += ('\nКнопки: '
                            + ', '.join(str(b) for b in btns))
        elif op == 'send_media':
            chat = req.get('chat')
            section, preview = 'Медиа', self._media_preview(req)
        elif op == 'survey':
            # п138: опрос — вопрос + варианты (иначе владелец
            # подтверждает вслепую, как с кнопками п119)
            chat = req.get('chat')
            section = 'Опрос'
            preview = str(req.get('question') or '')
            opts = req.get('options') or []
            if opts:
                preview += ('\nВарианты: '
                            + ', '.join(str(o) for o in opts))
        elif op == 'schedule':
            act = str(req.get('action') or '').strip().lower()
            if act == 'add':
                # chat — как в op_schedule: req.chat или чат текущего
                # хода; нигде нет — op сам честно донесёт об ошибке
                chat = (str(req.get('chat') or '').strip()
                        or str(getattr(self._turn_ctx, '_harness_chat', '')
                               or '').strip()) or None
                # без заголовка блока (правка владельца 2026-12-22:
                # первое «Задание:» убрано — в превью уже есть своя
                # структура: Имя/Когда/Задание)
                section, preview = None, self._schedule_preview(req)
            else:
                # reschedule/skip (п79.3/п80 — подтверждение
                # владельцем, решение 2026-12-25): целевой чат — чат
                # задания (он сработает там); превью — старое → новое
                job = self._schedule_find(req)
                chat = (str((job or {}).get('chat') or '').strip()
                        or str(req.get('chat') or '').strip()
                        or str(getattr(self._turn_ctx, '_harness_chat', '')
                               or '').strip()) or None
                section, preview = None, \
                    self._schedule_edit_preview(req, job)
        elif op == 'postponed_send':
            # п167: штатная отложенная отправка — превью: текст +
            # время отправки (битое время — ошибка ДО карточки:
            # _postponed_when роняет CommandError)
            chat = req.get('chat')
            section = 'Отложенная отправка'
            preview = str(req.get('text') or '')
            when = self._postponed_when(req)
            tail = ''
            if str(req.get('in') or '').strip():
                delta = scheduler_mod.format_delta(when, now=time.time())
                tail = f' ({delta})' if delta else ''
            preview += f'\nКогда: {scheduler_mod.format_when(when)}{tail}'
        else:                                    # forward
            chat = req.get('to')
            section = ('Копия'
                       if str(req.get('mode') or 'forward') == 'copy'
                       else 'Пересылка')
            preview = self._forward_preview(req)
        # Пометка аккаунта-отправителя (решение владельца
        # 2026-12-28, п165): «от какого аккаунта будет отправка» —
        # в карточке подтверждения видно до нажатия
        acct = self._confirm_account_line(op, req)
        if acct:
            preview += f'\nОтправка: {acct}'
        return chat, section, preview

    def _confirm_account_line(self, op, req):
        """Пометка аккаунта для карточки подтверждения: маршрутизация
        _send_route по целевому чату (решение владельца 2026-12-28:
        квитанция на подтверждение содержит пометку от какого
        аккаунта будет отправка). survey — всегда бот; send_later —
        очередь отложенной отправки шлёт через Bot API. schedule —
        отправки здесь нет (задание сработает потом) — None."""
        if op == 'survey':
            return 'от бота'
        if op == 'send_later':
            return 'от бота (очередь отложенной отправки)'
        if op == 'postponed_send':
            return ('от аккаунта (штатная отложенная отправка '
                    'Telegram — отправит сам Telegram)')
        if op not in ('send', 'send_media', 'forward'):
            return None
        chat = req.get('chat') if op in ('send', 'send_media') \
            else req.get('to')
        if chat is None:
            return None
        return self._route_note(self._send_route(chat))

    def _harness_confirm_dispatch(self, op, req):
        """Гейт доставочных тулов и постановки задания (п95, решение
        владельца 2026-12-22 — после живого теста отправки фото:
        подтверждение нужно и send_media; постановка задания —
        решение владельца 2026-12-22): целевой чат и превью по тулу.
        send/send_later — текст; send_media — тип/файл/подпись;
        survey (п138) — вопрос + варианты; forward — номер/источник
        (человекочитаемое имя, если резолвится); schedule —
        инструкция + время. Чата нет — op сам честно донесёт об
        ошибке (спрашивать нечего). Освобождение (личка админа) —
        только доставочные тулы; schedule add подтверждается всегда
        (решение владельца 2026-12-22)."""
        # имя тула ≠ имя оп (алиасы: edit_message→edit, п138:
        # survey→send_poll, survey_results→poll_results) — вызов по
        # оп-имени, уведомление — по имени тула (его знает владелец)
        fn_op = HARNESS_TOOL_OP_ALIAS.get(op, op)
        chat, section, preview = self._confirm_preview(op, req)
        if chat is None:
            return getattr(self, f'op_{fn_op}')(req)
        if not self.cfg.harness_confirm:
            return getattr(self, f'op_{fn_op}')(req)
        if op != 'schedule' and self._confirm_exempt(chat):
            # освобождение — личка админа (доставочные тулы);
            # schedule НЕ освобождается: решение владельца
            # 2026-12-22 — вызов add сам всегда подтверждается
            # (задача — не ответ владельцу, а автономное действие
            # в будущем)
            return getattr(self, f'op_{fn_op}')(req)
        outcome = self._confirm_request(op, chat, preview,
                                        section=section)
        if outcome == 'ok':
            return getattr(self, f'op_{fn_op}')(req)
        if outcome == 'cancel':
            return 'Отменено владельцем'
        timeout = float(self.cfg.harness_confirm_timeout)
        return (f'Отменено: таймаут подтверждения ({timeout:g} с) — '
                f'владелец не ответил')

    def _media_preview(self, req):
        """Превью send_media для уведомления: тип + файл + подпись
        (п95)."""
        kind = str(req.get('kind') or '?')
        src = str(req.get('source') or '')
        name = src.replace('\\', '/').rsplit('/', 1)[-1] if src else ''
        line = kind + (f' ({name})' if name else '')
        caption = req.get('caption')
        if caption:
            line += f'\nПодпись: {caption}'
        return line

    def _forward_preview(self, req):
        """Превью forward для уведомления: номер сообщения + источник
        (п95; имя человекаочитаемое, если резолвится). Режим — в
        заголовке блока уведомления (Пересылка/Копия)."""
        frm = req.get('from')
        frm_s = ((self._chat_label(frm) or str(frm))
                 if frm is not None else '?')
        return (f'Сообщение #{req.get("mid")}\n'
                f'Откуда: {frm_s}')

    def _schedule_preview(self, req):
        """Превью schedule (add) для уведомления: имя + «Когда:» +
        инструкция (п95, правки владельца 2026-12-22: абсолютное
        время срабатывания и одноразовая ли задача или периодическая
        — относительной дельты мало; «Когда:» — до инструкции —
        сначала WHEN, потом что делать; метка инструкции —
        «Задание:» вместо «Текст:»). Сбой парсинга — сырое
        значение параметра."""
        parts = []
        name = str(req.get('name') or '').strip()
        if name:
            parts.append(f'Имя: {name}')
        parts.append(f'Когда: {self._schedule_when_str(req)}')
        parts.append(f'Задание:\n{req.get("text") or ""}')
        return '\n'.join(parts)

    def _schedule_when_str(self, req):
        """Человекочитаемое «Когда:»: абсолютное время первого
        срабатывания + одноразовая/периодическая (п95, правка
        владельца 2026-12-22). at — дата; in — абсолютное время +
        дельта; every — первое срабатывание + расписание повтора
        (интервал или якорный). Мусор в параметре — сырое значение."""
        now = time.time()
        try:
            at_raw = str(req.get('at') or '').strip()
            in_raw = str(req.get('in') or '').strip()
            every_raw = str(req.get('every') or '').strip()
            if at_raw:
                ts = scheduler_mod.parse_at(at_raw)
                return (f'{scheduler_mod.format_when(ts)} — '
                        f'одноразовая')
            if in_raw:
                ts = now + scheduler_mod.parse_duration(in_raw)
                delta = scheduler_mod.format_delta(ts, now=now)
                tail = f' ({delta})' if delta else ''
                return (f'{scheduler_mod.format_when(ts)}{tail} — '
                        f'одноразовая')
            if every_raw:
                opts = scheduler_mod.parse_every(every_raw)
                if opts.recur is not None:
                    ts = scheduler_mod.next_recur_time(opts.recur,
                                                       now)
                    return (f'первое {scheduler_mod.format_when(ts)}, '
                            f'затем '
                            f'{scheduler_mod.format_recur(opts.recur)}'
                            f' — периодическая')
                interval = int(opts.interval_sec)
                ts = now + interval
                return (f'первое {scheduler_mod.format_when(ts)}, '
                        f'затем каждые '
                        f'{scheduler_mod.format_late(interval)} — '
                        f'периодическая')
        except Exception:
            pass        # мусор в параметре — покажем сырым
        return next((str(req[k]).strip() for k in ('in', 'at', 'every')
                     if req.get(k) is not None
                     and str(req[k]).strip()), '?')

    def _schedule_find(self, req):
        """Задание для превью reschedule/skip (п79.3/п80): поиск
        среди активных (id, затем имя — как в op_schedule).
        Задания в окне доставки (pending_delivered) не видим — как
        и op. Не найдено — None (превью честно скажет «не найдено»,
        op донесёт ошибку)."""
        job_id = str(req.get('id') or '').strip()
        name = str(req.get('name') or '').strip()
        sch = getattr(self._store, 'scheduler', None)
        if sch is None:
            return None
        for j in sch.list_jobs():
            if 'pending_delivered' in j:
                continue
            if job_id:
                if j.get('id') == job_id:
                    return j
            elif name and str(j.get('name') or '') == name:
                return j
        return None

    def _schedule_kind_str(self, job):
        """Вид расписания задания человекочитаемо («разовое»,
        «каждые 30 минут», «ежедневно 09:00») — для превью
        reschedule/skip («Было:»). Мусор — '?'."""
        kind = job.get('kind')
        try:
            if kind == 'once':
                return 'разовое'
            if kind == 'interval':
                return ('каждые '
                        + scheduler_mod.format_late(
                            int(job['interval_sec'])))
            if kind == 'recurring':
                return scheduler_mod.format_recur(job['recur']) or '?'
        except (KeyError, TypeError, ValueError):
            pass
        return '?'

    def _skip_when_str(self, job):
        """Строка «Стало» для skip в превью: новый when (интервал —
        слот от старого when, якорь — следующий слот по расписанию)
        или «пропущено» (once — решение владельца 2026-12-25:
        пометить пропущенным). Задание не найдено — '?'."""
        if job is None:
            return '?'
        kind = job.get('kind')
        if kind == 'once':
            return 'пропущено (разовое больше не сработает)'
        try:
            if kind == 'interval':
                ts = float(job['when']) + int(job['interval_sec'])
            elif kind == 'recurring':
                ts = scheduler_mod.next_recur_time(job['recur'],
                                                   job['when'])
            else:
                return '?'
            return scheduler_mod.format_when(ts) or '?'
        except (KeyError, TypeError, ValueError):
            return '?'

    def _schedule_edit_preview(self, req, job):
        """Превью reschedule/skip для уведомления (п79.3/п80,
        решение владельца 2026-12-25 — подтверждать оба): задание
        (имя/id) + «Было:» (when + вид расписания) + «Стало:».
        Задание не найдено — «Было: не найдено» (op честно донесёт
        ошибку). «Стало» для reschedule — как у add
        (_schedule_when_str: первая сработка + одноразовая/
        периодическая); для skip — новый when или «пропущено»."""
        action = str(req.get('action') or '').strip().lower()
        # имя — из задания (человекочитаемо для владельца), затем
        # из запроса (имя, id)
        target = (str((job or {}).get('name') or '').strip()
                  or str(req.get('name') or '').strip()
                  or str(req.get('id') or '').strip() or '?')
        parts = [f'Задание: {target}']
        if job is None:
            parts.append('Было: не найдено')
        else:
            parts.append(f'Было: {scheduler_mod.format_when(job.get("when")) or "?"} ({self._schedule_kind_str(job)})')
        if action == 'skip':
            parts.append(f'Стало: {self._skip_when_str(job)}')
        else:
            parts.append(f'Стало: {self._schedule_when_str(req)}')
        return '\n'.join(parts)

    def _save_media_by_id(self, cid, mid_req):
        """Источник 1: конкретное сообщение по message_id (п58.3) —
        перенос дословный из _harness_save_media. Возврат (data, src).
        """
        d = self._harness_inbox_record(cid, mid_req)
        if d is None:
            raise CommandError(f'сообщение {mid_req} не найдено в '
                               'inbox — проверь номер (инструмент '
                               'export_records)')
        if _agent_image_info(d) is None:
            raise CommandError(f'сообщение {mid_req} — не картинка, '
                               'сохранять нечего')
        data = self._harness_fetch_image_bytes(d)
        src = f'сообщение {mid_req}'
        return data, src

    def _save_media_current(self, req):
        """Источник 2: картинка текущего хода (п58.2) — перенос
        дословный из _harness_save_media. Возврат (data, src)."""
        media = self._turn_ctx._harness_media
        name = str(req.get('name') or '').strip()
        if name:
            picked = [m for m in media if m['name'] == name]
            if not picked:
                raise CommandError(f'нет изображения «{name}» — '
                                   'доступны: '
                                   + ', '.join(m['name'] for m in media))
        elif len(media) > 1:
            raise CommandError('в сообщении несколько изображений — '
                               'укажи name: '
                               + ', '.join(m['name'] for m in media))
        else:
            picked = media[:1]
        data = picked[0]['data']
        src = f'текущее сообщение ({picked[0]["name"]})'
        return data, src

    def _save_media_reply(self, cid):
        """Источник 3: ответ на картинку (п58.3): байты предыдущего
        хода не живём — докачиваем цель ответа из inbox по file_id.
        Перенос дословный из _harness_save_media. Возврат (data,
        src)."""
        cur = getattr(self._turn_ctx, '_harness_msg', None) or {}
        rt = cur.get('reply_to')
        if rt is None:
            raise CommandError('нет изображения для сохранения: в '
                               'текущем сообщении картинки нет, '
                               'ответа на картинку нет — передай '
                               'message_id (инструмент '
                               'export_records)')
        d = self._harness_inbox_record(cid, rt)
        if d is None:
            raise CommandError(f'ответ на #{rt}: сообщение не '
                               'найдено в inbox — сохранять нечего')
        if _agent_image_info(d) is None:
            raise CommandError(f'ответ на #{rt}: в том сообщении '
                               'нет картинки — сохранять нечего')
        data = self._harness_fetch_image_bytes(d)
        src = f'ответ на #{rt}'
        return data, src

    def _harness_save_media(self, req):
        """save_media (п58.2/п58.3): картинка → файл на диске.
        Инциденты владельца 2026-12-19: №1 (п58.2) — модель видела
        картинку (vision), но «сохрани на диск» не смогла: байты
        живут только в памяти хода (п58.1), пути к файлу нет, write —
        текст. №2 (п58.3) — админ прислал картинку в одном
        сообщении, а «сохрани на диск» ответил на него отдельным:
        save_media не видел байты предыдущего хода («нет изображений
        в текущем сообщении»).

        Источник картинки (по порядку):
        1) message_id в аргументах — конкретное сообщение (номер —
           из export_records);
        2) картинка текущего хода (self._turn_ctx._harness_media, п58.2) —
           выбор по name из метки вложения;
        3) цель ответа — если текущее сообщение есть ответ на
           картинку (d['reply_to']), байты цели докачиваются.

        Для источников 1/3 — докачка из Telegram (fetch_file/
        fetch_message — только в память, паттерн п58.1; на диск
        автоматически ничего не пишется); потолок —
        HARNESS_VISION_MAX_BYTES. Путь — _resolve (абсолютный или от
        workdir сессии), родительские каталоги создаются, прежняя
        версия — снимок (семантика write). Только админ (явная
        проверка, как у cd — неадмин и так получает промпт без
        инструментов). Ошибки — CommandError: харнес превратит в
        строку для модели, цикл не падает; аудит — logs.jsonl."""
        if not getattr(self._turn_ctx, '_harness_is_admin', False):
            raise CommandError('save_media доступен только '
                               'администратору')
        cid = getattr(self._turn_ctx, '_harness_chat', None)
        mid_req = req.get('message_id')
        if mid_req is not None:
            # 1) конкретное сообщение (п58.3)
            data, src = self._save_media_by_id(cid, mid_req)
        elif getattr(self._turn_ctx, '_harness_media', None):
            # 2) картинка текущего хода (п58.2)
            data, src = self._save_media_current(req)
        else:
            # 3) ответ на картинку (п58.3): байты предыдущего хода не
            # живём — докачиваем цель ответа из inbox по file_id
            data, src = self._save_media_reply(cid)
        abs_path = harness_tools._resolve(req.get('path'),
                                          self._harness_cwd())
        existed = os.path.exists(abs_path)
        snap_id = None
        if existed:
            snap_id = self._store.snapshots.snapshot(abs_path)
        try:
            parent = os.path.dirname(abs_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(abs_path, 'wb') as f:
                f.write(data)
        except OSError as e:
            raise CommandError(f'не удалось записать файл: {e}') from e
        self.log.info('harness save_media: чат=%s источник=%s путь=%s '
                      'байт=%s%s',
                      cid, src, abs_path, len(data),
                      f' (snapshot {snap_id})' if snap_id else '')
        word = 'Wrote' if existed else 'Created'
        tail = f' (snapshot {snap_id})' if snap_id else ''
        return f'{word} file successfully: {abs_path}{tail}'

    def _harness_inbox_record(self, cid, message_id):
        """Запись inbox по (чат, message_id) — для save_media (п58.3):
        цель ответа или явный номер сообщения. Inbox правит poll-цикл
        — поиск под lock; с конца (свежие сообщения вероятнее)."""
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            return None
        cid_s = str(cid)
        with self.lock:
            for d in reversed(self._inbox.inbox):
                if (str(d.get('chat_id')) == cid_s
                        and d.get('message_id') == mid):
                    return d
        return None

    @staticmethod
    def _turn_records(d):
        """Записи хода: слитая пачка (sources, п64) либо сама запись."""
        return d.get('sources') or [d]

    def _harness_mark_read(self, records):
        """Курсор «прочитано» (inbox) вперёд по обработанным записям
        (п100, решение владельца 2026-12-22). Раньше в харнес-режиме
        курсор двигали только poll/wait — потому «непрочитанных» в
        /status залипало на «принято с момента старта» (живой кейс
        владельца: 7 отвеченных сообщений — «непрочитанных 7»). Теперь
        харнес двигает курсор после завершённого хода («прочитано» =
        обработано/отвечено). Соотнесение по идентичности объекта (тот
        же dict идёт конвейер → очередь → ход; слитая пачка — sources
        п64), обратный проход inbox (свежие вероятнее — прецедент
        _harness_inbox_record), монотонно (назад не откатывается:
        steer/burst могут переставлять порядок). Семантика poll/wait не
        меняется. Голый демон без inbox (тесты) — no-op."""
        if not records:
            return
        inbox = getattr(self._inbox, 'inbox', None)
        if not inbox:
            return
        with self.lock:
            top = getattr(self._inbox, 'cursor', 0)
            for rec in records:
                for i in range(len(inbox) - 1, -1, -1):
                    if inbox[i] is rec:
                        top = max(top, i + 1)
                        break
            self._inbox.cursor = top

    def _harness_fetch_image_bytes(self, d):
        """Байты картинки из записи inbox: скачивание только в память
        (паттерн п58.1: bot — fetch_file по file_id, user-режим —
        fetch_message), потолок HARNESS_VISION_MAX_BYTES. Проблема —
        CommandError (строка для модели, цикл не падает)."""
        if hasattr(self.api, 'download_message'):   # user-режим
            data = self.api.fetch_message(d['chat_id'], d['message_id'])
        elif d.get('file_id'):                      # bot: file_id
            data = self.api.fetch_file(d['file_id'])
        else:
            raise CommandError('в записи нет file_id — скачивать нечего')
        if data is None:
            raise CommandError('скачивать нечего (в сообщении нет медиа)')
        if len(data) > HARNESS_VISION_MAX_BYTES:
            mib = 1024 * 1024
            raise CommandError(f'изображение слишком большое '
                               f'({len(data) // mib} МБ — потолок '
                               f'{HARNESS_VISION_MAX_BYTES // mib} МБ)')
        return data

    def _bot_names(self):
        """Имена бота для гейта адресации в группах (п68): getMe при
        первом вызове, результат кешируется (username + first_name,
        нижний регистр, с @ и без). Сбой сети/токена — None: гейт на
        это сообщение выключен (прежнее поведение), повторная попытка
        на следующем групповом сообщении."""
        if self._core._bot_names_cache is not None:
            return self._core._bot_names_cache
        try:
            me = self.api.get_me() or {}
        except Exception as e:
            self.log.warning('harness: getMe не удался — гейт адресации '
                             'в группах выключен: %s', e)
            return None
        names = set()
        for key in ('username', 'first_name'):
            n = str(me.get(key) or '').strip().lower()
            if n:
                names.add(n)
                names.add('@' + n)
        self._core._bot_names_cache = frozenset(names)
        return self._core._bot_names_cache

    def _bot_identity(self):
        """Id + отображаемое имя бота (автор исходящих в истории
        чата, фаза 3): getMe при первом вызове, результат кешируется.
        Сбой — (None, None): запись истории без автора (конвейер
        жив), повторная попытка на следующей отправке."""
        if self._core._bot_me is None:
            try:
                self._core._bot_me = self.api.get_me() or {}
            except Exception:
                return None, None
        me = self._core._bot_me
        name = (str(me.get('first_name') or '').strip()
                or str(me.get('username') or '').strip())
        return me.get('id'), (name or None)

    def _group_addressed(self, d):
        """Групповой чат — харнес только на сообщения, адресованные
        боту: текст начинается с имени бота (п68, решение владельца
        2026-12-19). Личный чат — всегда True (гейт не применяется).
        Флаг group_address_only=false или сбой getMe — прежнее
        поведение (True). Имя — токен: после префикса не должен идти
        символ имени («@botпроверка» — не адресация, это другой
        username)."""
        if d.get('chat_type') not in ('group', 'supergroup'):
            return True
        if not self.cfg.harness_group_address_only:
            return True
        names = self._bot_names()
        if not names:
            return True
        text = str(d.get('text') or '').strip().lower()
        if not text:
            return False
        for n in names:
            if text.startswith(n):
                rest = text[len(n):]
                if not rest or rest[0] not in (
                        'abcdefghijklmnopqrstuvwxyz0123456789_+-'):
                    return True
        return False

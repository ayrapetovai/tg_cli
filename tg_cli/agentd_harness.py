"""Маршрутизация харнеса демона: очередь, ход, ответ, медиа,
типы (вынесено из agentd.py 2026-12-22 — миксин AgentDaemon).

Миксин: сессии, steer-inbox и окно объединения живут в AgentDaemon;
методы используют их через self. Поведение не менялось (п50, п64,
HARNESS.md)."""

import os
import json
import re
import time
import threading
import base64
import queue
from collections import deque

from . import harness_tools
from . import scheduler as scheduler_mod
from .api import TelegramError
from .commands import CommandError
from .harness import LLMError, TurnInterrupted, interrupt_text
from .mcp import MCP_TOOL_PREFIX
from .agentd_util import (AGENT_TYPING_REFRESH, HARNESS_ERROR_TEXT,
                          HARNESS_MERGE_HARD_CAP, HARNESS_MERGE_MAX,
                          HARNESS_SEND_RETRIES, HARNESS_SEND_RETRY_DELAY,
                          HARNESS_TYPING_SAFETY_CAP,
                          HARNESS_VISION_MAX_BYTES, HARNESS_VISION_MIME,
                          TG_TEXT_CAP,
                          _agent_image_info, _chat_not_found, _msg_plural)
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
                                    'survey'})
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
        cid = getattr(self, '_harness_chat', None)
        if cid is None or self.harness is None:
            return None
        skey = getattr(self, '_harness_session_key', None)
        return self.harness.sessions.get(skey if skey is not None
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
        mgr = getattr(self, '_mcp', None)
        if mgr is None:
            raise CommandError(f'неизвестный инструмент: {name}')
        if not getattr(self, '_harness_is_admin', False):
            raise CommandError(
                'MCP-инструменты доступны только администратору')
        return mgr.call(op, arguments,
                        chat_id=getattr(self, '_harness_chat', None))

    def _default_chat(self, op, req):
        """п68/п70/п138: нет chat — текущий чат хода (страховка:
        модель знает текущий чат из контекста и может не указывать
        id; survey/survey_results — тот же принцип). Перенос
        дословный из _harness_tool. Возврат req (возможно, копия с
        chat)."""
        if op in ('send', 'pin', 'unpin', 'pinned', 'survey',
                  'survey_results') and 'chat' not in req:
            cur = getattr(self, '_harness_chat', None)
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
            if not getattr(self, '_harness_is_admin', False):
                raise CommandError(
                    'cd доступен только администратору')
            session = self._harness_session()
            new_wd = harness_tools.cd_workdir(
                req, self._harness_cwd(),
                chat_id=getattr(self, '_harness_chat', None))
            if session is not None:
                session.workdir = json.loads(new_wd)['workdir']
            return new_wd
        return harness_tools.execute(
            op, arguments, self._harness_cwd(),
            chat_id=getattr(self, '_harness_chat', None),
            read_line_limit=self.cfg.harness_read_line_limit,
            store=self.snapshots,
            diff_context=self.cfg.harness_edit_diff_context,
            diff_enabled=self.cfg.harness_edit_diff)

    def _tool_web(self, op, arguments):
        """Веб-инструмент (webfetch/websearch, п48) — перенос
        дословный из _harness_tool. websearch — под дневным
        потолком (_web_search_budget)."""
        if op == 'websearch':
            if not self._web_search_budget.allowed():
                raise CommandError(
                    'дневной потолок websearch исчерпан '
                    f'({self._web_search_budget.used_today()}/'
                    f'{self._web_search_budget.cap}) — сообщи '
                    'владельцу')
            # Попытка учитывается сразу (включая упавшие —
            # наблюдаемость, как расход токенов у админа)
            self._web_search_budget.add()
        return harness_tools.web_execute(
            op, arguments,
            provider=self.cfg.harness_websearch_provider,
            api_key=self.cfg.harness_websearch_api_key,
            fetch_max_chars=self.cfg.harness_webfetch_max_chars,
            chat_id=getattr(self, '_harness_chat', None),
            allow_private=self.cfg.harness_webfetch_allow_private)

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
        if op in harness_tools.TOOL_NAMES:
            # файлово-оболочечный инструмент (вкл. cd) — _tool_files
            return self._tool_files(op, arguments, req)
        if op in harness_tools.WEB_TOOL_NAMES:
            # веб-инструмент (websearch — под дневным потолком)
            return self._tool_web(op, arguments)
        if op in ('send', 'send_media', 'forward', 'send_later',
                  'survey'):
            # п95: задача на подтверждение (решение владельца
            # 2026-12-22: все доставочные тулы — send/send_media/
            # forward/send_later; send_later подтверждается при
            # постановке в очередь; op_* — прямой путь CLI; п138:
            # survey — доставочный (опрос уходит в чат))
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
                        or str(getattr(self, '_harness_chat', '')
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
                        or str(getattr(self, '_harness_chat', '')
                               or '').strip()) or None
                section, preview = None, \
                    self._schedule_edit_preview(req, job)
        else:                                    # forward
            chat = req.get('to')
            section = ('Копия'
                       if str(req.get('mode') or 'forward') == 'copy'
                       else 'Пересылка')
            preview = self._forward_preview(req)
        return chat, section, preview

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
                kw = scheduler_mod.parse_every(every_raw)
                if 'recur' in kw:
                    ts = scheduler_mod.next_recur_time(kw['recur'],
                                                       now)
                    return (f'первое {scheduler_mod.format_when(ts)}, '
                            f'затем '
                            f'{scheduler_mod.format_recur(kw["recur"])}'
                            f' — периодическая')
                interval = int(kw['interval_sec'])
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
        sch = getattr(self, 'scheduler', None)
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
        media = self._harness_media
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
        cur = getattr(self, '_harness_msg', None) or {}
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
        2) картинка текущего хода (self._harness_media, п58.2) —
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
        if not getattr(self, '_harness_is_admin', False):
            raise CommandError('save_media доступен только '
                               'администратору')
        cid = getattr(self, '_harness_chat', None)
        mid_req = req.get('message_id')
        if mid_req is not None:
            # 1) конкретное сообщение (п58.3)
            data, src = self._save_media_by_id(cid, mid_req)
        elif getattr(self, '_harness_media', None):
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
            snap_id = self.snapshots.snapshot(abs_path)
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
            for d in reversed(self.inbox):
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
        inbox = getattr(self, 'inbox', None)
        if not inbox:
            return
        with self.lock:
            top = getattr(self, 'cursor', 0)
            for rec in records:
                for i in range(len(inbox) - 1, -1, -1):
                    if inbox[i] is rec:
                        top = max(top, i + 1)
                        break
            self.cursor = top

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
        if self._bot_names_cache is not None:
            return self._bot_names_cache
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
        self._bot_names_cache = frozenset(names)
        return self._bot_names_cache

    def _bot_identity(self):
        """Id + отображаемое имя бота (автор исходящих в истории
        чата, фаза 3): getMe при первом вызове, результат кешируется.
        Сбой — (None, None): запись истории без автора (конвейер
        жив), повторная попытка на следующей отправке."""
        if self._bot_me is None:
            try:
                self._bot_me = self.api.get_me() or {}
            except Exception:
                return None, None
        me = self._bot_me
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
                item = self._harness_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            cid, d = item
            # busy — для дренажа перезапуска (оп restart): старый демон
            # не останавливается, пока ответ не доехал в чат (ожидание
            # окна объединения — тоже busy: рестарт не уходит посреди
            # пачки)
            self._harness_busy = True
            try:
                mgr = getattr(self, '_mcp', None)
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
                self._harness_busy = False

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
                and self._harness_turn_chat == cid_s
                and aid == getattr(self, '_harness_turn_author', None)):
            with self.lock:
                if (self._harness_turn_chat == cid_s
                        and aid == getattr(self, '_harness_turn_author',
                                           None)):
                    self._harness_steer.setdefault(cid_s, deque()).append(d)
                    self.log.info('harness: steering чат=%s сообщение=%s '
                                  '— в текущий ход', cid_s,
                                  d.get('message_id'))
                    return
        # Потолок очереди (п52): отбрасываем НОВОЕ сообщение. Гонка
        # qsize+put между потоками (опрос и voice-воркер) harmless:
        # потолок — мягкая граница, перебор на единицу допустим
        cap = self.cfg.harness_queue_max
        if 0 < cap <= self._harness_q.qsize():
            with self.lock:
                self.harness_dropped += 1
                n_dropped = self.harness_dropped
            self.log.info('harness: очередь переполнена (потолок=%d): '
                          'сообщение отброшено чат=%s автор=%s '
                          'всего=%d', cap, cid_s, aid, n_dropped)
            self._notify_queue_dropped(cid_s, cap)
            return
        self._harness_q.put((cid_s, d))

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
                dq = self._harness_steer.get(cid)
                if not dq:
                    break
                out.append(dq.popleft())
                if not dq:
                    self._harness_steer.pop(cid, None)
        return out

    def _steer_put_front(self, cid, records):
        """Записи обратно в голову steer-inbox (откат хода —
        LLMError; опencode: «Resume steering input...»). Пустой
        список — no-op (не создаём пустой deque: restore вызывается
        и когда box пуст — LLMError до первой границы шага)."""
        if not records:
            return
        with self.lock:
            dq = self._harness_steer.setdefault(cid, deque())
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
                self._harness_turn_chat = cid
                # п101-фикс (v1.48.201): автор сообщения хода — для
                # гейта _harness_enqueue (steer — только в ход того же
                # автора). До фикса НЕ устанавливался: гейт всегда
                # видел None — steering перестал работать для реальных
                # сообщений (живой кейс владельца 2026-12-22: вопросы
                # во время хода ждали очереди 4,5 минуты). Слитая
                # пачка/остаток наследуют author_id (п64)
                self._harness_turn_author = d.get('author_id')
            # п50: сброс жёсткого прерывания — событие и ручка
            # разрыва живут только текущий ход (после установки
            # чата хода: /stop между здесь и чекпоинтами поймаётся)
            self._harness_stop.clear()
            _abort = self._harness_abort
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
                    self._harness_turn_chat = None
                    self._harness_turn_author = None   # п101: гейт снят
                    leftover = self._harness_steer.pop(cid, None)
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
        win = self._merge_window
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
                nxt = self._harness_q.get(timeout=min(remain, 0.5))
            except queue.Empty:
                continue
            if nxt is None:            # сигнал остановки — не теряем
                self._harness_q.put(nxt)
                break
            ncid, nd = nxt
            if (ncid == cid
                    and nd.get('author_id') == d.get('author_id')
                    and nd.get('type') != 'reaction'):   # п110
                sources.append(nd)
            else:
                held.append(nxt)
        for h in held:
            self._harness_q.put(h)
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
                    self.queue.append({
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
        self._harness_media (сброс в начале каждого хода) — для
        инструмента save_media: модель может записать картинку
        текущего сообщения на диск по явному запросу (автоматически
        на диск ничего не пишется — privacy п58.1 сохраняется).
        """
        self._harness_media = []   # п58.2: байты только текущего хода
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
                self._harness_media.append(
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
            mid = d.get('message_id')
            data = str(d.get('data') or '').strip()
            if mid is not None:
                head = (f'[нажатие кнопки «{data}» на сообщении #{mid}'
                        if data else
                        f'[нажатие кнопки на сообщении #{mid}')
                return head + self._author_tag(d) + ']'
            return '[нажатие кнопки]'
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
                           if self._harness_is_admin
                           and verb == 'verbose' else None)
            r = self.harness.handle(
                cid, text, is_admin=bool(d.get('admin')),
                author_id=d.get('author_id'),
                images=images or None,
                chat_title=d.get('chat'),
                session_key=self._harness_session_key,
                steer_drain=_steer_drain,
                steer_restore=_steer_restore,
                on_activity=on_activity)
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
            self._harness_media = []   # п58.2: байты не держим после хода
            self._harness_msg = None   # п58.3: запись хода тоже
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
        self._harness_chat = cid    # контекст для shell (TGCLI_CHAT_ID)
        # Ключ сессии хода (п101, изоляция в группах — решение
        # владельца 2026-12-22): ход члена группы и ход владельца
        # живут в РАЗНЫХ сессиях (истории не смешиваются: чужие
        # тул-результаты и чужой текст не видны админ-ходу и
        # наоборот). Личный чат — chat_id, как раньше (один
        # участник). _harness_session/cd — про эту сессию
        self._harness_session_key = cid
        if d.get('chat_type') in ('group', 'supergroup'):
            aid_s = d.get('author_id')
            if aid_s is not None:
                self._harness_session_key = f'{cid}:{aid_s}'
        self._harness_is_admin = bool(d.get('admin'))    # п56: cd только админу
        self._harness_msg = d       # п58.3: reply_to для save_media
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

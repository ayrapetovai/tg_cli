# -*- coding: utf-8 -*-
"""Юнит-тесты markdown-политики по умолчанию на путях харнеса
(коммит 2cbf024 + фаза-фикс владельца 2026-12-18).

Проверяет _md_kwargs/_md_text и их применение:
- юнит: дефолт (parse_mode=HTML), свой parse_mode, send_md=false;
- инструмент send (op_send): markdown → HTML (md_to_html),
  экранирование спецсимволов, plain-идентичность (квитанции),
  блоки кода (разметка внутри литералом);
- ответ LLM (_send_answer): конвертация до отправки; при сетевых
  сбоях в очередь встаёт уже сконвертированный текст + parse_mode;
- edit (op_edit): конвертация + parse_mode; фолбэк на caption —
  reply_markup отброшен, parse_mode сохранён;
- медиа (op_send_media): подпись не тронута (plain);
- п94: markdown-таблицы → <pre> с выравниванием колонок (шапка
  жирным, эмодзи-ширина, инлайн-разметка в ячейках, \\| — литерал,
  не-табличные строки с | не трогаются);
- п148: заголовки #…###### → маркер уровня ʜ¹-ʜ⁶ в начале строки
  + <b>текст</b> (уровень = число решёток; **оболочка** модели
  снимается; #без пробела/7 решёток/блок кода — не заголовки).

Запуск: python test_harness_markdown.py (cwd не важен).
"""
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
# Герметичность секретов (п103/п106): MemoryStore вместо keyring ОС
# (run_all.py ставит то же значение); токен демона — инъекция в
# хранилище процесса: plaintext в config.json больше не читается (п106)
os.environ.setdefault('TG_CLI_SECRETS_MEMORY', '1')

from tg_cli import agentd
from tg_cli.api import TelegramError
from tg_cli.commands import _MD_HEADING_MARK, md_to_html
from tg_cli.config import Config
from tg_cli import secrets_store  # noqa: E402

# Токен демона — только keyring (п106): инъекция в хранилище процесса
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_markdown'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0

MD = '**жирный** и `код`, [ссылка](https://x.ru) <tag> & всё'
MD_HTML = ('<b>жирный</b> и <code>код</code>, '
           '<a href="https://x.ru">ссылка</a> &lt;tag&gt; &amp; всё')


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


class FakeAPI:
    """Журналирует отправки/правки; send_fails — сетевые сбои send."""

    def __init__(self, send_fails=0, edit_text_error=None):
        self.send_fails = send_fails
        self.edit_text_error = edit_text_error
        self.sent_calls = 0
        self.sent = []        # (chat, text, kwargs)
        self.edits = []       # (chat, mid, text, kwargs)
        self.captions = []    # (chat, mid, caption, kwargs)
        self.media = []       # (kind, chat, caption)

    def send_message(self, chat, text, **kw):
        self.sent_calls += 1
        if self.sent_calls <= self.send_fails:
            raise TelegramError(f'сетевой сбой {self.sent_calls}')
        self.sent.append((chat, text, kw))
        return {'message_id': 1}

    def edit_message_text(self, chat, mid, text, **kw):
        if self.edit_text_error:
            raise self.edit_text_error
        self.edits.append((chat, mid, text, kw))
        return {'message_id': mid}

    def edit_message_caption(self, chat, mid, caption, **kw):
        self.captions.append((chat, mid, caption, kw))
        return {'message_id': mid}

    def send_photo(self, chat, src, caption, reply_id, silent):
        self.media.append(('photo', chat, caption))
        return {'message_id': 1}

    def send_document(self, chat, src, caption, reply_id, silent):
        self.media.append(('document', chat, caption))
        return {'message_id': 1}

    def send_voice(self, chat, src, caption, reply_id, silent):
        self.media.append(('voice', chat, caption))
        return {'message_id': 1}

    def send_chat_action(self, chat, action='typing'):
        return True


_cfg_n = [0]


def make_daemon(send_md=True, send_fails=0, edit_text_error=None):
    _cfg_n[0] += 1
    p = TMP / f'cfg{_cfg_n[0]}.json'
    data = {'token': 'x',
            'harness': {'enabled': True, 'api_key': 'k', 'model': 'm'}}
    if not send_md:
        data['send_md'] = False
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    api = FakeAPI(send_fails=send_fails, edit_text_error=edit_text_error)
    ctx = SimpleNamespace(config=Config(p), api=api)
    return api, agentd.AgentDaemon(ctx, None, 'allow')


# time.sleep — в журнал (паузы ретрая не ждём по-настоящему)
_real_sleep = time.sleep
slept = []
time.sleep = lambda s: slept.append(s)
try:
    # 1. Юнит _md_kwargs/_md_text
    api, d = make_daemon()
    kw, need = d._md_kwargs({})
    check('_md_kwargs: дефолт — parse_mode=HTML + need_md',
          kw == {'parse_mode': 'HTML'} and need is True)
    kw, need = d._md_kwargs({'parse_mode': 'Markdown'})
    check('_md_kwargs: свой parse_mode — без конвертации',
          kw == {'parse_mode': 'Markdown'} and need is False)
    api, d = make_daemon(send_md=False)
    kw, need = d._md_kwargs({})
    check('_md_kwargs: send_md=false — без конвертации',
          kw == {} and need is False)

    # 2. Инструмент send: markdown → HTML
    api, d = make_daemon()
    d.op_send({'chat': '100', 'text': MD})
    check('send: markdown сконвертирован в HTML', api.sent[0][1] == MD_HTML)
    check('send: parse_mode=HTML в API',
          api.sent[0][2].get('parse_mode') == 'HTML')

    # 3. Plain-текст (квитанции): идентичность
    api, d = make_daemon()
    d.op_send({'chat': '100', 'text': 'Сессия стёрта'})
    check('send: plain-текст — идентичность + parse_mode',
          api.sent[0][1] == 'Сессия стёрта'
          and api.sent[0][2].get('parse_mode') == 'HTML')

    # 4. send_md=false: литерал, parse_mode нет
    api, d = make_daemon(send_md=False)
    d.op_send({'chat': '100', 'text': MD})
    check('send_md=false: текст литералом, parse_mode нет',
          api.sent[0][1] == MD and 'parse_mode' not in api.sent[0][2])

    # 5. Свой parse_mode у вызывающего: текст как есть
    api, d = make_daemon()
    d.op_send({'chat': '100', 'text': MD,
               'kwargs': {'parse_mode': 'Markdown'}})
    check('send: свой parse_mode уважается (текст не тронут)',
          api.sent[0][1] == MD
          and api.sent[0][2].get('parse_mode') == 'Markdown')

    # 6. Ответ LLM: конвертация до отправки
    api, d = make_daemon()
    ok = d._send_answer('100', MD)
    check('ответ: доставлен сконвертированным + parse_mode',
          ok is True and api.sent[0][1] == MD_HTML
          and api.sent[0][2].get('parse_mode') == 'HTML')

    # 7. Ответ LLM при сбоях: в очередь — сконвертированный текст
    api, d = make_daemon(send_fails=10 ** 9)
    ok = d._send_answer('100', MD)
    rec = d._run.queue[0]
    check('ответ: попытки исчерпаны — False, одна запись очереди',
          ok is False and len(d._run.queue) == 1)
    check('ответ: в очередь — сконвертированный текст + parse_mode',
          rec['text'] == MD_HTML
          and rec['kwargs'] == {'parse_mode': 'HTML'})

    # 8. Edit: конвертация + parse_mode
    api, d = make_daemon()
    d.op_edit({'chat': '100', 'mid': 5, 'text': MD})
    check('edit: сконвертированный текст + parse_mode',
          api.edits[0][2] == MD_HTML
          and api.edits[0][3].get('parse_mode') == 'HTML')

    # 9. Edit-фолбэк на caption: reply_markup отброшен
    api, d = make_daemon(
        edit_text_error=TelegramError("message can't be edited"))
    d.op_edit({'chat': '100', 'mid': 5, 'text': MD,
               'kwargs': {'reply_markup': {'inline_keyboard': []}}})
    check('edit caption: reply_markup отброшен, parse_mode сохранён',
          len(api.captions) == 1
          and 'reply_markup' not in api.captions[0][3]
          and api.captions[0][3].get('parse_mode') == 'HTML')
    check('edit caption: текст сконвертирован',
          api.captions[0][2] == MD_HTML)

    # 10. Медиа: подпись не тронута (plain)
    api, d = make_daemon()
    d.op_send_media({'kind': 'photo', 'chat': '100', 'source': 'x',
                     'caption': MD})
    check('медиа: подпись литералом (политика не заявлена)',
          api.media[0] == ('photo', '100', MD))

    # 11. Блоки кода: разметка внутри остаётся литералом
    api, d = make_daemon()
    d.op_send({'chat': '100', 'text': '```\ncode **block**\n```'})
    check('send: блок кода — разметка внутри литералом',
          api.sent[0][1] == '<pre>code **block**</pre>')

    # 12. п67: язык в ```блоке``` — class для подсветки Telegram
    api, d = make_daemon()
    d.op_send({'chat': '100',
               'text': '```python\nif __name__ == "__main__":\n'
                       '    print(1)\n```'})
    check('п67: язык — class language-python, код под защитой '
          '(__main__ не жирный)',
          api.sent[0][1] == '<pre><code class="language-python">'
                            'if __name__ == "__main__":\n'
                            '    print(1)</code></pre>')
    api, d = make_daemon()
    d.op_send({'chat': '100', 'text': '```\ncode\n```'})
    check('п67: без строки языка — обычный <pre> (как прежде)',
          api.sent[0][1] == '<pre>code</pre>')
    api, d = make_daemon()
    d.op_send({'chat': '100', 'text': '```\npython\n```'})
    check('п67: одна строка в блоке — язык не определён',
          api.sent[0][1] == '<pre>python</pre>')
    api, d = make_daemon()
    d.op_send({'chat': '100',
               'text': '```python\nif a < b and c > d:\n    pass\n```'})
    check('п67: экранирование внутри блока с языком',
          api.sent[0][1] == '<pre><code class="language-python">'
                            'if a &lt; b and c &gt; d:\n'
                            '    pass</code></pre>')

    # 13. п94: markdown-таблицы → <pre> с выравниванием колонок
    check('таблица: точный рендер, шапка жирным',
          md_to_html('| a | b |\n|---|---|\n| 1 | 2 |')
          == '<pre><b>| a | b |</b>\n| 1 | 2 |</pre>')
    tbl = ('текст до\n| # | Задача | Выбор |\n|---|--------|-------|\n'
           '| 1 | Дата | shell |\n| 2 | Арифм | python |\nтекст после')
    check('таблица: рендер + текст вокруг сохранён, колонки ровны',
          md_to_html(tbl) ==
          'текст до\n<pre><b>| # | Задача | Выбор  |</b>\n'
          '| 1 | Дата   | shell  |\n| 2 | Арифм  | python |</pre>\n'
          'текст после')
    check('таблица: разделитель |---| не виден',
          '---' not in md_to_html(tbl))
    check('таблица: эмодзи — ширина 2, колонки ровные',
          md_to_html('| знак | x |\n|---|---|\n| ✅ | y |')
          == '<pre><b>| знак | x |</b>\n| ✅   | y |</pre>')
    check('таблица: инлайн-разметка в ячейках сконвертирована',
          md_to_html('| `x` | b |\n|---|---|\n| **ж** | y |')
          == '<pre><b>| <code>x</code> | b |</b>\n| <b>ж</b> | y |</pre>')
    check('таблица: \\| — литеральный pipe в ячейке',
          md_to_html('| a \\| b | c |\n|---|---|\n| 1 | 2 |')
          == '<pre><b>| a | b | c |</b>\n| 1     | 2 |</pre>')
    check('таблица: строки с | без разделителя — как есть',
          md_to_html('| a | b\nc | d |') == '| a | b\nc | d |')
    api, d = make_daemon()
    d.op_send({'chat': '100',
               'text': '| a | b |\n|---|---|\n| 1 | 2 |'})
    check('таблица: путь демона op_send — <pre> в отправке',
          api.sent[0][1] == '<pre><b>| a | b |</b>\n| 1 | 2 |</pre>')

    # 14. п148: заголовки #…###### → маркер уровня ʜ¹-ʜ⁶ в начале
    # строки + <b>текст</b> (в Telegram нативных заголовков нет;
    # размер шрифта не меняется — маркер уровня Unicode small caps)
    check('заголовок: # → ʜ¹ <b>текст</b>',
          md_to_html('# Заголовок') == 'ʜ¹ <b>Заголовок</b>')
    check('заголовок: ### → маркер ʜ³ в начале',
          md_to_html('### Подзаголовок') == 'ʜ³ <b>Подзаголовок</b>')
    check('заголовок: все уровни 1-6 → свои маркеры',
          all(md_to_html('#' * n + f' Т{n}')
              == _MD_HEADING_MARK[n] + f' <b>Т{n}</b>'
              for n in range(1, 7)))
    check('заголовок: ## **текст** — оболочка снята, без вложенных <b>',
          md_to_html('## **Базовая структура**')
          == 'ʜ² <b>Базовая структура</b>')
    check('заголовок: несколько **фрагментов** — обёртка сверху',
          md_to_html('## **a** и **b**') == 'ʜ² <b><b>a</b> и <b>b</b></b>')
    check('заголовок: инлайн-код внутри — плейсхолдер резолвится',
          md_to_html('## Метод `calc`') == 'ʜ² <b>Метод <code>calc</code></b>')
    check('заголовок: курсив внутри — <b><i>…</i></b>',
          md_to_html('## *курсив*') == 'ʜ² <b><i>курсив</i></b>')
    check('заголовок: текст вокруг сохранён',
          md_to_html('до\n## Заголовок\nпосле')
          == 'до\nʜ² <b>Заголовок</b>\nпосле')
    check('заголовок: хвостовой пробел снят',
          md_to_html('## Текст ') == 'ʜ² <b>Текст</b>')
    check('не заголовок: #без пробела — как есть',
          md_to_html('#без пробела') == '#без пробела')
    check('не заголовок: 7 решёток — как есть',
          md_to_html('####### семь') == '####### семь')
    check('не заголовок: решётка в середине строки — как есть',
          md_to_html('a # b') == 'a # b')
    check('заголовок внутри блока кода — литерал',
          md_to_html('```\n# не заголовок\n```')
          == '<pre># не заголовок</pre>')
    api, d = make_daemon()
    d.op_send({'chat': '100', 'text': '## Итог\n**жирный**'})
    check('заголовок: путь демона op_send — маркер в отправке',
          api.sent[0][1] == 'ʜ² <b>Итог</b>\n<b>жирный</b>')

finally:
    time.sleep = _real_sleep

print(f'всего проверок: {TOTAL}')
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL}:')
    for name in FAILED:
        print(f'  - {name}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

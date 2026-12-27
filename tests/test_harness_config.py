# -*- coding: utf-8 -*-
"""Юнит-тесты фазы 1 харнеса: секция harness в конфиге + валидация.

Матрица (HARNESS.md, «План реализации», фаза 1):
  * нет файла конфига — дефолты, ошибок нет;
  * нет секции harness — дефолты, ошибок нет;
  * enabled=true без model — ошибка (демон отказывается стартовать);
    ключ endpoint'а — в keyring (п106: в секции harness поля нет);
    корректная секция — ошибок нет;
  * битый файл и мусор в секции — load() терпит, дефолты;
  * частичная секция — пропущенные ключи берут дефолты через свойства;
  * числа: мусор/отрицательные — дефолт, token_cap_per_day=0 — выключен;
  * prompts: override, обрезка пробелов, пустая строка — None;
  * п72 → п106: плейсхолдеры шаблона <...> — отказ старта (harness-
    поля при enabled=true; токен не задан/плейсхолдер в keyring —
    всегда); find_placeholders/token_error;
  * MCP (план поддержки, фаза 1): структура harness.mcp — отказ
    старта при мусоре (mcp/имя/command/env/cwd/disabled);
    disabled-сервер не проверяется; неизвестные ключи сервера —
    предупреждение в лог, старт не блокируется; mcp_call_timeout —
    coerce (мусор/отрицательное — дефолт, 0 — без потолка);
  * встраивание: AgentDaemon.__init__ падает при enabled без модели
    и проходит при корректной секции (ключ не обязателен); ключи
    компактификации (фон/буфер/модель саммари) доходят до Harness;
  * save/load: секция переживает round-trip;
  * session_path: дефолт None, относительный — от каталога конфига,
    абсолютный — как есть; предупреждения «неизвестные ключи» нет;
  * п57: температура — дефолт 0.5, валидные 0–2, мусор/вне диапазона
    — дефолт свойства; при enabled=true мусор — отказ старта.

Запуск: python test_harness_config.py (cwd не важен).
"""
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

# Герметичность секретов (п103 уровень 1): MemoryStore вместо keyring
# ОС — тесты не трогают настоящее хранилище (run_all.py ставит то же)
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import agentd, secrets_store
from tg_cli.commands import CommandError
from tg_cli.config import (HARNESS_DEFAULTS, Config, find_placeholders,
                           harness_config_error, token_error)

# Токен демона — только keyring (п106): инъекция в хранилище
# процесса (все Config файла видят его через default_store)
secrets_store.default_store().set('token', 'x')

TMP = Path(tempfile.gettempdir()) / 'tgcli_harness_unit'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

FAILED = []
TOTAL = 0


def check(name, cond):
    global TOTAL
    TOTAL += 1
    tag = '[ok]  ' if cond else '[FAIL]'
    print(f'{tag} {name}')
    if not cond:
        FAILED.append(name)


def cfg_with(data):
    """Config с файлом: data — содержимое (None — файла нет)."""
    p = TMP / f'cfg_{abs(hash(json.dumps(data, sort_keys=True, default=str)))}.json'
    if data is not None:
        p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return Config(p)


# 1. Нет файла — дефолты, ошибок нет
c = cfg_with(None)
check('нет файла: enabled=false', c.harness_enabled is False)
check('нет файла: валидация молчит', harness_config_error(c.data.get('harness')) is None)
check('нет файла: base_url по умолчанию',
      c.harness_base_url == HARNESS_DEFAULTS['base_url'])
check('нет файла: API-ключ/модель не заданы',
      c.harness_api_key is None and c.harness_model is None)
check('нет файла: числа по умолчанию',
      (c.harness_context_tokens_user, c.harness_context_tokens_admin,
       c.harness_compact_keep, c.harness_token_cap_per_day,
       c.harness_max_iters)
      == (16000, 32000, 8000, 500000, 25))
check('нет файла: mcp по умолчанию', c.harness_mcp == {}
      and c.harness_mcp_call_timeout == 60)

# 2. Конфиг есть, секции harness нет — дефолты, ошибок нет
c = cfg_with({'token': 'x', 'owner_id': '1'})
check('нет секции: enabled=false', c.harness_enabled is False)
check('нет секции: валидация молчит', harness_config_error(c.data.get('harness')) is None)
check('нет секции: prompts по умолчанию',
      c.harness_prompts == {'admin': None, 'user': None})

# 3. enabled=true: обязательна только model (ключ endpoint'а —
#    keyring, п106: в секции harness поля нет)
c = cfg_with({'harness': {'enabled': True}})
err = harness_config_error(c.data.get('harness'))
check('enabled без модели: ошибка про model',
      err is not None and 'model' in err)
c = cfg_with({'harness': {'enabled': True, 'api_key': 'sk-x'}})
err = harness_config_error(c.data.get('harness'))
check('легаси-ключ api_key в секции (п106): ошибка про model',
      err is not None and 'model' in err)
c = cfg_with({'harness': {'enabled': True, 'model': 'm'}})
check('enabled без ключа (локальный endpoint): ошибок нет',
      harness_config_error(c.data.get('harness')) is None)
c = cfg_with({'harness': {'enabled': True, 'api_key': '  ', 'model': 'm'}})
check('легаси-ключ с пробелами — неизвестный, ошибок нет',
      harness_config_error(c.data.get('harness')) is None)

# 4. Корректная секция — ошибок нет, свойства читаются (ключ — из
#    keyring, п106)
c = cfg_with({'harness': {'enabled': True,
                          'model': 'test-model',
                          'base_url': 'http://127.0.0.1:9/v1'}})
secrets_store.default_store().set('harness_api_key', 'sk-x')
check('корректная секция: валидация молчит',
      harness_config_error(c.data.get('harness')) is None)
check('корректная секция: enabled=true', c.harness_enabled is True)
check('корректная секция: ключ (keyring)/модель/endpoint читаются',
      (c.harness_api_key, c.harness_model, c.harness_base_url)
      == ('sk-x', 'test-model', 'http://127.0.0.1:9/v1'))

# 4a. п84 (решение владельца 2026-12-21): ключи auto_report_admin /
# auto_report_user удалены — доставка финалов структурна (итог через
# send + страховка демоном). Старый ключ в конфиге — неизвестный:
# старт не блокируется (предупреждение в лог)
check('п84: ключей auto_report_* в HARNESS_DEFAULTS нет',
      'auto_report_admin' not in HARNESS_DEFAULTS
      and 'auto_report_user' not in HARNESS_DEFAULTS)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'auto_report_admin': True}})
check('п84: старый ключ — валидация молчит (неизвестный, warning в лог)',
      harness_config_error(c.data.get('harness')) is None)

# 4a2. steer (steering — HARNESS.md «Steering: сообщения во время
#      хода — в LLM», план 2026-12-20): дефолт true — сообщение во
#      время хода внедряется в текущий ход (opencode); false —
#      прежнее поведение (сообщение ждёт конца хода)
c = cfg_with({'harness': {'enabled': True, 'model': 'm'}})
check('steer: дефолт true', c.harness_steer is True)
c = cfg_with({'harness': {'enabled': True, 'model': 'm', 'steer': False}})
check('steer: false — kill switch', c.harness_steer is False)
c = cfg_with({'harness': {'enabled': True, 'model': 'm', 'steer': 'мусор'}})
check('steer: мусор — bool-семантика (truthy)', c.harness_steer is True)

# 4b. Неизвестные ключи — не фатально: старт не блокируется,
#     предупреждение пишется в лог (фикс LLM 2026-12-18, доработано)
class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


cap = _Capture()
_tglog = logging.getLogger('tg_cli')
_tglog.addHandler(cap)
try:
    err = harness_config_error({'enabled': True, 'model': 'm',
                                'лишний_ключ': 1})
finally:
    _tglog.removeHandler(cap)
check('неизвестные ключи: старт не блокируется', err is None)
check('неизвестные ключи: предупреждение в лог',
      any('неизвестные ключи' in m for m in cap.messages))
err = harness_config_error({'enabled': True, 'model': 'm',
                            'workdir': 'x', 'context_tokens_user': 5})
check('известные ключи (workdir/context_tokens_user): тихо', err is None)
# п98.1: старый единый ключ context_tokens не обрабатывается —
# как любой неизвестный ключ (решение владельца 2026-12-22)
cap_dep = _Capture()
_tglog.addHandler(cap_dep)
try:
    err = harness_config_error({'enabled': True, 'model': 'm',
                                'context_tokens': 256000})
finally:
    _tglog.removeHandler(cap_dep)
check('п98: старый ключ context_tokens — старт не блокируется',
      err is None)
check('п98: старый ключ — как неизвестный (общее предупреждение)',
      any('неизвестные ключи' in m and 'context_tokens' in m
          for m in cap_dep.messages))
err = harness_config_error({'enabled': False, 'мусор': 1})
check('enabled=false: неизвестные ключи игнорируются', err is None)

# 4c. п72: плейсхолдеры шаблона в harness при enabled=true — отказ
#     старта: незаполненный <...> уронил бы вызов модели в рантайме
c = cfg_with({'harness': {'enabled': True, 'model': '<имя модели>'}})
err = harness_config_error(c.data.get('harness'))
check('плейсхолдер model: ошибка', err is not None
      and 'model' in err and 'плейсхолдер' in err)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'base_url': '<LLM API URL>'}})
err = harness_config_error(c.data.get('harness'))
check('плейсхолдер base_url: ошибка', err is not None
      and 'base_url' in err and 'плейсхолдер' in err)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'api_key': '<LLM API KEY>'}})
err = harness_config_error(c.data.get('harness'))
check('легаси api_key-плейсхолдер в секции (п106): игнорируется',
      err is None)
c = cfg_with({'harness': {'enabled': False, 'model': '<имя модели>',
                          'base_url': '<LLM API URL>'}})
check('enabled=false: плейсхолдеры игнорируются',
      harness_config_error(c.data.get('harness')) is None)

# 4d. п72 → п106: find_placeholders (секретные поля из схемы удалены)
#     и token_error (токен — только keyring)
c = cfg_with({'token': '<Telegram bot API KEY>',
              'harness': {'base_url': '<LLM API URL>',
                          'api_key': '<LLM API KEY>',
                          'model': '<имя модели>'}})
check('find_placeholders: base_url и model (п106: 2 поля)',
      find_placeholders(c.data) == ['harness.base_url', 'harness.model'])
c = cfg_with({'token': '123:abc', 'harness': {'model': 'm'}})
check('find_placeholders: заполнено — пустой список',
      find_placeholders(c.data) == [])
c = cfg_with({'token': 'sk-<x>', 'harness': {'model': 'a<b'}})
check('find_placeholders: <...> внутри значения — не плейсхолдер',
      find_placeholders(c.data) == [])
check('token_error: не задан — ошибка (п106)',
      token_error(None) is not None
      and 'не задан' in token_error(None))
check('token_error: плейсхолдер (keyring) — ошибка',
      token_error('<Telegram bot API KEY>') is not None)
check('token_error: задан — None',
      token_error('123:abc') is None)

# 4e. MCP (план поддержки, фаза 1): структура harness.mcp — отказ
#     старта при мусоре; disabled-сервер не проверяется; неизвестные
#     ключи сервера — предупреждение в лог, старт не блокируется
ok_srv = {'command': ['python', '-m', 'fake_mcp']}
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': ok_srv}}})
check('mcp корректная секция: валидация молчит',
      harness_config_error(c.data.get('harness')) is None)
check('mcp корректная секция: читается через свойство',
      c.harness_mcp == {'srv': ok_srv})
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': 'мусор'}})
err = harness_config_error(c.data.get('harness'))
check('mcp не dict: ошибка', err is not None and 'mcp' in err)
check('mcp мусор: свойство — пустой map', c.harness_mcp == {})
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'': ok_srv}}})
err = harness_config_error(c.data.get('harness'))
check('mcp пустое имя сервера: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': 'мусор'}}})
err = harness_config_error(c.data.get('harness'))
check('mcp сервер не dict: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': []}}}})
err = harness_config_error(c.data.get('harness'))
check('mcp command пустой массив: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': 'python'}}}})
err = harness_config_error(c.data.get('harness'))
check('mcp command не массив: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': ['ok', '']}}}})
err = harness_config_error(c.data.get('harness'))
check('mcp command пустая строка: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': ['x'],
                                          'env': {'K': 1}}}}})
err = harness_config_error(c.data.get('harness'))
check('mcp env не map строк: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': ['x'], 'cwd': 5}}}})
err = harness_config_error(c.data.get('harness'))
check('mcp cwd не строка: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': ['x'],
                                          'disabled': 'да'}}}})
err = harness_config_error(c.data.get('harness'))
check('mcp disabled не bool: ошибка', err is not None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': [],
                                          'disabled': True}}}})
check('mcp disabled-сервер с битым command: ошибок нет',
      harness_config_error(c.data.get('harness')) is None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp': {'srv': {'command': ['x'],
                                          'unknown_key': 1}}}})
check('mcp неизвестный ключ сервера: старт не блокируется',
      harness_config_error(c.data.get('harness')) is None)
c = cfg_with({'harness': {'enabled': False, 'mcp': 'мусор'}})
check('enabled=false: мусорный mcp игнорируется',
      harness_config_error(c.data.get('harness')) is None)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp_call_timeout': 'мусор'}})
check('mcp_call_timeout мусор: дефолт 60',
      c.harness_mcp_call_timeout == 60)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp_call_timeout': 0}})
check('mcp_call_timeout 0: без потолка', c.harness_mcp_call_timeout == 0)
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'mcp_call_timeout': -5}})
check('mcp_call_timeout отрицательный: дефолт',
      c.harness_mcp_call_timeout == 60)

# 5. enabled=false при пустой остальной секции — ошибок нет
c = cfg_with({'harness': {'enabled': False}})
check('enabled=false: валидация молчит',
      harness_config_error(c.data.get('harness')) is None)

# 6. Битый файл — load() терпит, дефолты
p = TMP / 'broken.json'
p.write_text('{не json', encoding='utf-8')
c = Config(p)
check('битый файл: не упал, enabled=false', c.harness_enabled is False)
check('битый файл: валидация молчит', harness_config_error(c.data.get('harness')) is None)

# 7. Мусор в секции (не dict) — дефолты, ошибок нет
c = cfg_with({'harness': 'мусор'})
check('секция-мусор: enabled=false', c.harness_enabled is False)
check('секция-мусор: валидация молчит', harness_config_error(c.data.get('harness')) is None)
check('секция-мусор: числа по умолчанию', c.harness_max_iters == 25)

# 8. Частичная секция — пропущенные ключи = дефолты через свойства
c = cfg_with({'harness': {'enabled': True, 'model': 'm',
                          'context_tokens_user': 5000}})
check('частичная секция: заданное читается',
      c.harness_context_tokens_user == 5000)
check('частичная секция: пропущенные — дефолты (п98: раздельные окна)',
      (c.harness_context_tokens_admin, c.harness_compact_keep,
       c.harness_token_cap_per_day, c.harness_max_iters)
      == (32000, 8000, 500000, 25))

# 9. Числа: мусор и отрицательные — дефолт; 0 для потолка — выключен
c = cfg_with({'harness': {'context_tokens_user': 'abc', 'compact_keep': -5,
                          'max_iters': 0, 'token_cap_per_day': 0}})
check('мусорное число: дефолт', c.harness_context_tokens_user == 16000)
check('отрицательное число: дефолт', c.harness_compact_keep == 8000)
check('max_iters=0: дефолт (итерации нужны)', c.harness_max_iters == 25)
check('token_cap_per_day=0: выключен', c.harness_token_cap_per_day == 0)

# 10. prompts: override, обрезка, пустая строка — None
c = cfg_with({'harness': {'prompts': {'admin': '  ты админ-ассистент ',
                                      'user': '   '}}})
check('prompts: admin override (обрезка)',
      c.harness_prompts['admin'] == 'ты админ-ассистент')
check('prompts: пустая строка — None', c.harness_prompts['user'] is None)
c = cfg_with({'harness': {'prompts': 'мусор'}})
check('prompts-мусор: оба None',
      c.harness_prompts == {'admin': None, 'user': None})

# 11. Строковое enabled: 'true' — истина, 'off' — ложь
c = cfg_with({'harness': {'enabled': 'true'}})
check("enabled='true' — истина", c.harness_enabled is True)
c = cfg_with({'harness': {'enabled': 'off', 'model': 'm'}})
check("enabled='off' — ложь, валидация молчит",
      c.harness_enabled is False
      and harness_config_error(c.data.get('harness')) is None)

# 11b. session_path: кастомный путь к файлу сессий (доработка LLM;
#      владелец 2026-12-18: оставить и довести до полноты)
check('session_path: ключ есть в HARNESS_DEFAULTS',
      'session_path' in HARNESS_DEFAULTS)
c = cfg_with({'token': 'x'})
check('session_path: дефолт None', c.harness_session_path is None)
c = cfg_with({'token': 'x', 'harness': {'session_path': '  sess/my.db  '}})
check('session_path: относительный — от каталога конфига',
      c.harness_session_path == str(TMP / 'sess' / 'my.db'))
# п77: на Linux «C:\...» не абсолютный (Path.is_absolute — False) —
# абсолютный путь по платформе
abs_s = (r'C:\other\sess.db' if sys.platform == 'win32'
         else '/other/sess.db')
c = cfg_with({'token': 'x',
              'harness': {'session_path': abs_s}})
check('session_path: абсолютный — как есть',
      c.harness_session_path == abs_s)
c = cfg_with({'token': 'x', 'harness': {'session_path': '   '}})
check('session_path: только пробелы — None', c.harness_session_path is None)
cap2 = _Capture()
_tglog.addHandler(cap2)
try:
    err = harness_config_error({'enabled': True, 'model': 'm',
                                'session_path': 'x.db'})
finally:
    _tglog.removeHandler(cap2)
check('session_path: без предупреждения «неизвестные ключи» '
      '(ложное срабатывание 2026-12-18)',
      err is None and not any('неизвестные ключи' in m for m in cap2.messages))

# 12. Встраивание: демон отказывается стартовать при enabled без ключа
class _Ctx:
    def __init__(self, config):
        self.config = config
        self.api = None


bad = cfg_with({'token': 'x', 'harness': {'enabled': True}})
try:
    agentd.AgentDaemon(_Ctx(bad), None, 'open')
    check('демон: enabled без модели — отказ старта', False)
except CommandError as e:
    check('демон: enabled без модели — отказ старта', 'model' in str(e))

bad2 = cfg_with({'token': 'x',
                 'harness': {'enabled': True, 'api_key': 'k'}})
try:
    agentd.AgentDaemon(_Ctx(bad2), None, 'open')
    check('демон: enabled без модели (легаси api_key) — отказ старта',
          False)
except CommandError as e:
    check('демон: enabled без модели (легаси api_key) — отказ старта',
          'model' in str(e))

no_key = cfg_with({'token': 'x',
                   'harness': {'enabled': True, 'model': 'm'}})
try:
    d = agentd.AgentDaemon(_Ctx(no_key), None, 'open')
    check('демон: enabled без ключа — старт проходит', d.cfg.harness_enabled)
except Exception as e:
    check('демон: enabled без ключа — старт проходит', False)
    print(f'       unexpected: {e!r}')

ok_cfg = cfg_with({'token': 'x', 'harness': {'enabled': True,
                                             'model': 'm'}})
try:
    d = agentd.AgentDaemon(_Ctx(ok_cfg), None, 'open')
    check('демон: корректная секция — старт проходит', d.cfg.harness_enabled)
except Exception as e:
    check('демон: корректная секция — старт проходит', False)
    print(f'       unexpected: {e!r}')

no_h = cfg_with({'token': 'x'})
try:
    agentd.AgentDaemon(_Ctx(no_h), None, 'open')
    check('демон: без секции harness — старт проходит (CLI-режим)', True)
except Exception:
    check('демон: без секции harness — старт проходит (CLI-режим)', False)

# 12b. п72 → п106: токен не задан / плейсхолдер в keyring — отказ
#      старта с понятной причиной (иначе непонятный 401 от getMe на
#      первом опросе); демо — офлайн-симуляция, токен не нужен
store_tok = secrets_store.default_store()
store_tok.delete('token')
try:
    agentd.AgentDaemon(_Ctx(cfg_with({})), None, 'open')
    check('демон: токен не задан — отказ старта', False)
except CommandError as e:
    check('демон: токен не задан — отказ старта', 'не задан' in str(e))
store_tok.set('token', '<Telegram bot API KEY>')
try:
    agentd.AgentDaemon(_Ctx(cfg_with({})), None, 'open')
    check('демон: плейсхолдер токена в keyring — отказ старта', False)
except CommandError as e:
    check('демон: плейсхолдер токена в keyring — отказ старта',
          'плейсхолдер' in str(e))


class _DemoCtx(_Ctx):
    demo = True


store_tok.delete('token')
try:
    d_demo = agentd.AgentDaemon(_DemoCtx(cfg_with({})), None, 'open')
    check('демон: без токена в демо-режиме — старт проходит',
          d_demo.cfg.token is None)
except Exception as e:
    check('демон: без токена в демо-режиме — старт проходит', False)
    print(f'       unexpected: {e!r}')
store_tok.set('token', 'x')
ph_h = cfg_with({'token': 'x',
                 'harness': {'enabled': True, 'model': '<имя модели>'}})
try:
    agentd.AgentDaemon(_Ctx(ph_h), None, 'open')
    check('демон: плейсхолдер model в harness — отказ старта', False)
except CommandError as e:
    check('демон: плейсхолдер model в harness — отказ старта',
          'model' in str(e) and 'плейсхолдер' in str(e))
ph_off = cfg_with({'token': 'x', 'harness': {'enabled': False,
                                             'model': '<имя модели>'}})
try:
    agentd.AgentDaemon(_Ctx(ph_off), None, 'open')
    check('демон: плейсхолдер при enabled=false — старт проходит', True)
except Exception:
    check('демон: плейсхолдер при enabled=false — старт проходит', False)

# 12c. Проводка: ключи компактификации доходят до Harness (мутационное
#      ревью v1.48.95: убери проводку — тесты молчали; ключи конфига
#      могли тихо не работать); п98 — окна ролей раздельные
w = cfg_with({'token': 'x', 'harness': {
    'enabled': True, 'model': 'm',
    'context_tokens_user': 100000, 'context_tokens_admin': 50000,
    'compaction_background': False, 'compact_buffer': '20%',
    'compaction_model': 'sum-model'}})
try:
    d = agentd.AgentDaemon(_Ctx(w), None, 'open')
    hw = d._core.harness
    check('проводка: compaction_background=False дошёл до Harness',
          hw._compaction.background is False)
    check('проводка: окна ролей дошли (п98)',
          hw._compaction.context_tokens_user == 100000
          and hw._compaction.context_tokens_admin == 50000)
    check('проводка: compact_buffer дошёл (потолок по роли)',
          hw._compaction.compact_buffer == '20%' and hw._ceiling('user') == 80000
          and hw._ceiling('admin') == 40000)
    check('проводка: compaction_model — клиент суммаризации',
          hw._llm.summary_client is not None
          and hw._llm.summary_client.model == 'sum-model')
except Exception as e:
    check('проводка: ключи компактификации дошли до Harness', False)
    print(f'       unexpected: {e!r}')
w2 = cfg_with({'token': 'x',
               'harness': {'enabled': True, 'model': 'm'}})
try:
    d2 = agentd.AgentDaemon(_Ctx(w2), None, 'open')
    hw2 = d2._core.harness
    check('проводка: без ключей — дефолты Harness (фон вкл, буфера '
          'нет, клиента нет)',
          hw2._compaction.background is True and hw2._compaction.compact_buffer is None
          and hw2._llm.summary_client is None)
except Exception as e:
    check('проводка: без ключей — дефолты Harness', False)
    print(f'       unexpected: {e!r}')

# 13. save/load: секция переживает round-trip
c = cfg_with({'token': 'x'})
c.data['harness']['enabled'] = True
c.data['harness']['model'] = 'roundtrip-model'
c.save()
c2 = Config(c.path)
check('round-trip: enabled и модель сохранились',
      c2.harness_enabled and c2.harness_model == 'roundtrip-model')

# 14. workdir: дефолт — cwd процесса; явное значение читается
import os  # noqa: E402

c = cfg_with({'token': 'x'})
check('workdir: дефолт — cwd процесса', c.harness_workdir == os.getcwd())
c = cfg_with({'harness': {'workdir': 'D:\\some\\dir'}})
check('workdir: явное значение читается',
      c.harness_workdir == 'D:\\some\\dir')
c = cfg_with({'harness': {'workdir': '   '}})
check('workdir: пробелы — дефолт', c.harness_workdir == os.getcwd())

# 15. Лимиты файла сессий: дефолты, явные значения, мусор, 0
c = cfg_with({'token': 'x'})
check('лимиты сессий: дефолты (10 МБ / 30 дней)',
      c.harness_session_max_mb == 10
      and c.harness_session_retention_days == 30)
c = cfg_with({'harness': {'session_max_mb': 0, 'session_retention_days': 0}})
check('лимиты сессий: 0 — лимиты выключены',
      c.harness_session_max_mb == 0 and c.harness_session_retention_days == 0)
c = cfg_with({'harness': {'session_max_mb': 'мусор',
                          'session_retention_days': None}})
check('лимиты сессий: мусор — дефолты',
      c.harness_session_max_mb == 10 and c.harness_session_retention_days == 30)
c = cfg_with({'harness': {'session_max_mb': -5}})
check('лимиты сессий: отрицательное — дефолт',
      c.harness_session_max_mb == 10)
c = cfg_with({'harness': {'session_max_mb': 2.5}})
check('лимиты сессий: дробное читается', c.harness_session_max_mb == 2.5)

# 16. Температура (п57): дефолт 0.5, валидные значения, мусор/вне
#     диапазона — дефолт свойства; при enabled=true мусор — отказ старта
c = cfg_with({'token': 'x'})
check('temperature: дефолт 0.5', c.harness_temperature == 0.5)
c = cfg_with({'harness': {'temperature': None}})
check('temperature: None — дефолт', c.harness_temperature == 0.5)
c = cfg_with({'harness': {'temperature': 1.75}})
check('temperature: валидное читается', c.harness_temperature == 1.75)
c = cfg_with({'harness': {'temperature': 0}})
check('temperature: 0 — валидно (детерминизм)',
      c.harness_temperature == 0)
c = cfg_with({'harness': {'temperature': 2}})
check('temperature: 2 — валидно (граница llama.cpp)',
      c.harness_temperature == 2)
c = cfg_with({'harness': {'temperature': 'abc'}})
check('temperature: мусор — дефолт свойства', c.harness_temperature == 0.5)
c = cfg_with({'harness': {'temperature': -0.1}})
check('temperature: ниже диапазона — дефолт свойства',
      c.harness_temperature == 0.5)
c = cfg_with({'harness': {'temperature': 2.5}})
check('temperature: выше диапазона — дефолт свойства',
      c.harness_temperature == 0.5)
c = cfg_with({'harness': {'temperature': True}})
check('temperature: bool — дефолт свойства', c.harness_temperature == 0.5)
err = harness_config_error({'enabled': True, 'model': 'm',
                            'temperature': 'abc'})
check('temperature: мусор — отказ старта',
      err is not None and 'temperature' in err)
err = harness_config_error({'enabled': True, 'model': 'm',
                            'temperature': 2.5})
check('temperature: вне диапазона — отказ старта', err is not None)
err = harness_config_error({'enabled': True, 'model': 'm',
                            'temperature': 0.5})
check('temperature: валидно — валидация молчит', err is None)
err = harness_config_error({'enabled': True, 'model': 'm'})
check('temperature: не задана — валидация молчит', err is None)
err = harness_config_error({'enabled': False, 'temperature': 'abc'})
check('temperature: выключено — валидация молчит (дефолты в силе)',
      err is None)

# 17. Уровень усилия размышлений (п111; п112 — max/xhigh): дефолт
#     None (не передавать); валидные слова low/medium/high/max/xhigh
#     (регистр/пробелы — нормализуются); мусор — None свойства; при
#     enabled=true мусор — отказ старта
c = cfg_with({'token': 'x'})
check('reasoning_effort: дефолт None (не передавать)',
      c.harness_reasoning_effort is None)
c = cfg_with({'harness': {'reasoning_effort': None}})
check('reasoning_effort: None — не передавать',
      c.harness_reasoning_effort is None)
c = cfg_with({'harness': {'reasoning_effort': 'high'}})
check('reasoning_effort: валидное слово читается',
      c.harness_reasoning_effort == 'high')
c = cfg_with({'harness': {'reasoning_effort': ' MEDIUM '}})
check('reasoning_effort: регистр/пробелы — нормализация',
      c.harness_reasoning_effort == 'medium')
c = cfg_with({'harness': {'reasoning_effort': 'max'}})
check('reasoning_effort: max читается (п112)',
      c.harness_reasoning_effort == 'max')
c = cfg_with({'harness': {'reasoning_effort': ' XHigh '}})
check('reasoning_effort: xhigh читается (п112)',
      c.harness_reasoning_effort == 'xhigh')
c = cfg_with({'harness': {'reasoning_effort': 'ultra'}})
check('reasoning_effort: неизвестное слово — None свойства',
      c.harness_reasoning_effort is None)
c = cfg_with({'harness': {'reasoning_effort': 2}})
check('reasoning_effort: число — None свойства',
      c.harness_reasoning_effort is None)
err = harness_config_error({'enabled': True, 'model': 'm',
                            'reasoning_effort': 'ultra'})
check('reasoning_effort: мусор — отказ старта',
      err is not None and 'reasoning_effort' in err)
err = harness_config_error({'enabled': True, 'model': 'm',
                            'reasoning_effort': 'low'})
check('reasoning_effort: валидно — валидация молчит', err is None)
err = harness_config_error({'enabled': True, 'model': 'm',
                            'reasoning_effort': 'max'})
check('reasoning_effort: max валиден (п112) — валидация молчит',
      err is None)
err = harness_config_error({'enabled': True, 'model': 'm',
                            'reasoning_effort': 'xhigh'})
check('reasoning_effort: xhigh валиден (п112) — валидация молчит',
      err is None)
err = harness_config_error({'enabled': True, 'model': 'm'})
check('reasoning_effort: не задан — валидация молчит', err is None)
err = harness_config_error({'enabled': False, 'reasoning_effort': 'ultra'})
check('reasoning_effort: выключено — валидация молчит (дефолты в силе)',
      err is None)

# Итог
print()
if FAILED:
    print(f'ПРОВАЛ: {len(FAILED)} из {TOTAL} проверок:')
    for n in FAILED:
        print(f'  - {n}')
    sys.exit(1)
print('ВСЕ ПРОВЕРКИ ЗЕЛЁНЫЕ')

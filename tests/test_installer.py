# -*- coding: utf-8 -*-
"""Юнит-тесты установщика (installer.py, п47 PROPOSALS.md).

Проверяет: целостность шаблона (набор полей == дефолтам Config,
плейсхолдеры), копирование в каталог конфига, неповторную запись
существующего конфига, dry-run; отказ uninstall при живом демоне
(стабы: ответ демона и auth-отказ — консервативный отказ), удаление
runtime-файлов (sidecar'ы SQLite, кэш MCP, models/), чистку __pycache__ без
касания .git и venv, подтверждение [y/N], пометку history.txt вне
каталога, идемпотентность, битый конфиг. Проба хранилища keyring
после установки (п103): сбой — отказ установки с подсказкой по ОС.
Сети нет, живой демон и реальный ~/.tg_cli не трогаются — всё во
временном каталоге.
"""
import builtins
import contextlib
import getpass as _getpass_mod
import io
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

# Герметичность секретов (п103 уровень 1): MemoryStore вместо keyring
# ОС — uninstall не вычистит настоящее хранилище (run_all.py ставит то же)
os.environ['TG_CLI_SECRETS_MEMORY'] = '1'

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import installer
from tg_cli import jsonc, security, secrets_store
from tg_cli.config import Config

# Детерминизм: интерактивная настройка установщика (sys.stdin.isatty)
# по умолчанию выключена — секция 2f включает её явно со скриптованным
# вводом
class _FakeStdin:
    def __init__(self, tty=False):
        self._tty = tty

    def isatty(self):
        return self._tty


sys.stdin = _FakeStdin(False)

TMP = Path(tempfile.gettempdir()) / 'tgcli_installer_test'
if TMP.exists():
    shutil.rmtree(TMP, ignore_errors=True)
security.create_private_dir(TMP)

ORIG_CALL = installer.agentd.client_call


def quiet(fn, *args, **kw):
    """Выполнить функцию с перехватом stdout: (rc, вывод)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*args, **kw)
    return rc, buf.getvalue()


def dead_call(cfg, op, params=None, **kw):
    """Стаб «демон мёртв»: явный отказ порта."""
    raise installer.agentd.SessionNotRunning('порт отказал')


# 1. Шаблон: все поля конфига с дефолтами + плейсхолдеры (секретных
#    полей в схеме нет — п106)
tpl_path = installer.REPO_DIR / installer.TEMPLATE_NAME
assert tpl_path.is_file(), f'{tpl_path} — шаблона нет в репозитории'
assert installer.TEMPLATE_NAME == 'config.template.jsonc', \
    installer.TEMPLATE_NAME
tpl_text = tpl_path.read_text(encoding='utf-8')
tpl = jsonc.loads(tpl_text)   # п122: шаблон — JSONC (комментарии)
assert isinstance(tpl, dict)
# п122 Д4: шаблон — с комментариями по ключам; комментарии
# однострочные, без ссылок на задачи/даты/файлы (решение владельца
# 2026-12-26)
assert '//' in tpl_text, 'шаблон без комментариев (п122 Д4)'
_comments = [c.strip() for c in tpl_text.splitlines()
             if c.strip().startswith('//')]
assert _comments, 'шаблон без комментариев'
_bad = [c for c in _comments
        if re.search(r'\bп\d+', c) or re.search(r'\d{4}-\d{2}-\d{2}', c)
        or re.search(r'\.(md|json|jsonc|jsonl|db|session)\b', c)]
assert not _bad, f'комментарии шаблона со ссылками на задачи/даты/файлы: {_bad}'
# У каждого ключа шаблона есть личный комментарий сверху
# (решение владельца 2026-12-26: без «парных» комментариев на
# первый ключ пары)
_uncommented = []
_tpl_lines = tpl_text.splitlines()
for _i, _ln in enumerate(_tpl_lines):
    if not re.match(r'^\s*"[^"]+"\s*:', _ln):
        continue
    _j = _i - 1
    while _j >= 0 and not _tpl_lines[_j].strip():
        _j -= 1
    if _j < 0 or not _tpl_lines[_j].strip().startswith('//'):
        _uncommented.append(_ln.strip())
assert not _uncommented, \
    f'ключи шаблона без комментария: {_uncommented}'
ref = Config(str(TMP / 'ref_нет_такого.json')).data  # дефолты конфига
assert set(tpl) == set(ref), f'расхождение полей: {set(tpl) ^ set(ref)}'
assert set(tpl['harness']) == set(ref['harness']), \
    f'расхождение harness: {set(tpl["harness"]) ^ set(ref["harness"])}'
# п106: секретных полей в шаблоне нет (значения — только keyring)
for field in ('token', 'user_api_id', 'user_api_hash', 'user_phone',
              'agent_auth'):
    assert field not in tpl, f'секретное поле в шаблоне: {field}'
for field in ('api_key', 'websearch_api_key'):
    assert field not in tpl['harness'], f'секретное поле: harness.{field}'
for key in ('base_url', 'model'):
    v = tpl['harness'][key]
    assert isinstance(v, str) and v.startswith('<') and v.endswith('>'), v
# дефолты кода сохранены (не плейсхолдеры)
assert tpl['agent_port'] == 8765
assert tpl['log_max_mb'] == 5 and tpl['log_backups'] == 3
assert tpl['harness']['enabled'] is False
# п134: ЗНАЧЕНИЯ шаблона == дефолтам кода (гейт сверял только
# множества полей — расхождение значений оставалось невидимым: шаблон
# нёс user_throttle 0/0 при дефолтах кода 3/10, п73.1). Harness:
# base_url/model — плейсхолдеры (проверка выше), остальные — дефолтам
_mismatch = [k for k in ref if k != 'harness' and tpl.get(k) != ref[k]]
assert not _mismatch, f'значения шаблона != дефолтам кода: {_mismatch}'
_hmis = [k for k in ref['harness'] if k not in ('base_url', 'model')
         and tpl['harness'].get(k) != ref['harness'][k]]
assert not _hmis, f'harness: значения != дефолтам: {_hmis}'
assert 'agent_interrupt_words' not in tpl  # п123: параметр удалён — стоп-слово константа кода
print('1. шаблон OK: все поля конфига, плейсхолдеры (base_url, model),'
      ' секретных полей нет (п106), дефолты сохранены')

# 2. install: копирование шаблона, неповторная запись, dry-run
cfg1 = TMP / 'cfg1'
rc, out = quiet(installer.do_install, cfg1, installer.REPO_DIR,
                dry_run=False)
assert rc == 0, out
assert 'keyring (проба хранилища): работает' in out, out
written_text = (cfg1 / 'config.jsonc').read_text(encoding='utf-8')
assert written_text == tpl_text, 'config.jsonc — не байт-в-байт шаблон'
written = jsonc.loads(written_text)
assert written == tpl, 'config.jsonc — не шаблон (данные)'
# повторный запуск — существующий конфиг НЕ перезаписан
(cfg1 / 'config.jsonc').write_text(json.dumps({'token': 'KEEP'}),
                                   encoding='utf-8')
rc, out = quiet(installer.do_install, cfg1, installer.REPO_DIR,
                dry_run=False)
assert rc == 0 and 'НЕ перезаписан' in out, out
kept = json.loads((cfg1 / 'config.jsonc').read_text(encoding='utf-8'))
assert kept['token'] == 'KEEP', kept
# dry-run — ничего не создано
dry1 = TMP / 'cfg_dry'
rc, out = quiet(installer.do_install, dry1, installer.REPO_DIR,
                dry_run=True)
assert (rc == 0 and not dry1.exists() and 'dry-run' in out
        and 'проба keyring пропущена' in out
        and 'настройка секретов пропущена' in out), out
print('2. install OK: копирование шаблона, чужой конфиг не перезаписан,'
      ' dry-run чист')

# 2b. п72 → п106: отчёт о плейсхолдерах — свежая установка (2 поля
#     шаблона: base_url, model) и заполненный конфиг (отчёта нет)
ph_dir = TMP / 'cfg_ph'
rc, out = quiet(installer.do_install, ph_dir, installer.REPO_DIR,
                dry_run=False)
assert rc == 0, out
assert 'плейсхолдеры в конфиге' in out, out
for field in ('harness.base_url', 'harness.model'):
    assert field in out, out
full_dir = TMP / 'cfg_full'
full_dir.mkdir()
(full_dir / 'config.jsonc').write_text(json.dumps(
    {'harness': {'enabled': True, 'base_url': 'http://x/v1',
                 'model': 'm'}},
    ensure_ascii=False), encoding='utf-8')
rc, out = quiet(installer.do_install, full_dir, installer.REPO_DIR,
                dry_run=False)
assert rc == 0, out
assert 'плейсхолдеры в конфиге' not in out, out
print('2b. п72 OK: отчёт о плейсхолдерах (шаблон — base_url, model;'
      ' заполненный конфиг — отчёта нет)')

# 2c. п103 уровень 1: keyring обязателен — при отсутствии установщик
#     ставит зависимости сам (стабы: check_keyring/install_dependencies);
#     сбой установки — отказ с ручной подсказкой
orig_check_keyring = installer.check_keyring
orig_install_deps = installer.install_dependencies
kr_calls = {'n': 0}


def fake_check_keyring():
    kr_calls['n'] += 1
    # 1-й вызов — не установлен; после установки (n>=2) — установлен
    return ((False, 'не установлен') if kr_calls['n'] == 1
            else (True, 'установлен'))


dep_calls = []


def fake_install_ok():
    dep_calls.append(1)
    return True, 'установлены (стаб)'


kr_dir = TMP / 'cfg_no_keyring'
installer.check_keyring = fake_check_keyring
installer.install_dependencies = fake_install_ok
try:
    rc, out = quiet(installer.do_install, kr_dir, installer.REPO_DIR,
                    dry_run=False)
    assert rc == 0, out
    assert dep_calls, 'зависимости не ставились!'
    assert 'ставлю обязательные зависимости' in out, out
    assert kr_dir.is_dir(), 'конфиг должен быть создан после установки'
finally:
    installer.check_keyring = orig_check_keyring
    installer.install_dependencies = orig_install_deps
print('2c. п103 OK: keyring отсутствует — установщик ставит сам')

# 2c2. сбой установки зависимостей — отказ с ручной подсказкой
kr_calls['n'] = 0
installer.check_keyring = fake_check_keyring
installer.install_dependencies = lambda: (False, 'нет сети')
try:
    kr_dir2 = TMP / 'cfg_no_keyring2'
    rc, out = quiet(installer.do_install, kr_dir2, installer.REPO_DIR,
                    dry_run=False)
    assert rc == 1, out
    assert 'нет сети' in out and 'pip install keyring' in out, out
    assert not kr_dir2.exists(), 'каталог создан вопреки отказу!'
finally:
    installer.check_keyring = orig_check_keyring
    installer.install_dependencies = orig_install_deps
print('2c2. п103 OK: сбой установки зависимостей — установка отклонена')

# 2d. п103 (запрос владельца 2026-12-23): функциональная проба
#     хранилища после установки — сбой отклоняет установку с
#     понятным текстом (стаб: check_keyring_store → (False, ...))
orig_probe = installer.check_keyring_store
installer.check_keyring_store = lambda: (False, 'синтетический сбой')
try:
    pr_dir = TMP / 'cfg_probe_fail'
    rc, out = quiet(installer.do_install, pr_dir, installer.REPO_DIR,
                    dry_run=False)
    assert rc == 1, out
    assert 'синтетический сбой' in out and 'keyring' in out, out
    assert 'далее:' not in out, out   # до инструкций не доходим
finally:
    installer.check_keyring_store = orig_probe
print('2d. п103 OK: проба хранилища — сбой отклоняет установку')

# 2e. подсказка исправления: диагностика + блок по текущей ОС
hint = installer._keyring_fix_hint(RuntimeError('тест'))
assert 'python -m keyring --list-backends' in hint, hint
if sys.platform == 'win32':
    assert 'Credential Manager' in hint, hint
elif sys.platform == 'darwin':
    assert 'Keychain' in hint, hint
else:
    assert 'SecretService' in hint, hint
print('2e. п103 OK: подсказка исправления по ОС + диагностика')

# 2f. п103 (решение владельца 2026-12-23): интерактивная настройка
#     секретов при свежей установке — описание → режим (bot/user/
#     bot+user) → пошаговый ввод в keyring (скриптованный ввод/
#     getpass; хук MemoryStore; сброс кеша хранилища на прогон)
_orig_input = builtins.input
_orig_getpass = _getpass_mod.getpass


class _Scripted:
    """Скриптованный input/getpass: prompt печатается (как у настоящих),
    ответ — из очереди, пусто — '' (пропуск)."""

    def __init__(self, answers):
        self._q = list(answers)

    def __call__(self, prompt=''):
        print(prompt, end='')
        return self._q.pop(0) if self._q else ''


def _run_setup(tty, inputs, gets, cfg_name, no_auth=False):
    secrets_store._store = None    # новый MemoryStore на прогон
    sys.stdin = _FakeStdin(tty)
    builtins.input = _Scripted(inputs)
    _getpass_mod.getpass = _Scripted(gets)
    try:
        return quiet(installer.do_install, TMP / cfg_name,
                     installer.REPO_DIR, dry_run=False, no_auth=no_auth)
    finally:
        builtins.input = _orig_input
        _getpass_mod.getpass = _orig_getpass
        sys.stdin = _FakeStdin(False)


# Режим bot+user: харнес пропущен ('n'), полный ввод (токен, api_id,
# api_hash); аутентификация не трогает (no_auth — проверяется в 2g)
rc, out = _run_setup(True, ['3', 'n', '12345'],
                     ['token-123:abc', 'hash-32'], 'cfg_setup_both',
                     no_auth=True)
assert rc == 0, out
assert 'Как хранятся секреты' in out, out
assert 'Режим?' in out, out
assert 'Режим: bot+user' in out, out
st = secrets_store.default_store()
assert st.get('token') == 'token-123:abc', out
assert st.get('user_api_id') == '12345', out
assert st.get('user_api_hash') == 'hash-32', out
saved = jsonc.loads((TMP / 'cfg_setup_both' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert saved['backend'] == 'bot' and saved['user_login_enabled'] is True, saved
# п106: секретных полей в конфиге нет вовсе (значения — keyring)
assert 'token' not in saved and 'user_api_hash' not in saved, saved

# Режим bot: харнес пропущен ('n'), токен пропущен (Enter): не задан,
# user-клиент выкл
rc, out = _run_setup(True, ['1', 'n'], [''], 'cfg_setup_bot_skip',
                     no_auth=True)
assert rc == 0, out
assert 'пропущено: токен не задан' in out, out
st2 = secrets_store.default_store()
assert st2.get('token') is None, out
saved = jsonc.loads((TMP / 'cfg_setup_bot_skip' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert saved['backend'] == 'bot' and saved['user_login_enabled'] is False, saved

# Режим user: примечание про поллинг; битый api_id — повторный вопрос;
# только api_id (api_hash пропущен)
rc, out = _run_setup(True, ['2', 'abc', '777'],
                     ['tok-user', ''], 'cfg_setup_user', no_auth=True)
assert rc == 0, out
assert 'поллинг демона — Bot API' in out, out
assert 'должен быть целым числом' in out, out
st3 = secrets_store.default_store()
assert st3.get('user_api_id') == '777', out
assert st3.get('user_api_hash') is None, out
saved = jsonc.loads((TMP / 'cfg_setup_user' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert saved['backend'] == 'user' and saved['user_login_enabled'] is True, saved

# Без терминала — настройка пропущена (подсказка команд)
rc, out = quiet(installer.do_install, TMP / 'cfg_setup_notty',
                installer.REPO_DIR, dry_run=False)
assert rc == 0 and 'настройка секретов пропущена' in out, out

# stdin «звонит» терминалом, но input сразу EOF (пайп/служба/NUL):
# настройка пропускается без падения, конфиг создан
class _TTYNoInput:
    def isatty(self):
        return True


def _eof_input(prompt=''):
    raise EOFError


sys.stdin = _TTYNoInput()
builtins.input = _eof_input
try:
    rc, out = quiet(installer.do_install, TMP / 'cfg_setup_eof',
                    installer.REPO_DIR, dry_run=False)
finally:
    sys.stdin = _FakeStdin(False)
    builtins.input = _orig_input
assert rc == 0, out
assert 'настройка секретов пропущена' in out, out
assert (TMP / 'cfg_setup_eof' / 'config.jsonc').is_file()

print('2f. п103 OK: интерактивная настройка — описание/режим/шаги,'
      ' пропуски, без терминала — пропуск')

# 2g. п103 (решение владельца 2026-12-23): первичная аутентификация
#     после ввода секретов — вопрос [Y/n] (Enter — да), «да» —
#     существующий функционал по режиму (стаб: _run_cli_command);
#     --no-auth — вопрос не задаётся; мусор — повторный вопрос;
#     EOF на вопросе — аккуратный пропуск
auth_calls = []


class _NoApiCtx:
    """Контекст без подключённого клиента (user login не выполнялся
    или не удался) — для стабов секции 2g."""

    _api = None


def _stub_run_cli(cfg_path, argv):
    auth_calls.append(list(argv))
    print(f'    [стаб] tg-cli {" ".join(argv)}')
    return _NoApiCtx()


class _ScriptedEOF:
    """Скриптованный input: из очереди; очередь пуста — EOFError
    (ввод недоступен)."""

    def __init__(self, answers):
        self._q = list(answers)

    def __call__(self, prompt=''):
        print(prompt, end='')
        if self._q:
            return self._q.pop(0)
        raise EOFError


orig_run_cli = installer._run_cli_command
installer._run_cli_command = _stub_run_cli


def _run_auth_setup(inputs, gets, cfg_name, no_auth=False, eof=False):
    secrets_store._store = None    # новый MemoryStore на прогон
    sys.stdin = _FakeStdin(True)
    builtins.input = _ScriptedEOF(inputs) if eof else _Scripted(inputs)
    _getpass_mod.getpass = _Scripted(gets)
    try:
        return quiet(installer.do_install, TMP / cfg_name,
                     installer.REPO_DIR, dry_run=False, no_auth=no_auth)
    finally:
        builtins.input = _orig_input
        _getpass_mod.getpass = _orig_getpass
        sys.stdin = _FakeStdin(False)


# Режим bot: харнес пропущен ('n'), auth Enter (да): вызван login
del auth_calls[:]
rc, out = _run_auth_setup(['1', 'n', ''], ['tok-bot'], 'cfg_auth_bot')
assert rc == 0, out
assert auth_calls == [['login']], out
assert 'Первичная аутентификация' in out and 'Провести' in out, out
assert '[стаб] tg-cli login' in out, out

# Режим user, «n»: ничего не вызвано, пометка пропуска
del auth_calls[:]
rc, out = _run_auth_setup(['2', '777', 'n'],
                          ['tok-user', 'hash-user'], 'cfg_auth_skip')
assert rc == 0, out
assert auth_calls == [], out
assert 'пропущено: потом login / user login' in out, out

# Режим bot+user: харнес пропущен ('n'), auth «yes»: сначала login,
# потом user login
del auth_calls[:]
rc, out = _run_auth_setup(['3', 'n', '888', 'yes'],
                          ['tok-both', 'hash-both'], 'cfg_auth_both')
assert rc == 0, out
assert auth_calls == [['login'], ['user', 'login']], out

# Мусор на auth-вопрос — повторный вопрос, затем «y»
del auth_calls[:]
rc, out = _run_auth_setup(['1', 'n', 'мб', 'y'], [''],
                          'cfg_auth_retry')
assert rc == 0, out
assert 'Введи y или n' in out, out
assert auth_calls == [['login']], out

# --no-auth: auth-вопрос не задаётся, пометка пропуска
del auth_calls[:]
rc, out = _run_auth_setup(['1', 'n'], ['tok-noauth'], 'cfg_auth_no',
                          no_auth=True)
assert rc == 0, out
assert auth_calls == [], out
assert '--no-auth' in out and 'Первичная аутентификация' not in out, out

# EOF на auth-вопрос (ввод недоступен): аккуратный пропуск, rc=0
del auth_calls[:]
rc, out = _run_auth_setup(['1', 'n'], [''], 'cfg_auth_eof', eof=True)
assert rc == 0, out
assert auth_calls == [], out
assert 'аутентификация пропущена' in out, out

installer._run_cli_command = orig_run_cli
print('2g. п103 OK: первичная аутентификация — вопрос [Y/n], вызов'
      ' существующего функционала по режиму, --no-auth/EOF — пропуск')

# 2h. п103 (решение владельца 2026-12-23): ID владельца после успешного
#     user login — из клиента сессии (стаб ctx._api), вопрос [Y/n]:
#     «да» — owner_id в конфиге (п107: если не задан); «нет»/EOF —
#     подсказка (где конфиг и как записать ID вручную); логин не
#     удался — пометка
class _FakeApi:
    def __init__(self, me=None):
        self._me = me
        self.closed = False

    def get_me_quiet(self):
        return self._me

    def close(self):
        self.closed = True


class _FakeCtx:
    def __init__(self, api):
        self._api = api


ME_OK = {'id': 473734258, 'first_name': 'Тест', 'username': 'test'}
admin_calls = []
admin_apis = []


def _stub_run_cli_admin(cfg_path, argv):
    admin_calls.append(list(argv))
    api = _FakeApi(dict(ME_OK))
    admin_apis.append(api)
    print(f'    [стаб] tg-cli {" ".join(argv)}')
    return _FakeCtx(api)


def _run_admin_setup(inputs, gets, cfg_name, eof=False):
    secrets_store._store = None    # новый MemoryStore на прогон
    sys.stdin = _FakeStdin(True)
    builtins.input = _ScriptedEOF(inputs) if eof else _Scripted(inputs)
    _getpass_mod.getpass = _Scripted(gets)
    try:
        return quiet(installer.do_install, TMP / cfg_name,
                     installer.REPO_DIR, dry_run=False)
    finally:
        builtins.input = _orig_input
        _getpass_mod.getpass = _orig_getpass
        sys.stdin = _FakeStdin(False)


orig_run_cli_2h = installer._run_cli_command
installer._run_cli_command = _stub_run_cli_admin

# Режим user, auth «y», вопрос владельца Enter (да): ID в owner_id,
# клиент сессии закрыт
del admin_calls[:], admin_apis[:]
rc, out = _run_admin_setup(['2', '777', 'y', ''],
                           ['tok-a', 'hash-a'], 'cfg_admin_yes')
assert rc == 0, out
assert admin_calls == [['user', 'login']], out
assert admin_apis[-1].closed is True, 'клиент сессии не закрыт!'
assert 'Твой ID: 473734258' in out, out
assert 'добавлен в owner_id' in out, out
saved = jsonc.loads((TMP / 'cfg_admin_yes' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert saved['owner_id'] == '473734258', saved

# «Нет» — подсказка: конфиг и как записать ID вручную; owner_id не тронут
del admin_calls[:], admin_apis[:]
rc, out = _run_admin_setup(['2', '777', 'y', 'n'],
                           ['tok-b', 'hash-b'], 'cfg_admin_no')
assert rc == 0, out
assert 'Подсказка: конфиг' in out and '"owner_id"' in out, out
assert '473734258' in out and 'agent stop' in out, out
saved = jsonc.loads((TMP / 'cfg_admin_no' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert not saved.get('owner_id'), saved

# Логин не удался (ctx._api — None): пометка, вопроса о внесении нет
installer._run_cli_command = lambda cfg_path, argv: _FakeCtx(None)
rc, out = _run_admin_setup(['2', '777', 'y'], ['tok-c', 'hash-c'],
                           'cfg_admin_fail')
assert rc == 0, out
assert 'ID владельца не получен' in out, out
assert 'Внести в конфиг владельцем' not in out, out

# В сессии нет ID (me без id) — та же пометка
installer._run_cli_command = (
    lambda cfg_path, argv: _FakeCtx(_FakeApi({'first_name': 'X'})))
rc, out = _run_admin_setup(['2', '777', 'y'], ['tok-d', 'hash-d'],
                           'cfg_admin_noid')
assert rc == 0, out
assert 'ID владельца не получен' in out, out

installer._run_cli_command = _stub_run_cli_admin

# EOF на вопросе владельца — подсказка (ID известен — записать вручную),
# owner_id не тронут
del admin_calls[:], admin_apis[:]
rc, out = _run_admin_setup(['2', '777', 'y'], ['tok-e', 'hash-e'],
                           'cfg_admin_eof', eof=True)
assert rc == 0, out
assert 'ID в конфиг не внесён' in out and 'Подсказка: конфиг' in out, out
saved = jsonc.loads((TMP / 'cfg_admin_eof' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert not saved.get('owner_id'), saved

# Чужой ID уже задан — без изменений (консервативно, п107); прямой вызов
d = TMP / 'cfg_admin_append'
d.mkdir()
p = d / 'config.json'
p.write_text(json.dumps({'owner_id': '111'}), encoding='utf-8')
sys.stdin = _FakeStdin(True)
builtins.input = _Scripted([''])
try:
    rc, out = quiet(installer._offer_owner_id, p,
                    _FakeCtx(_FakeApi(dict(ME_OK))))
finally:
    builtins.input = _orig_input
    sys.stdin = _FakeStdin(False)
assert 'уже задан (111)' in out and 'без изменений' in out, out
saved = json.loads(p.read_text(encoding='utf-8'))
assert saved['owner_id'] == '111', saved

# Дубликат: ID уже в owner_id — без изменений, пометка
p.write_text(json.dumps({'owner_id': '473734258'}),
             encoding='utf-8')
builtins.input = _Scripted([''])
try:
    rc, out = quiet(installer._offer_owner_id, p,
                    _FakeCtx(_FakeApi(dict(ME_OK))))
finally:
    builtins.input = _orig_input
    sys.stdin = _FakeStdin(False)
assert 'уже в owner_id' in out, out
saved = json.loads(p.read_text(encoding='utf-8'))
assert saved['owner_id'] == '473734258', saved

installer._run_cli_command = orig_run_cli_2h
print('2h. п103 OK: ID владельца — из сессии, вопрос [Y/n], запись в'
      ' owner_id, подсказка при «нет»/EOF, пометка при сбое логина')

# 2i. п127 (решение владельца 2026-12-26): ID владельца в bot-режиме —
#     видимый prompt (из сессии взять нечего: бот-токен знает только
#     бота); Enter — пропуск; не-число — повторный вопрос; «нет»/EOF —
#     подсказка; остатки вставки терминала очищаются (sanitize_secret,
#     п125). Хвост вопроса общий с user-режимом (_ask_write_owner_id)
bot_calls = []


def _stub_run_cli_bot(cfg_path, argv):
    bot_calls.append(list(argv))
    print(f'    [стаб] tg-cli {" ".join(argv)}')
    return _NoApiCtx()


def _run_bot_setup(inputs, gets, cfg_name, eof=False):
    secrets_store._store = None    # новый MemoryStore на прогон
    sys.stdin = _FakeStdin(True)
    builtins.input = _ScriptedEOF(inputs) if eof else _Scripted(inputs)
    _getpass_mod.getpass = _Scripted(gets)
    orig = installer._run_cli_command
    installer._run_cli_command = _stub_run_cli_bot
    try:
        return quiet(installer.do_install, TMP / cfg_name,
                     installer.REPO_DIR, dry_run=False)
    finally:
        installer._run_cli_command = orig
        builtins.input = _orig_input
        _getpass_mod.getpass = _orig_getpass
        sys.stdin = _FakeStdin(False)


# bot-режим: харнес пропущен ('n'), auth «y», ID введён, «да»: login
# вызван, owner_id записан
del bot_calls[:]
rc, out = _run_bot_setup(['1', 'n', 'y', '473734258', 'y'],
                         ['tok-bot-1'], 'cfg_bot_owner_yes')
assert rc == 0, out
assert bot_calls == [['login']], out
assert 'Твой числовой ID Telegram' in out, out
assert 'Твой ID: 473734258' in out, out
assert 'добавлен в owner_id' in out, out
saved = jsonc.loads((TMP / 'cfg_bot_owner_yes' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert saved['owner_id'] == '473734258', saved

# bot-режим: харнес пропущен, ID пропущен (Enter): подсказка,
# owner_id не задан
del bot_calls[:]
rc, out = _run_bot_setup(['1', 'n', 'y', ''], ['tok-bot-2'],
                         'cfg_bot_owner_skip')
assert rc == 0, out
assert bot_calls == [['login']], out
assert 'пропущено: owner_id не задан' in out, out
saved = jsonc.loads((TMP / 'cfg_bot_owner_skip' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert not saved.get('owner_id'), saved

# bot-режим: харнес пропущен, ID не-число — повторный вопрос, затем
# число и «да»
del bot_calls[:]
rc, out = _run_bot_setup(['1', 'n', 'y', 'abc', '473734258', 'y'],
                         ['tok-bot-3'], 'cfg_bot_owner_retry')
assert rc == 0, out
assert 'ID должен быть числом' in out, out
saved = jsonc.loads((TMP / 'cfg_bot_owner_retry' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert saved['owner_id'] == '473734258', saved

# bot-режим: харнес пропущен, ID введён, «нет»: подсказка (где конфиг /
# как вручную), owner_id не тронут
del bot_calls[:]
rc, out = _run_bot_setup(['1', 'n', 'y', '473734258', 'n'],
                         ['tok-bot-4'], 'cfg_bot_owner_no')
assert rc == 0, out
assert 'Подсказка: конфиг' in out and '"owner_id"' in out, out
assert '473734258' in out, out
saved = jsonc.loads((TMP / 'cfg_bot_owner_no' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert not saved.get('owner_id'), saved

# bot-режим: харнес пропущен, EOF на вводе ID: аккуратный пропуск,
# owner_id не тронут
del bot_calls[:]
rc, out = _run_bot_setup(['1', 'n', 'y'], ['tok-bot-5'],
                         'cfg_bot_owner_eof', eof=True)
assert rc == 0, out
assert 'ID владельца не введён' in out, out
saved = jsonc.loads((TMP / 'cfg_bot_owner_eof' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert not saved.get('owner_id'), saved

# bot-режим: харнес пропущен, ID с остатками вставки терминала
# (bracketed paste) — очищается (sanitize_secret, п125), в owner_id
# попадает чистое число
del bot_calls[:]
paste_id = '\x1b[200~473734258\x1b[201~'
rc, out = _run_bot_setup(['1', 'n', 'y', paste_id, 'y'],
                         ['tok-bot-6'], 'cfg_bot_owner_paste')
assert rc == 0, out
assert 'Твой ID: 473734258' in out, out
saved = jsonc.loads((TMP / 'cfg_bot_owner_paste' / 'config.jsonc')
                    .read_text(encoding='utf-8'))
assert saved['owner_id'] == '473734258', saved

print('2i. п127 OK: ID владельца в bot-режиме — видимый prompt, запись'
      ' в owner_id, повтор при не-числе, пропуск/подсказка, очистка'
      ' остатков вставки')

# 2j. п130: подсказка «далее» — п126 (owner_id в конфиге достаточно
#     для запуска демона) и п127 (ID спрашивают при установке): ID
#     внесён — в подсказке нет --allow; ID пропущен — --allow ID +
#     подсказка про owner_id; существующий конфиг с agent_allow
#     (без owner_id) — подсказка без --allow
del bot_calls[:]
rc, out = _run_bot_setup(['1', 'n', 'y', '473734258', 'y'],
                         ['tok-bot-7'], 'cfg_hint_owner')
assert rc == 0, out
line = next(ln for ln in out.splitlines()
            if 'agent serve --detach' in ln)
assert '--allow' not in line, out

del bot_calls[:]
rc, out = _run_bot_setup(['1', 'n', 'y', ''], ['tok-bot-8'],
                         'cfg_hint_skip')
assert rc == 0, out
line = next(ln for ln in out.splitlines()
            if 'agent serve --detach' in ln)
assert '--allow ID' in line and 'owner_id' in line, out

# существующий конфиг с agent_allow — белый список задан: без --allow
al_dir = TMP / 'cfg_hint_allow'
al_dir.mkdir()
(al_dir / 'config.jsonc').write_text(
    '{\n  "agent_allow": ["42"]\n}\n', encoding='utf-8')
rc, out = quiet(installer.do_install, al_dir, installer.REPO_DIR,
                dry_run=False)
assert rc == 0, out
line = next(ln for ln in out.splitlines()
            if 'agent serve --detach' in ln)
assert '--allow' not in line, out

print('2j. п130 OK: подсказка «далее» — ID внесён/agent_allow — '
      'простая команда; ID пропущен — --allow ID + подсказка про '
      'owner_id')

# 2k. п132: предложение харнеса в режимах с бот-бэкендом — «Включить
#     харнес? [Y/n]» (Enter — да); «да» — base_url/model/контекст
#     админа (Enter — дефолты кода; модель без ввода — плейсхолдер
#     шаблона остаётся); запись в секцию harness (комментарии JSONC
#     целы); «нет»/user-режим — без изменений; не-число/мусор —
#     повторный вопрос; EOF — аккуратный пропуск. Подсказка «далее»
#     следует актуальным плейсхолдерам (пересчёт после шага харнеса)


def _harness_saved(cfg_name):
    return jsonc.loads((TMP / cfg_name / 'config.jsonc')
                       .read_text(encoding='utf-8'))


# bot, «да» + параметры: запись в конфиг, комментарии целы,
# подсказка «далее» — без плейсхолдеров (заполнены)
rc, out = _run_setup(True, ['1', 'y', 'http://127.0.0.1:47831/v1',
                            'qwen3-coder', '64000'],
                     [''], 'cfg_harness_params', no_auth=True)
assert rc == 0, out
assert 'Харнес включён' in out, out
saved = _harness_saved('cfg_harness_params')
h = saved['harness']
assert h['enabled'] is True and saved['backend'] == 'bot', saved
assert h['base_url'] == 'http://127.0.0.1:47831/v1', h
assert h['model'] == 'qwen3-coder', h
assert h['context_tokens_admin'] == 64000, h
text = (TMP / 'cfg_harness_params' / 'config.jsonc').read_text(
    encoding='utf-8')
assert '// окно контекста сессии админа' in text, 'комментарии целы'
lines = [ln for ln in out.splitlines() if ln.startswith('    1.')]
assert lines and 'токен бота' in lines[0], out       # плейсхолдеров нет
assert 'заполни плейсхолдеры' not in out, out

# bot, «да» + всё Enter: дефолты кода; модель — плейсхолдер остался;
# пометка «демон не стартует»; подсказка — только harness.model
rc, out = _run_setup(True, ['1', 'y', '', '', ''], [''],
                     'cfg_harness_defaults', no_auth=True)
assert rc == 0, out
saved = _harness_saved('cfg_harness_defaults')
h = saved['harness']
assert h['enabled'] is True, h
assert h['base_url'] == 'http://localhost/v1', h        # дефолт кода
assert h['model'] == '<имя модели>', h                  # плейсхолдер
assert h['context_tokens_admin'] == 32000, h            # дефолт кода
assert 'демон не стартует' in out, out
line = next(ln for ln in out.splitlines()
            if ln.startswith('    1. заполни плейсхолдеры'))
assert 'harness.model' in line and 'harness.base_url' not in line, out

# bot, «нет»: конфиг не тронут (enabled false, плейсхолдер на месте)
rc, out = _run_setup(True, ['1', 'n'], [''], 'cfg_harness_no',
                     no_auth=True)
assert rc == 0, out
assert 'харнес выключен' in out, out
saved = _harness_saved('cfg_harness_no')
h = saved['harness']
assert h['enabled'] is False and h['base_url'] == '<LLM API URL>', h

# bot+user: предложение есть, параметры записаны; секреты в keyring
rc, out = _run_setup(True, ['3', 'y', 'http://x/v1', 'm1', '8000',
                            '12345'],
                     ['tok-both-h', 'hash-both-h'], 'cfg_harness_both',
                     no_auth=True)
assert rc == 0, out
saved = _harness_saved('cfg_harness_both')
assert saved['backend'] == 'bot' and saved['user_login_enabled'] is True
h = saved['harness']
assert h['enabled'] is True and h['base_url'] == 'http://x/v1', h
assert h['model'] == 'm1' and h['context_tokens_admin'] == 8000, h
assert secrets_store.default_store().get('user_api_id') == '12345'

# user-режим: предложения нет, конфиг не тронут
rc, out = _run_setup(True, ['2', '777'], ['tok-u-h', ''],
                     'cfg_harness_user', no_auth=True)
assert rc == 0, out
assert 'Включить харнес' not in out, out
assert _harness_saved('cfg_harness_user')['harness']['enabled'] is False

# контекст: не-число — повторный вопрос, затем число
rc, out = _run_setup(True, ['1', 'y', '', '', 'abc', '1234'], [''],
                     'cfg_harness_ctx_retry', no_auth=True)
assert rc == 0, out
assert 'целым положительным числом' in out, out
assert _harness_saved('cfg_harness_ctx_retry')['harness'][
    'context_tokens_admin'] == 1234

# вопрос «включить»: мусор — повторный вопрос, затем «нет»
rc, out = _run_setup(True, ['1', 'мб', 'n'], [''],
                     'cfg_harness_yn_retry', no_auth=True)
assert rc == 0, out
assert 'Введи y или n' in out, out
assert _harness_saved('cfg_harness_yn_retry')['harness']['enabled'] is False

# EOF на вопросе харнеса: аккуратный пропуск, rc=0, enabled false
rc, out = _run_bot_setup(['1'], ['tok-h-eof'], 'cfg_harness_eof',
                         eof=True)
assert rc == 0, out
assert 'харнес не включён' in out, out
assert _harness_saved('cfg_harness_eof')['harness']['enabled'] is False

print('2k. п132 OK: харнес в bot/bot+user — параметры в секцию harness'
      ' (комментарии целы), Enter — дефолты/плейсхолдер, «нет»/user —'
      ' без изменений, повторы/EOF — аккуратны, подсказка — по'
      ' актуальным плейсхолдерам')

# 3. uninstall: живой демон — отказ (стабы: ответ и auth-отказ)
u_dir = TMP / 'cfg_alive'
u_dir.mkdir()
(u_dir / 'config.json').write_text('{}', encoding='utf-8')
(u_dir / 'client.log').write_text('x', encoding='utf-8')
fake_repo = TMP / 'repo_fake'
fake_repo.mkdir()
(fake_repo / 'main.py').write_text('# репо', encoding='utf-8')
(fake_repo / 'tg_cli' / '__pycache__').mkdir(parents=True)
(fake_repo / 'tg_cli' / '__pycache__' / 'x.pyc').write_bytes(b'\x00')

installer.agentd.client_call = \
    lambda cfg, op, params=None, **kw: {'ok': True, 'pid': 999}
try:
    rc, out = quiet(installer.do_uninstall, u_dir, fake_repo,
                    yes=True, dry_run=False)
    assert rc == 1 and 'жив' in out, out
    assert (u_dir / 'client.log').is_file(), 'файлы удалены вопреки отказу!'

    def bad_auth(cfg, op, params=None, **kw):
        raise installer.CommandError('неверный auth-токен')

    installer.agentd.client_call = bad_auth
    rc, out = quiet(installer.do_uninstall, u_dir, fake_repo,
                    yes=True, dry_run=False)
    assert rc == 1, out
    assert (u_dir / 'client.log').is_file()
finally:
    installer.agentd.client_call = ORIG_CALL
print('3. uninstall OK: отказ при живом демоне (ответ и auth-отказ —'
      ' консервативно)')

# 4. uninstall: демон не мешает — удаление runtime и __pycache__
u_dir2 = TMP / 'cfg_rm'
u_dir2.mkdir()
for name in ('config.jsonc', 'config.json', 'journal.log',
             'journal.log.1', 'client.log', 'client.log.1',
             'harness.session', 'harness.session-wal',
             'chat_history.db', 'chat_history.db-wal',
             'chat_history.db-shm', 'mcp-config.jsonc', 'harness.mcp.json',
             'harness.usage.json', 'history.txt', 'schedule.json',
             'user.session', 'agentd.offset.json', 'config.jsonc.tmp',
             'config.json.tmp'):
    (u_dir2 / name).write_text('x', encoding='utf-8')
(u_dir2 / 'file_snapshots').mkdir()
(u_dir2 / 'file_snapshots' / 'a.bin').write_bytes(b'123')
(u_dir2 / 'models').mkdir()
(u_dir2 / 'models' / 'voice.onnx').write_bytes(b'456')
repo2 = TMP / 'repo_fake2'
repo2.mkdir()
(repo2 / 'main.py').write_text('# репо', encoding='utf-8')
(repo2 / 'tg_cli' / '__pycache__').mkdir(parents=True)
(repo2 / 'tg_cli' / '__pycache__' / 'y.pyc').write_bytes(b'\x00')
(repo2 / '.git').mkdir()
(repo2 / '.git' / 'HEAD').write_text('ref', encoding='utf-8')
(repo2 / '.venv').mkdir()
(repo2 / '.venv' / '__pycache__').mkdir()

installer.agentd.client_call = dead_call
try:
    rc, out = quiet(installer.do_uninstall, u_dir2, repo2,
                    yes=True, dry_run=False)
finally:
    installer.agentd.client_call = ORIG_CALL
assert rc == 0, out
assert not u_dir2.exists(), 'каталог конфига должен быть пуст и удалён'
assert 'keyring' in out, out   # п103: purge записей keyring при uninstall
assert (repo2 / 'main.py').is_file(), 'репозиторий тронут!'
assert not (repo2 / 'tg_cli' / '__pycache__').exists()
assert (repo2 / '.git' / 'HEAD').is_file(), '.git тронут!'
assert (repo2 / '.venv' / '__pycache__').is_dir(), 'venv тронут!'
print("4. uninstall OK: runtime удалён (sidecar'ы, история чатов, кэш MCP,"
      " models), __pycache__ подчищен, .git и venv не тронуты")

# 5. Подтверждение, dry-run, пометка history вне каталога, идемпотентность
orig_hist = security.DEFAULT_HISTORY
fake_hist = TMP / 'fake_home' / 'history.txt'
fake_hist.parent.mkdir(parents=True)
fake_hist.write_text('hist', encoding='utf-8')
installer.security.DEFAULT_HISTORY = fake_hist

c_dir = TMP / 'cfg_confirm'
c_dir.mkdir()
(c_dir / 'config.json').write_text('{}', encoding='utf-8')
repo3 = TMP / 'repo_fake3'
repo3.mkdir()
orig_input = builtins.input

installer.agentd.client_call = dead_call
try:
    # dry-run — план только, ничего не удалено
    rc, out = quiet(installer.do_uninstall, c_dir, repo3,
                    yes=False, dry_run=True)
    assert rc == 0 and (c_dir / 'config.json').is_file() and 'dry-run' in out
    # отказ при подтверждении (n) — ничего не удалено
    builtins.input = lambda prompt='': 'n'
    rc, out = quiet(installer.do_uninstall, c_dir, repo3,
                    yes=False, dry_run=False)
    assert rc == 0 and (c_dir / 'config.json').is_file() and 'отменено' in out
    # подтверждение (y) — удалено; история вне каталога — пометка
    builtins.input = lambda prompt='': 'y'
    rc, out = quiet(installer.do_uninstall, c_dir, repo3,
                    yes=False, dry_run=False)
    assert rc == 0 and not c_dir.exists()
    assert 'не удалена' in out and fake_hist.is_file()
    # идемпотентность: каталога нет — второй прогон чист
    rc, out = quiet(installer.do_uninstall, c_dir, repo3,
                    yes=True, dry_run=False)
    assert rc == 0 and 'удалять нечего' in out
finally:
    installer.agentd.client_call = ORIG_CALL
    builtins.input = orig_input
    installer.security.DEFAULT_HISTORY = orig_hist
print('5. uninstall OK: подтверждение (n/y), dry-run, пометка history'
      ' вне каталога, идемпотентность')

# 6. Битый конфиг: Config терпим, удаление работает
c_dir2 = TMP / 'cfg_broken'
c_dir2.mkdir()
(c_dir2 / 'config.json').write_text('{мусор', encoding='utf-8')
repo4 = TMP / 'repo_fake4'
repo4.mkdir()
installer.agentd.client_call = dead_call
try:
    rc, out = quiet(installer.do_uninstall, c_dir2, repo4,
                    yes=True, dry_run=False)
finally:
    installer.agentd.client_call = ORIG_CALL
assert rc == 0 and not c_dir2.exists(), out
print('6. uninstall OK: битый конфиг не мешает удалению')

shutil.rmtree(TMP, ignore_errors=True)
print('ВСЕ ЮНИТ-ТЕСТЫ ПРОШЛИ')

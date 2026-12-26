# -*- coding: utf-8 -*-
"""Тест ротации journal.log: временный конфиг с крошечным log_max_mb."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix='rot_test_'))
cfg_path = tmp / 'config.json'
cfg = {
    'token': 'FAKE:rot:token',
    'backend': 'bot',
    'agent_port': 50321,
    'agent_auth': 'rot-test-auth-token',
    'owner_id': '473734258',
    'log_max_mb': 0.0001,   # maxBytes = 104 байта → ротация почти сразу
}
cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

MAIN = str(Path(__file__).resolve().parents[1] / 'main.py')

# Гигиена окружения: тест мог быть запущен из детей демона (harness
# shell-инструмент) — флаг detached-дочки и флаг перезапуска не должны
# течь в serve-подпроцесс: с первым тот принял бы себя за detached-дочку
# и поднял демона в себе вместо спавна копии (инцидент 2026-12-21),
# со вторым — ждал бы освобождения чужого порта.
ENV = {k: v for k, v in os.environ.items()
       if k not in ('TG_CLI_AGENT_DETACHED', 'TG_CLI_RESTART_WAIT')}


def cli(*args):
    r = subprocess.run([sys.executable, MAIN, '--config', str(cfg_path),
                        *args], capture_output=True, text=True,
                       encoding='utf-8', errors='replace', timeout=60,
                       env=ENV)
    return r.returncode, (r.stdout or '') + (r.stderr or '')

# демон пишет старт в лог (п121: logs.jsonl, JSONL)
rc, out = cli('agent', 'serve', '--detach', '--open')
print('serve:', rc, out.strip()[:120])
log = tmp / 'logs.jsonl'
# п60: появление лога — опросом, не сном (serve --detach уже дождался
# ответа демона: первая запись в лог сделана)
deadline = time.time() + 5
while time.time() < deadline and not log.exists():
    time.sleep(0.1)
print('log exists:', log.exists())
rc, out = cli('agent', 'status')
print('status:', rc, out.strip()[:100])
rc, out = cli('agent', 'stop')
print('stop:', rc, out.strip()[:100])
# п60: ротация (maxBytes=104 байт) срабатывает на записях сразу после
# старта — ждём logs.jsonl.1 опросом, не сном
rot1 = tmp / 'logs.jsonl.1'
deadline = time.time() + 3
while time.time() < deadline and not rot1.exists():
    time.sleep(0.1)

files = sorted(p.name for p in tmp.iterdir())
print('files:', files)
rotated = tmp / 'logs.jsonl.1'
if rotated.exists():
    print('ROTATION OK: logs.jsonl.1 существует,',
          rotated.stat().st_size, 'байт')
else:
    # смотрим, сколько записей в основном логе
    text = log.read_text(encoding='utf-8') if log.exists() else ''
    print('ROTATION MISSING; строк в logs.jsonl:', len(text.splitlines()))
    print(json.dumps(text[:400], ensure_ascii=True))
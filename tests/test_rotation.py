# -*- coding: utf-8 -*-
"""Тест ротации client.log: временный конфиг с крошечным log_max_mb."""
import json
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
    'admins': ['473734258'],
    'log_max_mb': 0.0001,   # maxBytes = 104 байта → ротация почти сразу
}
cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

MAIN = str(Path(__file__).resolve().parents[1] / 'main.py')

def cli(*args):
    r = subprocess.run([sys.executable, MAIN, '--config', str(cfg_path),
                        *args], capture_output=True, text=True,
                       encoding='utf-8', errors='replace', timeout=60)
    return r.returncode, (r.stdout or '') + (r.stderr or '')

# демон пишет старт в лог
rc, out = cli('agent', 'serve', '--detach', '--open')
print('serve:', rc, out.strip()[:120])
time.sleep(1)
log = tmp / 'client.log'
print('log exists:', log.exists())
rc, out = cli('agent', 'status')
print('status:', rc, out.strip()[:100])
rc, out = cli('agent', 'stop')
print('stop:', rc, out.strip()[:100])
time.sleep(1)

files = sorted(p.name for p in tmp.iterdir())
print('files:', files)
rotated = tmp / 'client.log.1'
if rotated.exists():
    print('ROTATION OK: client.log.1 существует,',
          rotated.stat().st_size, 'байт')
else:
    # смотрим, сколько записей в основном логе
    text = log.read_text(encoding='utf-8') if log.exists() else ''
    print('ROTATION MISSING; строк в client.log:', len(text.splitlines()))
    print(json.dumps(text[:400], ensure_ascii=True))
# -*- coding: utf-8 -*-
"""Живой тест жёсткого прерывания: черновая сессия + код демона один-в-один.

Порядок: создать черновую сессию через opencode api -> вызвать interrupt
тем же subprocess-вызовом, что и AgentDaemon._hard_interrupt -> удалить
черновую. Свою сессию не трогаем.
"""
import json
import subprocess
import time


def api(method, path, data=None):
    argv = ['opencode', 'api', method, path]
    if data is not None:
        argv += ['--data', json.dumps(data)]
    p = subprocess.run(argv, capture_output=True, timeout=60)
    out = (p.stdout or b'').decode('utf-8', 'replace').strip()
    return p.returncode, out


# 1. черновая сессия
rc, out = api('POST', '/api/session', {})
print('create rc=', rc, out[:200])
if rc != 0:
    raise SystemExit('создать черновую сессию не удалось')
sid = None
try:
    j = json.loads(out)
    node = j.get('data') if isinstance(j.get('data'), dict) else j
    sid = node.get('id') or (node.get('properties') or {}).get('id')
except Exception:
    pass
if not sid:
    raise SystemExit('id сессии не найден в ответе: ' + out[:200])
print('scratch session:', sid)

# 2. interrupt — ровно как AgentDaemon._hard_interrupt
t0 = time.time()
try:
    p = subprocess.run(['opencode', 'api', 'POST',
                        f'/api/session/{sid}/interrupt'],
                       capture_output=True, timeout=30)
    rc = p.returncode
    err = (p.stderr or p.stdout or b'').decode('utf-8', 'replace').strip()
    print(f'interrupt rc={rc} за {time.time() - t0:.1f}с', err[:200])
except Exception as e:
    rc = -1
    print('interrupt EXCEPTION', type(e).__name__, e)

# 3. prompt-возбуждение — ровно как AgentDaemon._resume_session
#    (текст безвредный: черновая сессия ничего не делает)
msg = {'id': f'msg_tgcli_test-{int(time.time() * 1000)}',
       'text': ('Тест системы прерывания tg-cli. Ничего не предпринимай, '
                'не вызывай инструменты — просто ответь одним словом: ок.')}
t1 = time.time()
try:
    p = subprocess.run(['opencode', 'api', 'POST',
                        f'/api/session/{sid}/prompt',
                        '--data', json.dumps(msg, ensure_ascii=False)],
                       capture_output=True, timeout=60)
    rc2 = p.returncode
    out2 = (p.stdout or b'').decode('utf-8', 'replace').strip()
    err2 = (p.stderr or p.stdout or b'').decode('utf-8', 'replace').strip()
    print(f'prompt rc={rc2} за {time.time() - t1:.1f}с',
          (out2 or err2)[:200])
except Exception as e:
    rc2 = -1
    print('prompt EXCEPTION', type(e).__name__, e)

# 4. удалить черновую
rc3, out3 = api('DELETE', f'/api/session/{sid}')
print('delete rc=', rc3, out3[:120])

print('ИТОГ interrupt:', 'OK' if rc == 0 else f'СБОЙ (rc={rc})',
      '| ИТОГ prompt:', 'OK' if rc2 == 0 else f'СБОЙ (rc={rc2})')

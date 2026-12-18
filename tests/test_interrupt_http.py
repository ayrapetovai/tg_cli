# -*- coding: utf-8 -*-
"""Проверить доступность POST /api/session/{id}/interrupt напрямую по HTTP."""
import json
import re
import subprocess
import urllib.error
import urllib.request

# 1. адрес сервиса
out = subprocess.run(['opencode', 'service', 'status'],
                     capture_output=True, text=True, timeout=30)
url = (out.stdout or '').strip()
print('service url:', url)
m = re.search(r'https?://[\d.]+:\d+', url)
if not m:
    raise SystemExit('адрес сервиса не найден')
base = m.group(0)

# 2. фиктивная сессия: 404 = эндпоинт живой и без авторизации,
#    401 = потребуется auth-контекст CLI
req = urllib.request.Request(base + '/api/session/ses_fake123/interrupt',
                             method='POST')
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        print('fake session:', r.status, r.read()[:200])
except urllib.error.HTTPError as e:
    print('fake session:', e.code, e.read()[:300])
except Exception as e:
    print('fake session: EXCEPTION', type(e).__name__, e)

# 3. настоящая черновая сессия: создать -> interrupt -> удалить
try:
    req = urllib.request.Request(
        base + '/api/session', method='POST',
        data=json.dumps({}).encode('utf-8'),
        headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=15) as r:
        sess = json.loads(r.read().decode('utf-8'))
    sid = sess.get('id') or (sess.get('properties') or {}).get('id')
    print('scratch session created:', sid)
except Exception as e:
    print('create failed:', type(e).__name__, e)
    sid = None

if sid:
    try:
        req = urllib.request.Request(base + '/api/session/' + sid + '/interrupt',
                                     method='POST')
        with urllib.request.urlopen(req, timeout=10) as r:
            print('interrupt scratch:', r.status, r.read()[:200])
    except urllib.error.HTTPError as e:
        print('interrupt scratch:', e.code, e.read()[:300])
    try:
        req = urllib.request.Request(base + '/api/session/' + sid,
                                     method='DELETE')
        with urllib.request.urlopen(req, timeout=10) as r:
            print('delete scratch:', r.status)
    except Exception as e:
        print('delete failed:', type(e).__name__, e)

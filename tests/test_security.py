# -*- coding: utf-8 -*-
"""Юнит-тесты security.excess_bits/check_permissions (фикс 1.48.55).

Регрессия ложных претензий к правам: excess_bits() получал сырой st_mode
с битами типа файла (S_IFDIR 0o40000 / S_IFREG 0o100000), а маски ~0o700/
~0o600 их не сбрасывали — корректный каталог 0700 и файл 0600 помечались
как «чтение/запись для группы и всех» (установщик печатал такое
предупреждение на своём же выводе). Маска 0o7777 отсекает биты типа
перед сравнением. Здесь: чистые режимы — без претензий; лишние биты
(group/other, setuid/setgid/sticky, x на файле) — по-прежнему ловятся;
check_permissions на реальных каталогах (только POSIX).
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tg_cli import security

# 1. Чистые режимы с битами типа файла: фикс 1.48.55 (было ложное срабатывание)
assert security.excess_bits(0o40700, True) == 0, \
    'каталог 0700 (S_IFDIR) — ложная претензия'
assert security.excess_bits(0o100600, False) == 0, \
    'файл 0600 (S_IFREG) — ложная претензия'

# 2. Лишние биты по-прежнему ловятся
assert security.excess_bits(0o40705, True) == 0o5, 'other r-x'
assert security.excess_bits(0o40755, True) == 0o55, 'group+other r-x'
assert security.excess_bits(0o40777, True) == 0o77, 'всё открыто'
assert security.excess_bits(0o42700, True) == 0o2000, 'setgid'
assert security.excess_bits(0o41700, True) == 0o1000, 'sticky'
assert security.excess_bits(0o4700, True) == 0o4000, 'setuid'
assert security.excess_bits(0o100644, False) == 0o44, 'файл 0644'
assert security.excess_bits(0o100700, False) == 0o100, 'исполняемый файл'
print('1. excess_bits OK: чистые 0700/0600 без претензий, лишние биты ловятся')

# 3. check_permissions на реальных каталогах (POSIX)
if os.name == 'posix':
    TMP = Path(tempfile.gettempdir()) / 'tgcli_security_test'
    if TMP.exists():
        shutil.rmtree(TMP, ignore_errors=True)
    TMP.mkdir()
    try:
        os.chmod(TMP, 0o700)
        assert security.check_permissions(TMP) == [], 'каталог 0700 — чисто'
        cfg = TMP / 'config.json'
        cfg.write_text('{}', encoding='utf-8')
        os.chmod(cfg, 0o600)
        assert security.check_permissions(cfg) == [], 'файл 0600 — чисто'
        os.chmod(TMP, 0o755)
        probs = security.check_permissions(TMP)
        assert probs and '755' in probs[0], \
            f'каталог 0755 — должен быть помечен: {probs}'
        os.chmod(cfg, 0o644)
        probs = security.check_permissions(cfg)
        assert probs and '644' in probs[0], \
            f'файл 0644 — должен быть помечен: {probs}'
    finally:
        os.chmod(TMP, 0o700)
        shutil.rmtree(TMP, ignore_errors=True)
    print('2. check_permissions OK: реальные 0700/0600 чисты, '
          '0755/0644 помечаются')

print('ВСЕ ЮНИТ-ТЕСТЫ ПРОШЛИ')
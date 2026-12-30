# -*- coding: utf-8 -*-
"""Файловые утилиты общего назначения (fs_util).

dir_size — единая точка правды «суммарный размер каталога» (п199:
слияние дублей _dir_size из installer_uninstall.py — идиом os.walk —
и tg_cli/voice.py — идиом Path.rglob; обходы эквивалентны:
рекурсивная сумма размеров файлов, пофайловый пропуск OSError,
symlink-каталоги не обходятся ни там, ни там; несуществующий путь —
0 в обеих идиомах).
"""
from pathlib import Path


def dir_size(path):
    """Суммарный размер файлов каталога (рекурсивно), в байтах.

    Ошибки доступа к отдельным файлам пропускаем; несуществующий
    путь даёт 0.
    """
    total = 0
    for p in Path(path).rglob('*'):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total

# -*- coding: utf-8 -*-
"""Тул харнеса download (п168): любой файл сообщения → на диск.

Заменяет save_media (п58.2/п58.3 — только картинки): фото/документ/
видео/голосовое/аудио/анимация/стикер — любое медиа. Источники
(порядок): 1) message_id (+chat — любой другой чат); 2) вложение
текущего хода; 3) цель ответа.

Маршрутизация автоматическая (решение владельца 2026-12-29): чат
доступен боту (сообщение прошло через бота — file_id есть в записи
inbox/индексе памяти, и бот в бот-зоне чата) → Bot API (fetch_file);
иначе — аккаунт владельца (UserApi.download_message по chat+message_id
— inbox не нужен). Скачивание — чтение: фолбэк между кандидатами
при любой ошибке (риск повторных side-эффектов, как у отправки, нет).

Квитанция (решение владельца 2026-12-29): {"result": "ok", "path",
"size", "name", "account", "source"}; ошибка — {"result": "<текст>"}
(тул не бросает исключение наверх — модель всегда видит одну форму).

Методы используют состояние демона через self (паттерн миксинов —
agentd_harness.py). Путь/снимки/лог — семантика write (п58.2)."""

import os
import shutil
import tempfile

from . import harness_tools
from .agentd_util import _agent_image_info
from .commands import CommandError


def _download_media_name(update):
    """Отображаемое имя вложения записи: file_name, либо имя картинки
    (п58: фото/документ-картинка/статичный стикер), либо тип медиа."""
    fn = update.get('file_name')
    if fn:
        return str(fn)
    info = _agent_image_info(update)
    if info:
        return info[0]
    return str(update.get('media') or 'файл')


class DownloadMixin:
    """download (п168): источник → маршрутизация бот/аккаунт → диск."""

    def _harness_download(self, req):
        """download (п168): любой файл сообщения → на диск. Только
        админ (явная проверка, как у cd — неадмин и так получает
        промпт без инструментов). Ошибки — {"result": <текст>}: тул не
        бросает наверх, форма для модели одна (решение владельца
        2026-12-29)."""
        try:
            if not getattr(self._turn_ctx, '_harness_is_admin', False):
                raise CommandError(
                    'download доступен только администратору')
            return self._download_run(req)
        except CommandError as e:
            return {'result': str(e)}
        except Exception as e:   # noqa: BLE001 — контракт тула: любая
            # ошибка — текст в result (модель поправится; цикл жив)
            self.log.warning('harness download: неожиданная ошибка: '
                             '%s: %s', type(e).__name__, e)
            return {'result': f'{type(e).__name__}: {e}'}

    def _download_run(self, req):
        """Оркестрация: источник → скачивание → запись на диск →
        квитанция. Temp-каталог аккаунт-ветки убирается всегда."""
        spec = self._download_source(req)
        data, tmp_path, tmp_dir, account = self._download_fetch(spec)
        try:
            abs_path = harness_tools._resolve(req.get('path'),
                                              self._harness_cwd())
            existed = os.path.exists(abs_path)
            snap_id = (self._store.snapshots.snapshot(abs_path)
                       if existed else None)
            parent = os.path.dirname(abs_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            try:
                if data is not None:
                    with open(abs_path, 'wb') as file:
                        file.write(data)
                else:
                    if existed:
                        os.remove(abs_path)   # снимок уже снят
                    shutil.move(tmp_path, abs_path)
            except OSError as e:
                raise CommandError(f'не удалось записать файл: {e}') from e
            size = os.path.getsize(abs_path)
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        self.log.info('harness download: чат=%s источник=%s путь=%s '
                      'байт=%s аккаунт=%s%s', spec['chat'], spec['src'],
                      abs_path, size, account,
                      f' (snapshot {snap_id})' if snap_id else '')
        return {'result': 'ok', 'path': abs_path, 'size': size,
                'name': os.path.basename(abs_path), 'account': account,
                'source': spec['src']}

    # ---- источник ----------------------------------------------------------

    def _download_source(self, req):
        """Источник файла (порядок, п58.2/п58.3 → п168): 1) message_id
        (chat — текущий чат хода или явный — любой другой чат); 2)
        вложение текущего хода; 3) цель ответа. Возврат spec:
        {chat, mid, file_id, name, src, reuse}."""
        mid_req = req.get('message_id')
        chat_req = req.get('chat')
        cur_chat = getattr(self._turn_ctx, '_harness_chat', None)
        if chat_req is not None:
            try:
                chat_req = int(str(chat_req).strip())
            except (TypeError, ValueError):
                raise CommandError(
                    'download: chat — id чата (целое число)') from None
            if cur_chat is not None and str(chat_req) == str(cur_chat):
                chat_req = None     # текущий чат — как если бы не задан
        if mid_req is not None:
            cid = chat_req if chat_req is not None else cur_chat
            if cid is None:
                raise CommandError('download: нет chat и нет контекста '
                                   'текущего чата хода — передай chat')
            src = f'сообщение #{mid_req}'
            if chat_req is not None:
                src += f' (чат {cid})'
            return self._download_by_id(cid, mid_req, src)
        if chat_req is not None:
            raise CommandError('download: для другого чата нужен '
                               'message_id (chat + message_id)')
        return self._download_turn_or_reply(req)

    def _download_by_id(self, cid, mid_req, src):
        """Источник 1: конкретное сообщение (chat, message_id). В
        inbox — файл из записи; нет в inbox — file_id из индекса
        памяти (media_index) или user-ветка по chat+mid."""
        try:
            mid = int(str(mid_req).strip())
        except (TypeError, ValueError):
            raise CommandError(
                'download: message_id — целое число') from None
        update = self._harness_inbox_record(cid, mid)
        if update is not None and not update.get('media'):
            raise CommandError(f'сообщение {mid} — в нём нет файла, '
                               'скачивать нечего')
        file_id = update.get('file_id') if update else None
        if file_id is None:
            # запись могла быть вытеснена из inbox — индекс памяти
            file_id = self._counters.media_index.get(f'{cid}:{mid}')
        return {'chat': (update or {}).get('chat_id', cid), 'mid': mid,
                'file_id': file_id,
                'name': _download_media_name(update) if update else None,
                'src': src}

    def _download_turn_or_reply(self, req):
        """Источники 2/3: вложение текущего хода (несколько — выбор
        по name из метки вложения) либо цель ответа."""
        cur = getattr(self._turn_ctx, '_harness_msg', None) or {}
        recs = cur.get('sources') or ([cur] if cur else [])
        media_recs = [rec for rec in recs if rec.get('media')]
        if not media_recs:
            return self._download_reply_target(cur)
        name_req = str(req.get('name') or '').strip()
        if len(media_recs) > 1:
            names = [_download_media_name(rec) for rec in media_recs]
            if not name_req:
                raise CommandError('в сообщении несколько файлов — '
                                   'укажи name: ' + ', '.join(names))
            picked = [rec for rec, name in zip(media_recs, names)
                      if name == name_req]
            if not picked:
                raise CommandError(f'нет файла «{name_req}» — доступны: '
                                   + ', '.join(names))
            media_recs = picked
        rec = media_recs[0]
        return self._download_rec_spec(rec, 'текущее сообщение', turn=True)

    def _download_rec_spec(self, rec, src, turn=False):
        """spec из записи inbox/хода: чат, номер, file_id, имя. Для
        записей хода (turn) — байты из памяти _harness_media (п58.2:
        картинка уже скачана для vision — второй раза не качаем)."""
        name = _download_media_name(rec)
        reuse = None
        if turn:
            for media in (getattr(self._turn_ctx, '_harness_media', None)
                          or ()):
                if (media.get('name') == name
                        and media.get('message_id') == rec.get('message_id')):
                    reuse = media.get('data')
                    break
        return {'chat': rec.get('chat_id'), 'mid': rec.get('message_id'),
                'file_id': rec.get('file_id'), 'name': name,
                'src': f'{src} ({name})' if name else src,
                'reuse': reuse}

    def _download_reply_target(self, cur):
        """Источник 3: цель ответа (reply_to) — файл докачивается из
        Telegram (байты прошлого хода не живём, паттерн п58.3)."""
        rt = cur.get('reply_to')
        if rt is None:
            raise CommandError('нет файла для скачивания: в текущем '
                               'сообщении вложения нет, ответа на файл '
                               'нет — передай message_id '
                               '(export_records/chat_history) или '
                               'chat+message_id (другой чат)')
        cid = getattr(self._turn_ctx, '_harness_chat', None)
        update = self._harness_inbox_record(cid, rt)
        if update is None:
            raise CommandError(f'ответ на #{rt}: сообщение не найдено '
                               'в inbox — скачивать нечего')
        if not update.get('media'):
            raise CommandError(f'ответ на #{rt}: в том сообщении нет '
                               'файла')
        return self._download_rec_spec(update, f'ответ на #{rt}')

    # ---- скачивание (маршрутизация) -----------------------------------------

    def _download_fetch(self, spec):
        """Скачивание файла: (data_bytes | None, tmp_path | None,
        tmp_dir | None, account). Бот — fetch_file (в память; Bot API
        и так ≤20 МБ); аккаунт — download_message в temp-каталог
        (большие файлы — на диске, не в памяти).

        Маршрутизация автоматическая (решение владельца 2026-12-29):
        зона чата — _send_route (стор: бот-записи vs зеркало аккаунта);
        бот-зона/auto + file_id (сообщение прошло через бота — бот его
        читает) → Bot API первым, фолбэк на аккаунт; user-зона (бота в
        чате нет) → только аккаунт. Скачивание — чтение: фолбэк при
        любой ошибке бота безопасен (повторных side-эффектов нет)."""
        chat, mid = spec['chat'], spec['mid']
        file_id = spec.get('file_id')
        if spec.get('reuse') is not None:
            # байты хода (п58.2/п168): картинка уже скачана для vision
            account = ('user' if hasattr(self.api, 'download_message')
                       else 'bot')
            return spec['reuse'], None, None, account
        # чистый user-режим: аккаунт — главный API
        if hasattr(self.api, 'download_message'):
            return self._download_user(chat, mid, self.api)
        uapi = self._route_user_api()
        zone = self._send_route(chat)
        if zone == 'user':
            if uapi is None:
                raise CommandError('чат доступен только аккаунту '
                                   'владельца (бота в чате нет), '
                                   'аккаунт не подключён — скачать '
                                   'нельзя')
            return self._download_user(chat, mid, uapi)
        if file_id:
            try:
                return self.api.fetch_file(file_id), None, None, 'bot'
            except Exception as e:   # noqa: BLE001 — чтение: фолбэк безопасен
                self.log.info('download: маршрутизация — бот не скачал '
                              '(%s) — аккаунт владельца', str(e)[:120])
                if uapi is None:
                    raise CommandError(
                        f'бот не скачал файл: {e}') from e
        if uapi is not None:
            return self._download_user(chat, mid, uapi)
        raise CommandError('file_id недоступен (сообщение не проходило '
                           'через бота или память очищена), аккаунт '
                           'владельца не подключён — скачать нельзя')

    def _download_user(self, chat, mid, uapi):
        """Ветка аккаунта: download_message в temp-каталог (Telethon
        сам именует файл — перенос по целевому пути в _download_run)."""
        tdir = tempfile.mkdtemp(prefix='tgcli_download_')
        try:
            path, _info = uapi.download_message(chat, mid, tdir)
        except Exception:
            shutil.rmtree(tdir, ignore_errors=True)
            raise
        return None, str(path), tdir, 'user'

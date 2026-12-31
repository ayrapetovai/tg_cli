"""Команды tg-cli: реестр, контекст, обработчики и диспетчер.

Один и тот же диспетчер используется и в CLI-режиме (аргументы из argv),
и в REPL (аргументы из строки ввода) — поведение команд идентично.
"""

# Кластеры команд разделены на подмодули (п152, C0302 — размер
# модуля): commands_common.py (хелперы + md-рендер), commands_core.py
# (реестр/контекст/диспетчер/REPL/execute), commands_user.py,
# commands_send.py, commands_agent.py, commands_history.py,
# commands_agent_send.py, commands_dispatch.py (_AGENT_SUBS +
# cmd_agent). Здесь — ре-экспорт и импорт доменных модулей
# (регистрация @command): пути импорта потребителей (cli, repl,
# agentd*, backup, mcp, commands_chatting, тесты) не меняются.
from .commands_agent import (_agent_allow_stranger, _agent_ask, _agent_chats,
                             _agent_download, _agent_flag, _agent_poll,
                             _agent_restart, _agent_schedule, _agent_serve,
                             _agent_status, _agent_stop, _agent_strangers,
                             _agent_tail, _agent_wait, _agent_whitelist,
                             _schedule_add_cmd, _schedule_add_spec,
                             _schedule_del_cmd, _schedule_flag,
                             _schedule_list_cmd, _serve_detached,
                             _serve_filt_allow, _serve_restart_wait)
from .commands_agent_send import (_MEDIA_LIMITS, _agent_backup, _agent_export,
                                  _agent_forward, _agent_msg_op, _agent_pin,
                                  _agent_restore, _agent_send,
                                  _agent_send_later, _agent_send_media,
                                  _agent_send_poll, _agent_skip, _agent_typing,
                                  _export_md, _parse_buttons, _parse_delay,
                                  _parse_reply_buttons, _send_kwargs,
                                  _send_media_kind, _send_media_source,
                                  _sendpoll_close_ts, _sendpoll_correct_ids,
                                  _sendpoll_correct_idx, _sendpoll_options,
                                  _sendpoll_question, _sendpoll_texts)
from .commands_common import (CommandError, _FILE_LABELS, _MD_HEADING,
                              _MD_HEADING_MARK, _MD_LANG, _MD_TABLE_SEP,
                              _MD_URL, _agent_out, _bot_events_get,
                              _chat_and_rest, _chat_name, _heading_line,
                              _int_arg, _looks_like_chat, _md_cell_width,
                              _md_is_table_line, _md_table_cells,
                              _md_table_html, _md_tables, _new_user_api,
                              _pop_flag, _pop_opt, _remember_chats,
                              _remember_files, _ring_epoch_changed,
                              _ring_epoch_update, _sender_name, _upd_msg,
                              _user_guard_notice, _user_route_info,
                              _user_session_busy_error,
                              _user_session_conflict_warning, md_to_html)
from .commands_core import (BOT_ADMIN_CHAT_COMMANDS, BOT_ADMIN_COMMANDS,
                            CHAT_ACTIONS, CHAT_ARG_CMDS, CHAT_SECOND_ARG_CMDS,
                            Command, Context, FILE_ARG_CMDS, Registry,
                            _CMD_STATUS, _CMD_STOP, _CMD_WIPE,
                            _chat_display_name, _file_display_name,
                            _strip_quotes, all_command_names, chat_completions,
                            cmd_clear, cmd_colors, cmd_exit, cmd_help, command,
                            complete_command_arg,
                            complete_command_prefix, execute, file_completions,
                            registry, resolve_chat_ref, resolve_command,
                            resolve_file_ref, tokenize)
from .commands_dispatch import _AGENT_SUBS, _agent_dispatch, cmd_agent
from .commands_history import (_agent_batch, _agent_chat_stats, _agent_doctor,
                               _agent_history, _agent_search, _agent_sent,
                               _hist_arg, _hist_group_by, _hist_media)
from .commands_send import (_downloads_from_registry, _downloads_from_xdg,
                            _fmt_member, _members_report, _remember_chat_photo,
                            _send_media_cmd, cmd_chat, cmd_chats, cmd_delete,
                            cmd_doc, cmd_edit, cmd_file, cmd_filemsg,
                            cmd_files, cmd_forward, cmd_leave, cmd_members,
                            cmd_photo, cmd_pin, cmd_reply, cmd_send, cmd_tts,
                            cmd_typing, cmd_unpin, cmd_updates, cmd_userphoto,
                            cmd_voice, cmd_watch, default_download_dir)
from .commands_user import (_user_api_cmd, _user_login_cmd, _user_logout_cmd,
                            _user_status_cmd, _user_throttle_cmd, cmd_demo,
                            cmd_login, cmd_logout, cmd_secrets, cmd_status,
                            cmd_user, cmd_whoami)

# Инчат-режим chatting (cmd_chatting, /-команды чата, приёмник/слив,
# буфер сессии) перенесён в commands_chatting.py (п82.3). Голый импорт
# внизу связывает модуль, не читая его атрибутов, поэтому цикл
# commands <-> commands_chatting безопасен в любом порядке импорта.
from . import commands_chatting  # noqa: F401,E402  # pylint: disable=wrong-import-position,unused-import

# __all__ — список ре-экспорта (фасад): эти имена
# импортируются потребителями из данного модуля (cli, repl, agentd*, backup, mcp, commands_chatting, тесты);
# внутри модуля не используются — unused-import закрыт
# списком (best practice ре-экспорта).
__all__ = [
     'BOT_ADMIN_CHAT_COMMANDS', 'BOT_ADMIN_COMMANDS', 'CHAT_ACTIONS', 'CHAT_ARG_CMDS', 'CHAT_SECOND_ARG_CMDS',
     'Command', 'CommandError', 'Context', 'FILE_ARG_CMDS', 'Registry', '_AGENT_SUBS', '_CMD_STATUS',
     '_CMD_STOP', '_CMD_WIPE', '_FILE_LABELS', '_MD_HEADING', '_MD_HEADING_MARK', '_MD_LANG', '_MD_TABLE_SEP',
     '_MD_URL', '_MEDIA_LIMITS', '_agent_allow_stranger', '_agent_ask', '_agent_backup', '_agent_batch',
     '_agent_chat_stats', '_agent_chats', '_agent_dispatch', '_agent_doctor', '_agent_download',
     '_agent_export', '_agent_flag', '_agent_forward', '_agent_history', '_agent_msg_op', '_agent_out',
     '_agent_pin', '_agent_poll', '_agent_restart', '_agent_restore', '_agent_schedule', '_agent_search',
     '_agent_send', '_agent_send_later', '_agent_send_media', '_agent_send_poll', '_agent_sent',
     '_agent_serve', '_agent_skip', '_agent_status', '_agent_stop', '_agent_strangers', '_agent_tail',
     '_agent_typing', '_agent_wait', '_agent_whitelist', '_bot_events_get', '_chat_and_rest', '_chat_display_name',
     '_chat_name',
     '_downloads_from_registry', '_downloads_from_xdg', '_export_md', '_file_display_name', '_fmt_member',
     '_heading_line', '_hist_arg', '_hist_group_by', '_hist_media',
     '_int_arg', '_looks_like_chat', '_md_cell_width', '_md_is_table_line', '_md_table_cells',
     '_md_table_html', '_md_tables', '_members_report', '_new_user_api', '_parse_buttons', '_parse_delay',
     '_parse_reply_buttons', '_pop_flag', '_pop_opt', '_remember_chat_photo', '_remember_chats',
     '_remember_files', '_ring_epoch_changed', '_ring_epoch_update',
     '_schedule_add_cmd', '_schedule_add_spec', '_schedule_del_cmd', '_schedule_flag',
     '_schedule_list_cmd', '_send_kwargs', '_send_media_cmd', '_send_media_kind', '_send_media_source',
     '_sender_name', '_sendpoll_close_ts', '_sendpoll_correct_ids', '_sendpoll_correct_idx',
     '_sendpoll_options', '_sendpoll_question', '_sendpoll_texts', '_serve_detached', '_serve_filt_allow',
     '_serve_restart_wait', '_strip_quotes', '_upd_msg', '_user_api_cmd', '_user_login_cmd',
     '_user_logout_cmd', '_user_guard_notice', '_user_route_info',
     '_user_session_busy_error', '_user_session_conflict_warning',
      '_user_status_cmd', '_user_throttle_cmd',
     'all_command_names', 'chat_completions', 'cmd_agent', 'cmd_chat', 'cmd_chats', 'cmd_clear', 'cmd_colors',
     'cmd_delete', 'cmd_demo', 'cmd_doc', 'cmd_edit', 'cmd_exit', 'cmd_file', 'cmd_filemsg', 'cmd_files',
     'cmd_forward', 'cmd_help', 'cmd_leave', 'cmd_login', 'cmd_logout', 'cmd_members', 'cmd_photo', 'cmd_pin',
     'cmd_reply', 'cmd_secrets', 'cmd_send', 'cmd_status', 'cmd_tts', 'cmd_typing', 'cmd_unpin',
     'cmd_updates', 'cmd_user', 'cmd_userphoto', 'cmd_voice', 'cmd_watch', 'cmd_whoami', 'command',
     'complete_command_arg', 'complete_command_prefix', 'default_download_dir',
     'execute', 'file_completions', 'md_to_html', 'registry', 'resolve_chat_ref', 'resolve_command',
     'resolve_file_ref', 'tokenize',
]

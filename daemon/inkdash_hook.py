"""Forward native agent lifecycle metadata to the local InkDash daemon."""

import argparse
import json
import os
import shlex
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.error import URLError

from inkdashd import CODEX_COMMON_FIELDS, CODEX_HOOK_FIELDS, debug_fields, push

AGY_EVENTS = ('PreInvocation', 'PostToolUse', 'Stop')

CODEX_BOARD_STATES = {
    'UserPromptSubmit': ('running', '正在处理请求'),
    'PreModelRequest': ('running', '正在处理请求'),
    'PostToolUse': ('running', '工具调用已返回'),
    'Stop': ('done', '回合结束'),
    'Interrupt': ('idle', '回合已取消'),
}
CODEX_PAYLOAD_KEYS = {
    'session_source': 'source',
    'request_kind': 'kind',
    'model_request_status': 'status',
    'tool_call_id': 'tool_use_id',
    'parent_tool_call_id': 'parent_tool_use_id',
    'compact_trigger': 'trigger',
    'termination_reason': 'reason',
}


def session_event(client, sid, cwd, status, detail):
    return dict(source='generic', harness=client, session_id=f'{client}-live-{sid}',
                project=(Path(cwd).name if isinstance(cwd, str) and cwd else '') or '本机会话',
                status=status, detail=detail)


def translate_codex(data):
    name, sid = data.get('hook_event_name'), data.get('session_id')
    if not isinstance(name, str) or name not in CODEX_HOOK_FIELDS or not isinstance(sid, str) or not sid:
        return None
    # Desktop also runs ephemeral internal turns, for example to generate titles.
    if not data.get('transcript_path'):
        return None
    keys = CODEX_COMMON_FIELDS + CODEX_HOOK_FIELDS[name]
    diagnostics = debug_fields({key: data.get(CODEX_PAYLOAD_KEYS.get(key, key)) for key in keys})
    diagnostics['event'] = name
    # Subagent activity and compaction must not reopen or finish the foreground turn.
    board_state = CODEX_BOARD_STATES.get(name)
    if data.get('agent_id') or (name == 'PreModelRequest' and
                                (data.get('kind') != 'sampling' or data.get('thread_id', sid) != sid)):
        board_state = None
    # Older daemons reject this transport status instead of showing diagnostic events on the board.
    event = session_event('codex', sid, data.get('cwd'), *(board_state or ('hook_only', '')))
    event['diagnostics'] = diagnostics
    return event


def translate(client, data):
    if not isinstance(data, dict):
        return None
    if client == 'codex':
        return translate_codex(data)
    name, sid = data.get('hookEventName'), data.get('conversationId')
    if name not in AGY_EVENTS or not isinstance(sid, str) or not sid:
        return None
    if name == 'Stop':
        reason = data.get('terminationReason')
        if reason == 'USER_CANCELED':
            status, detail = 'idle', '回合已取消'
        elif reason == 'ERROR':
            status, detail = 'idle', '回合因错误停止'
        elif data.get('fullyIdle') is False:
            status, detail = 'running', '后台任务仍在运行'
        else:
            status, detail = 'done', '回合结束'
    elif name == 'PostToolUse':
        status, detail = 'running', '工具调用已返回'
    else:
        status, detail = 'running', '正在处理请求'
    event = session_event(client, sid, data.get('cwd'), status, detail)
    root = data.get('rootConversationId')
    if isinstance(root, str) and root.strip():
        event['root_id'] = f'{client}-live-{root}'
    workspace_paths = data.get('workspacePaths')
    tool = data.get('toolCall') if name == 'PostToolUse' else None
    tool = tool if isinstance(tool, dict) else {}
    diagnostics = {'event': name, 'model': data.get('modelName'),
                   'workspace_count': len(workspace_paths) if isinstance(workspace_paths, list) else None,
                   'tool_name': tool.get('name'), 'tool_call_id': tool.get('id'),
                   'step_index': data.get('stepIdx') if name == 'PostToolUse' else None}
    if name == 'Stop':
        diagnostics.update(fully_idle=data.get('fullyIdle'), termination_reason=data.get('terminationReason'))
    if name == 'PostToolUse' and isinstance(data.get('error'), str):
        diagnostics['tool_failed'] = bool(data['error'])
    event['diagnostics'] = debug_fields(diagnostics)
    return event


def run_hook(client):
    try:
        event = translate(client, json.load(sys.stdin))
        if event:
            try:
                push(event, timeout=1, quiet=True)
            except (OSError, ValueError, TypeError, KeyError, URLError):
                pass  # A dashboard outage must not interrupt the agent.
    except (ValueError, OSError):
        pass
    if client == 'antigravity':
        print('{}')  # No policy decisions, context injection, or output rewriting.


def install(client):
    home = Path.home()
    path = home / ('.gemini/config/hooks.json' if client == 'antigravity' else '.codex/hooks.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    present = path.exists()
    config = json.loads(path.read_text()) if present else {}
    before = json.dumps(config, sort_keys=True)
    command = shlex.join([sys.executable, str(Path(__file__).resolve()), client])
    handler = {'type': 'command', 'command': command, 'timeout': 4}
    if client == 'antigravity':
        if 'inkdash-live' in config:
            print(f'{path}: inkdash-live already exists; left unchanged')
            return
        config['inkdash-live'] = {
            event: ([{'matcher': '', 'hooks': [handler]}] if event == 'PostToolUse' else [handler])
            for event in AGY_EVENTS
        }
    else:
        for event in CODEX_HOOK_FIELDS:
            groups = config.setdefault('hooks', {}).setdefault(event, [])
            if not any(h.get('command') == command for group in groups for h in group.get('hooks', [])):
                groups.append({'hooks': [handler]})
    if before == json.dumps(config, sort_keys=True):
        print(f'{path}: already configured')
        return
    if present:
        backup = path.with_name(f'{path.name}.bak-inkdash-{datetime.now():%Y%m%d-%H%M%S-%f}')
        shutil.copy2(path, backup)
        print(f'Backup: {backup}')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as tmp:
        try:
            json.dump(config, tmp, ensure_ascii=False, indent=2)
            tmp.write('\n')
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    print(f'Installed {client} hooks: {path}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client', choices=('antigravity', 'codex'))
    parser.add_argument('--install', action='store_true')
    args = parser.parse_args()
    if args.install:
        install(args.client)
    else:
        run_hook(args.client)

"""Read client-provided titles and archive flags without opening transcripts."""

import json
import os
import select
import subprocess
import time


def codex_metadata(ids):
    # Use a separate, documented stdio app-server, never the desktop control socket.
    with subprocess.Popen(['codex', 'app-server', '--listen', 'stdio://'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        deadline = time.monotonic() + 6
        pending = bytearray()
        serial = 0

        def rpc(method, params=None, notify=False):
            nonlocal serial
            serial += 1
            request = {'jsonrpc': '2.0', 'method': method}
            if not notify:
                request['id'] = serial
            if params is not None:
                request['params'] = params
            process.stdin.write(json.dumps(request).encode() + b'\n')
            process.stdin.flush()
            if notify:
                return None
            fd = process.stdout.fileno()
            while time.monotonic() < deadline:
                end = pending.find(b'\n')
                if end >= 0:
                    reply = json.loads(pending[:end])
                    del pending[:end + 1]
                    if reply.get('id') == serial:
                        return reply['result']
                    continue
                if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise OSError('Codex metadata stream closed')
                pending.extend(chunk)
                if len(pending) > 2 * 1024 * 1024:
                    raise ValueError('Codex metadata response too large')
            raise TimeoutError('Codex metadata timed out')

        try:
            rpc('initialize', {'clientInfo': {'name': 'inkdash', 'version': '1.0'}})
            rpc('initialized', notify=True)
            result = {}
            ids = sorted(ids)
            for start in range(0, len(ids), 100):
                batch = set(ids[start:start + 100])
                for archived in (False, True):
                    cursor = None
                    while True:
                        page = rpc('thread/list', {
                            'archived': archived, 'includedThreadIds': sorted(batch),
                            'useStateDbOnly': True, 'limit': len(batch), 'cursor': cursor,
                            'modelProviders': [], 'sourceKinds': ['cli', 'vscode', 'exec', 'appServer'],
                        })
                        for thread in page['data']:
                            sid = thread['id']
                            if sid in batch:
                                item = {'archived': archived}
                                if isinstance(thread.get('name'), str) and thread['name'].strip():
                                    item['title'] = thread['name']
                                result[sid] = item
                        cursor = page.get('nextCursor')
                        if not cursor:
                            break
            return result
        finally:
            if process.poll() is None:
                process.kill()


def refresh(store):
    prefix = 'codex-live-'
    ids = store.live_ids('codex', prefix)
    if not ids:
        return
    try:
        metadata = codex_metadata(ids)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return  # Do not interpret a failed lookup as an unarchive.
    store.update_metadata('codex', {prefix + sid: values for sid, values in metadata.items()})


def watch(store, stop):
    while not stop.wait(15):
        refresh(store)

import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import inkdashd as dash
import inkdash_metadata as meta
from inkdash_hook import install, translate


CODEX_EVENTS = ('SessionStart', 'UserPromptSubmit', 'PreModelRequest', 'PostModelRequest',
                'PreToolUse', 'PermissionRequest', 'PostToolUse', 'PreCompact', 'PostCompact',
                'SubagentStart', 'SubagentStop', 'Stop', 'Interrupt', 'SessionEnd')


def codex_hook(name, **fields):
    return translate('codex', dict(hook_event_name=name, session_id='1', cwd='/private/InkDash',
                                   transcript_path='/private/transcript', **fields))


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.store = dash.Store()

    def send(self, sid='codex-live-1', **kwargs):
        return self.store.apply(dict(harness='codex', session_id=sid, project='InkDash', **kwargs))

    def test_independent_sessions_and_archive(self):
        self.assertTrue(self.send(title='会话一', status='done'))
        self.assertTrue(self.send('codex-live-2', title='会话二'))
        self.assertEqual({s['title'] for s in self.store.snapshot()['sessions']}, {'会话一', '会话二'})
        self.store.update_metadata('codex', {'codex-live-2': {'archived': True}})
        self.send('codex-live-2')  # Lifecycle events do not undo archive.
        state = self.store.snapshot()
        self.assertEqual(state['summary']['running'], 0)
        self.assertEqual([s['status'] for s in state['sessions']], ['done'])
        with patch.object(meta, 'codex_metadata', side_effect=OSError):
            meta.refresh(self.store)
        self.assertEqual(len(self.store.snapshot()['sessions']), 1)
        with patch.object(meta, 'codex_metadata', return_value={'2': {'title': '重命名', 'archived': False}}):
            meta.refresh(self.store)
        self.assertEqual(self.store.snapshot()['sessions'][0]['title'], '重命名')

    def test_legacy_notify_joins_native_hook(self):
        self.send(title='已有标题')
        self.store.apply({'source':'codex', 'payload':{'thread-id':'1','type':'agent-turn-complete',
                          'cwd':'/x/InkDash','last-assistant-message':'不应上报'}})
        rows = self.store.snapshot()['sessions']
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['title'], rows[0]['detail']), ('已有标题','回合结束'))

    def test_codex_debug_records_every_native_event_without_mixing_fields(self):
        payloads = {
            'SessionStart': {'source': 'resume'}, 'PreModelRequest': {'kind': 'sampling'},
            'PostModelRequest': {'kind': 'sampling', 'status': 'failed', 'error': 'private error'},
            'PostToolUse': {'tool_name': 'Bash', 'tool_use_id': 'tool-1', 'tool_response': 'private output'},
            'PreCompact': {'trigger': 'manual'}, 'SubagentStart': {'agent_id': 'agent-1', 'agent_type': 'worker'},
            'Stop': {'last_assistant_message': 'private answer', 'stop_hook_active': False},
            'SessionEnd': {'reason': 'shutdown'},
        }
        for name in CODEX_EVENTS:
            with self.subTest(name=name):
                self.assertTrue(self.store.apply(codex_hook(name, **payloads.get(name, {}))))
        self.store.apply(codex_hook('PreModelRequest', kind='background_compaction', attempt_number=2))
        self.assertNotIn('codex_hooks', self.store.snapshot()['sessions'][0])
        row = self.store.snapshot(debug=True)['sessions'][0]
        hooks = row['codex_hooks']
        self.assertEqual(set(hooks), set(CODEX_EVENTS))
        self.assertEqual(row['codex_latest_hook'], 'PreModelRequest')
        self.assertEqual(hooks['PreModelRequest']['count'], 2)
        self.assertEqual(hooks['PreModelRequest']['fields'], {'request_kind': 'background_compaction', 'attempt_number': 2})
        self.assertEqual(hooks['PostModelRequest']['fields'], {'request_kind': 'sampling', 'model_request_status': 'failed'})
        self.assertEqual(hooks['PostToolUse']['fields'], {'tool_name': 'Bash', 'tool_call_id': 'tool-1'})
        self.assertEqual(hooks['Stop']['fields'], {'stop_hook_active': False})
        self.assertEqual(hooks['SessionEnd']['fields'], {'termination_reason': 'shutdown'})
        self.assertNotIn('private', repr(row))
        self.assertIsNone(codex_hook('PostToolUseFailure'))

    def test_codex_hook_only_events_never_override_or_revive_board_status(self):
        with patch.object(dash.time, 'time', return_value=100000) as clock:
            self.store.apply(codex_hook('SessionStart'))
            self.assertEqual(self.store.snapshot()['sessions'], [])
            self.assertIsNone(self.store.snapshot(debug=True)['sessions'][0]['reported_status'])
            self.store.apply(codex_hook('UserPromptSubmit'))
            board = self.store.snapshot()
            clock.return_value += dash.STALE_AFTER + 1
            self.store.apply(codex_hook('PermissionRequest', tool_name='Bash'))
            self.store.apply(codex_hook('PostToolUse', agent_id='agent-1'))
            state = self.store.snapshot()
            self.assertEqual(state['version'], board['version'])
            self.assertEqual(state['sessions'][0]['status'], 'stale')
            self.assertEqual(state['sessions'][0]['turns'], 1)
            self.store.apply(codex_hook('Interrupt'))
            self.store.apply(codex_hook('PostModelRequest', status='cancelled'))
            self.assertEqual(self.store.snapshot()['sessions'][0]['status'], 'idle')
            self.assertEqual(self.store.snapshot()['summary']['done_today'], 0)

    def test_codex_install_merges_native_events_once(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)):
            path = Path(tmp) / '.codex' / 'hooks.json'
            path.parent.mkdir()
            existing = {'hooks': [{'type': 'command', 'command': '/other/hook'}]}
            path.write_text(json.dumps({'hooks': {'Stop': [existing]}}))
            with patch('builtins.print'):
                install('codex')
                first = path.read_text()
                install('codex')
            self.assertEqual(path.read_text(), first)
            hooks = json.loads(first)['hooks']
            self.assertEqual(set(hooks), set(CODEX_EVENTS))
            self.assertEqual(hooks['Stop'][0], existing)
            self.assertTrue(all('inkdash_hook.py' in group[-1]['hooks'][0]['command'] for group in hooks.values()))

    def test_etag_revalidates_on_visible_change(self):
        with patch.object(dash, 'STORE', self.store):
            with dash.ThreadingHTTPServer(('127.0.0.1', 0), dash.Handler) as server:
                server.RequestHandlerClass.token = 'test'
                t = threading.Thread(target=server.serve_forever)
                t.start()
                c = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)

                def get(tag='', path='/v1/state'):
                    c.request('GET', path, headers={'Authorization':'Bearer test', 'If-None-Match':tag})
                    r = c.getresponse()
                    body = r.read()
                    return r.status, r.getheader('ETag'), json.loads(body) if body else None

                try:
                    with patch.object(dash.time, 'time', return_value=100000) as clock:
                        self.send()
                        status, tag, state = get()
                        self.assertEqual((status, state['sessions'][0]['title']), (200, ''))
                        clock.return_value += 15
                        self.assertEqual(get(tag)[0], 304)
                        self.store.update_metadata('codex', {'codex-live-1': {'title':'新标题'}})
                        status, tag, _ = get(tag)
                        self.assertEqual(status, 200)
                        clock.return_value += 100
                        status, tag, state = get(tag)
                        self.assertEqual((status, state['sessions'][0]['status']), (200, 'stale'))
                        self.store.update_metadata('codex', {'codex-live-1': {'archived': True}})
                        status, tag, state = get(tag)
                        self.assertEqual((status, state['sessions']), (200, []))
                        self.store.update_metadata('codex', {'codex-live-1': {'archived': False}})
                        status, tag, state = get(tag)
                        self.assertEqual((status, state['sessions'][0]['title']), (200, '新标题'))
                        self.send_agy('child', status='done')
                        _, tag, _ = get(tag)
                        self.send_agy('child', 'root', status='done')  # Only the relationship becomes known.
                        status, tag, state = get(tag)
                        self.assertEqual(status, 200)
                        self.assertEqual(next(s['root_id'] for s in state['sessions']
                                              if s['harness'] == 'antigravity'), 'antigravity-live-root')
                        debug_path = '/v1/state?view=debug'
                        status, debug_tag, debug = get(tag, debug_path)
                        self.assertEqual(status, 200)
                        self.assertNotIn('settings', state)
                        self.assertIn('settings', debug)
                        self.assertTrue(all('diagnostics' in v for v in debug['sessions']))
                        c.request('GET', debug_path)
                        unauth = c.getresponse()
                        unauth.read()
                        self.assertEqual(unauth.status, 401)
                        clock.return_value += 1
                        self.assertEqual(get(debug_tag, debug_path)[0], 304)
                        clock.return_value += dash.SESSION_TTL + 1
                        self.assertEqual(get(tag)[2]['sessions'], [])
                finally:
                    c.close()
                    server.shutdown()
                    t.join()

    def send_agy(self, sid, root=None, **kwargs):
        event = translate('antigravity', dict(hookEventName='PreInvocation', conversationId=sid,
                                              rootConversationId=root, cwd='/x/InkDash'))
        event.update(kwargs)
        self.assertTrue(self.store.apply(event))

    def test_antigravity_hook_projects_only_safe_metadata(self):
        data = dict(hookEventName='Stop', conversationId='child', cwd='/private/InkDash',
                    lastUserInput='private prompt', transcriptPath='/private/transcript', fullyIdle=False)
        for root in (None, '', '  ', 42, 'child', 'parent'):
            with self.subTest(root=root):
                event = translate('antigravity', dict(data, rootConversationId=root))
                expected = dict(source='generic', harness='antigravity', session_id='antigravity-live-child',
                                project='InkDash', status='running', detail='后台任务仍在运行',
                                diagnostics={'event': 'Stop', 'fully_idle': False})
                if root in ('child', 'parent'):
                    expected['root_id'] = f'antigravity-live-{root}'
                self.assertEqual(event, expected)

    def test_debug_metadata_projection_and_retention(self):
        post = dict(hookEventName='PostToolUse', conversationId='child', cwd='/private/InkDash',
                    workspacePaths=['/secret/a', '/secret/b'], modelName='provider/model', stepIdx=0,
                    toolCall={'id': 'abc', 'name': 'read_file', 'args': {'path': '/secret/c'}},
                    error='private error', result='private result')
        event = translate('antigravity', post)
        expected = dict(event='PostToolUse', model='provider/model', workspace_count=2, step_index=0,
                        tool_call_id='abc', tool_name='read_file', tool_failed=True)
        self.assertEqual(event['diagnostics'], expected)
        self.assertNotIn('private', repr(event))
        self.assertNotIn('/secret', repr(event))
        with patch.object(dash.time, 'time', return_value=100000) as clock:
            self.store.apply(event)
            self.send_agy('child', diagnostics={'event': 'PreInvocation', 'tool_name': '/private/tool',
                                                'step_index': False, 'password': 'private'})
            clock.return_value += dash.STALE_AFTER + 1
            row = self.store.snapshot(debug=True)['sessions'][0]
            self.assertEqual((row['status'], row['reported_status'], row['archive_status']),
                             ('stale', 'running', None))
            self.assertEqual(row['diagnostics'], dict(expected, event='PreInvocation'))
            self.assertNotIn('diagnostics', self.store.snapshot()['sessions'][0])
            self.store.update_metadata('antigravity', {row['id']: {'archived': True}})
            self.assertEqual(self.store.snapshot(debug=True)['sessions'], [])

    def test_legacy_claude_details_do_not_expose_raw_hook_content(self):
        for event, status, detail in (
            ('UserPromptSubmit', 'running', '正在处理请求'),
            ('PreToolUse', 'running', '工具: Bash'),
            ('Notification', 'waiting_input', '需要确认'),
        ):
            with self.subTest(event=event):
                self.assertTrue(self.store.apply({'source': 'claude-code', 'payload': {
                    'session_id': 'claude-session', 'cwd': '/private/InkDash',
                    'hook_event_name': event, 'tool_name': 'Bash', 'prompt': 'private prompt',
                    'tool_input': {'command': 'private command'}, 'message': 'private message',
                }}))
                for debug in (False, True):
                    row = self.store.snapshot(debug=debug)['sessions'][0]
                    self.assertEqual((row['status'], row['detail']), (status, detail))
                    self.assertNotIn('private', repr(row))

    def test_debug_and_removed_view_page_routes(self):
        class Page:
            token = 'test'

            def _send(self, code, body, **kwargs):
                self.code, self.body = code, body

        page = Page()
        with patch.object(dash, 'load_config', return_value={'view': 'grid'}):
            for view in ('cards', 'big', 'paper', 'debug', 'grid', 'compact', ''):
                dash.serve_page(page, 't=test&view=' + view)
                expected = view if view in ('cards', 'big', 'paper', 'debug') else 'cards'
                self.assertEqual(page.code, 200)
                self.assertIn(f'view:"{expected}"'.encode(), page.body)

    def test_antigravity_group_relationship_and_archive(self):
        self.send_agy('child', 'parent')
        self.send_agy('child', status='done')  # Older payload does not erase a known relationship.
        self.assertEqual(self.store.snapshot()['sessions'][0]['root_id'], 'antigravity-live-parent')
        self.send_agy('parent', 'parent')
        self.send_agy('other')
        self.send_agy('sibling', 'parent')
        self.send('antigravity-live-parent', title='Codex 会话')
        self.store.update_metadata('antigravity', {'antigravity-live-sibling': {'archived': True}})
        self.assertEqual(len(self.store.snapshot()['sessions']), 4)
        self.store.update_metadata('antigravity', {'antigravity-live-parent': {'archived': True}})
        self.assertEqual({(s['harness'], s['id']) for s in self.store.snapshot()['sessions']},
                         {('codex', 'antigravity-live-parent'), ('antigravity', 'antigravity-live-other')})
        self.store.update_metadata('antigravity', {'antigravity-live-parent': {'archived': False}})
        self.assertEqual(len(self.store.snapshot()['sessions']), 4)

    @unittest.skipUnless(shutil.which('node'), 'Node.js required for renderer test')
    def test_group_rendering_in_all_views(self):
        body = Path(__file__).with_name('test_rendering.js').read_text()
        script = 'global.window={INK:{view:"paper",lv:"test"}};\n' + dash.JS.split('nav();tick();')[0] + body
        result = subprocess.run(['node'], input=script, text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

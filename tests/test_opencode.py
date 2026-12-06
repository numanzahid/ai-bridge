"""OpenCode adapter tests with isolated fixtures and no model calls."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge import agents, opencode
from ai_bridge.job_runner import Recorder
from ai_bridge.provenance import observed_session, valid_session

SID = 'ses_dE0123456789'
SECOND = 'ses_abcdef1234'
UUID = '11111111-2222-4333-8444-555555555555'


class OpenCodeTests(unittest.TestCase):
    def test_supported_version_and_ids(self):
        self.assertTrue(opencode.supported_version('opencode v2.4.5'))
        self.assertTrue(opencode.supported_version('2.8.0'))
        for version in ('opencode v2.4.4', '1.14.0', '3.0.0', 'unknown'):
            self.assertFalse(opencode.supported_version(version))
        self.assertTrue(valid_session('opencode', SID))
        self.assertTrue(valid_session('codex', UUID))
        for value in (UUID, '--session', 'ses_../../secret', None):
            self.assertFalse(valid_session('opencode', value))
        self.assertFalse(valid_session('codex', SID))
        with self.assertRaisesRegex(ValueError, 'complete session_id'):
            agents.session_info('opencode', 'ses_../../secret')

    def test_list_paginates_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {'id': SID, 'title': 'One', 'location': {'directory': tmp}, 'time': {'updated': 2000}}
            child = dict(data, id=SECOND, parentID=SID, time={'updated': 1000})
            foreign = dict(data, id='ses_abcdefgh', location={'directory': '/'})
            with patch.object(opencode, '_query', side_effect=[
                {'data': [data], 'cursor': {'next': 'next-page'}},
                {'data': [child, foreign, data], 'cursor': {'next': None}},
            ]) as query:
                rows = opencode.sessions('cli', tmp, None)
            self.assertEqual([row['session_id'] for row in rows], [SID, SECOND])
            self.assertEqual(rows[1]['parent_session_id'], SID)
            self.assertEqual(rows[0]['mode'], 'unknown')
            self.assertIn('directory=' + tmp, query.call_args.args[2])
            self.assertIn('cursor=next-page', query.call_args.args[2])

    def test_bad_cursor_refused(self):
        with patch.object(opencode, '_query', return_value={'data': [], 'cursor': {'next': 'repeat'}}):
            with self.assertRaisesRegex(ValueError, 'pagination'):
                opencode.sessions('cli', None, None)

    def test_resume_requires_exact_id_and_cwd_before_exec(self):
        args = opencode.build_argv('/fake/cli', '--prompt-is-not-an-option', SID, 'readonly', None)[2:]
        with patch.object(opencode, 'session_info', side_effect=KeyError('missing')), patch.object(os, 'execvpe') as run:
            with self.assertRaises(KeyError):
                opencode._main(args)
            run.assert_not_called()
        with patch.object(opencode, 'session_info', return_value={'cwd': '/', 'resumable': True}), patch.object(os, 'execvpe') as run:
            with self.assertRaisesRegex(ValueError, 'no longer belongs'):
                opencode._main(args)
            run.assert_not_called()
        with patch.object(opencode, 'session_info', return_value={'cwd': os.getcwd(), 'resumable': True}), patch.object(os, 'execvpe') as run:
            opencode._main(args)
            _, command, env = run.call_args.args
            self.assertEqual(command[-2:], ['--', '--prompt-is-not-an-option'])
            self.assertIn(SID, command)
            self.assertNotIn('--auto', command)
            self.assertNotIn('--agent', command)
            rules = json.loads(env['OPENCODE_CONFIG_CONTENT'])['policies']
            self.assertEqual(rules[0], {'action': 'tool.use', 'resource': '*', 'effect': 'deny'})
            self.assertNotIn('edit:*', [rule['resource'] for rule in rules])

    def test_modes_and_inline_config(self):
        env = {'OPENCODE_CONFIG_CONTENT': '{"agents":{"existing":{}},"model":"fixture/model"}'}
        opencode._restrict(env, 'edit')
        config = json.loads(env['OPENCODE_CONFIG_CONTENT'])
        self.assertIn('existing', config['agents'])
        self.assertEqual(config['model'], 'fixture/model')
        self.assertIn({'action': 'tool.use', 'resource': 'edit:*', 'effect': 'allow'}, config['policies'])
        with self.assertRaisesRegex(ValueError, 'JSON config object'):
            opencode._restrict({'OPENCODE_CONFIG_CONTENT': '[]'}, 'edit')
        command = opencode.build_argv('/fake/cli', 'hello', None, 'full', 'fixture/model', 'A new chat')
        self.assertIn('--auto', command)
        self.assertIn('--title=A new chat', command)
        self.assertIn('--model=fixture/model', command)
        self.assertIn('--title=--auto', opencode.build_argv('/fake/cli', 'hello', None, 'readonly', None, '--auto'))

    def test_query_reports_native_404_and_truncation(self):
        result = {'exit_code': 1, 'timed_out': False, 'stdout_truncated': False,
                  'stdout': '{"_tag":"SessionNotFoundError"}', 'stderr': 'HTTP 404 Not Found'}
        with patch.object(opencode, 'execute', return_value=result):
            with self.assertRaisesRegex(KeyError, 'No new chat'):
                opencode.session_info('cli', SID)
            result['stdout_truncated'] = True
            with self.assertRaisesRegex(ValueError, 'output limit'):
                opencode.session_info('cli', SID)

    def test_history_checks_exact_id_and_skips_private_parts(self):
        export = {'info': {'id': SID}, 'messages': [
            {'type': 'user', 'text': 'Question'},
            {'type': 'assistant', 'content': [{'type': 'reasoning', 'text': 'private'},
                                             {'type': 'tool', 'tool': 'read', 'input': 'private'},
                                             {'type': 'text', 'text': 'Answer'}]},
            {'type': 'idle'},
        ]}
        with patch.object(opencode, '_query', return_value=export):
            self.assertEqual(opencode.history('cli', SID, None), [
                {'role': 'user', 'text': 'Question'}, {'role': 'assistant', 'text': 'Answer'},
                {'role': 'tool', 'text': 'read'},
            ])
            with self.assertRaisesRegex(ValueError, 'requested session'):
                opencode.history('cli', SECOND, None)

    def test_native_catalog_excludes_diagnostics_and_deduplicates(self):
        with patch.object(opencode, '_query', return_value='warning on startup\nx/y\nx/y\ny/z-1\n'):
            self.assertEqual(opencode.models('cli')['models'], [{'id': 'x/y'}, {'id': 'y/z-1'}])

    def test_stream_recorder_retains_id_and_multiple_text_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = Recorder(root, 'test-job', 8192, 'opencode')
            for event in [{'type': 'step_start', 'sessionID': SID},
                          {'type': 'text', 'sessionID': SID, 'part': {'text': 'one'}},
                          {'type': 'tool_use', 'sessionID': SECOND, 'part': {'tool': 'read'}},
                          {'type': 'text', 'sessionID': SID, 'part': {'text': 'two'}}]:
                record.record(json.dumps(event).encode())
            self.assertEqual(record.parsed['session_id'], SID)
            self.assertEqual(record.parsed['final'], 'one\ntwo')
            self.assertFalse(record.parsed['is_error'])
            record.record(json.dumps({'type': 'error', 'error': {'message': 'provider unavailable'}}).encode())
            self.assertTrue(record.parsed['is_error'])
            self.assertIn('provider unavailable', record.parsed['other'][-1])
            record.record(json.dumps({'type': 'text', 'sessionID': SECOND, 'part': {'text': 'three'}}).encode())
            self.assertEqual(record.parsed['final'], 'one\ntwo')
            self.assertIn('multiple session IDs', record.parsed['other'][-1])
        self.assertIsNone(observed_session('opencode', json.dumps({
            'type': 'tool_use', 'part': {'text': {'sessionID': SID}}})))

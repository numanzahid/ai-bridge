"""The compact profile preserves control fields and paging boundaries."""
import json
import time
import unittest
from unittest.mock import patch

from ai_bridge.responses import render_bytes
from helpers import SID, STATE, server


class CompactResponseTests(unittest.TestCase):
    def setUp(self):
        profile = patch.object(server.CFG, 'response_profile', 'compact')
        limit = patch.object(server.CFG, 'max_output_chars', 30000)
        profile.start()
        limit.start()
        self.addCleanup(profile.stop)
        self.addCleanup(limit.stop)

    def test_approval_remains_exact_with_small_budget(self):
        approval = {'request_id': 'ABCDEF0123', 'operation': 'x' * 5000, 'methods': ['host_cli']}
        response = json.loads(render_bytes({
            'status': 'approval_required', 'approval': approval, 'execution_started': False,
            'automatic_retry': False, 'next': 'details' * 1000,
        }, 512, str))
        self.assertEqual(response['approval'], approval)
        self.assertEqual(response['status'], 'approval_required')
        self.assertIs(response['execution_started'], False)

    def test_unicode_fits_ordinary_byte_budget(self):
        text = render_bytes({'stdout': '\u00e9' * 5000, 'exit_code': 0}, 4096, str)
        self.assertLessEqual(len(text.encode()), 4096)
        self.assertEqual(json.loads(text)['exit_code'], 0)

    def test_command_preview_reports_truncation(self):
        result = server._bound_command_output({'stdout': 'x' * 8000, 'stderr': 'error', 'exit_code': 1})
        self.assertTrue(result['output_truncated'])
        self.assertTrue(result['stdout_truncated'])
        self.assertEqual(result['stderr'], 'error')
        self.assertEqual(result['exit_code'], 1)

    def test_multibyte_command_preview_preserves_byte_accounting(self):
        stdout = '\u00e9' * 2000
        result = server._bound_command_output({'stdout': stdout, 'stdout_bytes': 9000,
                                               'stderr': 'error', 'exit_code': 1})
        rendered = server._out('run_command', {}, result)
        self.assertLessEqual(len(rendered.encode()), 4096)
        response = json.loads(rendered)
        self.assertTrue(response['output_truncated'])
        self.assertTrue(response['stdout_truncated'])
        self.assertEqual(response['output_truncation']['stdout_bytes'], 9000)
        self.assertEqual(response['stderr'], 'error')

    def test_agent_preview_reports_shortening_and_job_log(self):
        view = server._compact_view({'job_id': 'sample-job', 'result': '\u00e9' * 1500,
                                     'recent_activity': ['event'] * 10})
        response = json.loads(server._out('agent_send', {}, view))
        self.assertIn('[truncated]', response['result'])
        self.assertIn('result', response['truncation']['fields'])
        self.assertIn('sample-job', response['truncation']['next'])
        self.assertIn('log_offset=0', response['truncation']['next'])

    def test_log_pages_reconstruct_the_retained_output(self):
        store = (b'line with a "quote"\n' * 700)
        meta = {'id': 'test-job', 'kind': 'command', 'status': 'done', 'cwd': STATE.name,
                'started': time.time(), 'exit_code': 0, 'display': 'test'}

        def chunk(job_id, offset, size, generation=None):
            self.assertIn(generation, (None, 'snapshot'))
            data = store[offset:offset + size]
            end = offset + len(data)
            return {'job_id': job_id, 'offset_bytes': offset,
                    'next_offset_bytes': end if end < len(store) else None,
                    'text': data.decode(), 'generation': 'snapshot', 'retained_bytes': len(store)}

        offset, generation, parts = 0, None, []
        with patch.object(server.JOBS, 'load', return_value=meta), \
             patch.object(server.JOBS, 'log_chunk', side_effect=chunk):
            while offset is not None:
                text = server.job_status('test-job', log_offset=offset, generation=generation)
                self.assertLessEqual(len(text.encode()), 4096)
                page = json.loads(text)['log']
                parts.append(page['text'])
                following = page['next_offset_bytes']
                if following is not None:
                    self.assertGreater(following, offset)
                self.assertEqual(page['offset_bytes'], offset)
                offset, generation = following, page['generation']
        self.assertEqual(''.join(parts).encode(), store)

    def test_line_cursor_comes_from_helper_footer(self):
        body = '     1\t[lines 1-9999; more lines available]\n\n[lines 1-4; more lines available]'
        with patch.object(server, '_file_operation', return_value=body):
            result = json.loads(server.read_file('/tmp/example'))
        self.assertEqual(result['content'], body)
        self.assertEqual(result['next_start_line'], 5)

    def test_oversized_file_page_has_no_skipping_cursor(self):
        body = '\u00e9' * 4500 + '\n\n[lines 1-12; more lines available]'
        with patch.object(server, '_file_operation', return_value=body):
            result = json.loads(server.read_file('/tmp/example'))
        self.assertNotIn('next_start_line', result)
        self.assertTrue(result['truncated'])

    def test_history_defaults_keep_ten_chat_messages(self):
        messages = [{'role': role, 'text': f'{role} {n}'} for n in range(20)
                    for role in ('user', 'tool')]
        with patch.object(server.ag, 'session_info', return_value={'session_id': SID}), \
             patch.object(server.ag, 'history', return_value=messages):
            compact = json.loads(server.agent_history('codex', SID))
            with patch.object(server.CFG, 'response_profile', 'default'):
                default = json.loads(server.agent_history('codex', SID))
        self.assertEqual(compact['showing'], 10)
        self.assertEqual(compact['next_offset'], 10)
        self.assertEqual({row['role'] for row in compact['entries']}, {'user'})
        self.assertEqual(default['showing'], 30)
        self.assertIn('tool', {row['role'] for row in default['entries']})

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge import agents, grok, model_info, provenance

SID = '11223344-1122-3344-5566-112233445566'
OTHER = '11223344-1122-3344-5566-112233445567'
CATALOG = 'You are logged in.\n\nDefault model: model-x\n\nAvailable models:\n  - default\n  * model-x (default)\n  - model-y\n'


class GrokTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / 'work space'
        self.project.mkdir()
        self.store = self.root / 'grok' / 'agent-host' / 'sessions'
        with patch.dict('os.environ', GROK_HOME=str(self.root / 'grok')):
            self.assertEqual(grok.sessions(None, None), [])
        for directory in (self.store.parent.parent, self.store.parent, self.store):
            directory.mkdir(mode=0o700)
        self.marker = self.make_session(SID)

    def make_session(self, sid, **values):
        path = self.store / sid
        path.mkdir(mode=0o700)
        marker = path / 'meta.json'
        marker.touch(mode=0o600)
        marker.write_text(json.dumps(dict(schemaVersion=1, sessionId=sid, origin='host-native',
                                          workspacePaths=[str(self.project)], latestRootBlobIdHex='a'*64,
                                          title='Fixture', **values)))
        (path / 'session.sqlite').touch(mode=0o600)
        return marker

    def test_inventory_checks_workspace_schema_and_owned_store(self):
        self.make_session(OTHER)
        second = self.store / OTHER / 'meta.json'
        row = json.loads(second.read_text())
        row['workspacePaths'].append(str(self.root))
        second.write_text(json.dumps(row))
        with patch.dict('os.environ', GROK_HOME=str(self.root / 'grok')):
            rows = {row['session_id']: row for row in agents.list_sessions('grok', None, None)}
            self.assertTrue(rows[SID]['resumable'])
            self.assertFalse(rows[OTHER]['resumable'])
            self.assertEqual(agents.resume_cwd('grok', SID, None), str(self.project))
            self.assertEqual(len(agents.list_sessions('grok', str(self.project), None)), 1)
            with self.assertRaisesRegex(ValueError, 'different project'):
                agents.resume_cwd('grok', SID, str(self.root))
            with self.assertRaisesRegex(ValueError, 'unambiguous'):
                agents.resume_cwd('grok', OTHER, None)
            self.marker.unlink()
            self.marker.symlink_to(second)
            self.assertEqual(len(grok.sessions(None, None)), 1)

    def test_version_dispatch_keeps_legacy_cursor_available(self):
        with patch.object(agents, 'version_of', return_value='grok 2.0.7 (build) [unified]'):
            self.assertEqual(agents.effective_agent('cursor', '/bin/agent'), 'grok')
            self.assertEqual(agents.effective_agent('grok', '/bin/grok'), 'grok')
            with patch.dict('os.environ', AI_BRIDGE_DISABLED_AGENTS='grok'):
                with self.assertRaisesRegex(ValueError, 'disabled'):
                    agents.effective_agent('cursor', '/bin/agent')
        with patch.object(agents, 'version_of', return_value='2026.10.16-a1b2'):
            self.assertEqual(agents.effective_agent('cursor', '/bin/agent'), 'cursor')
            with self.assertRaisesRegex(ValueError, 'unified'):
                agents.effective_agent('grok', '/bin/grok')

    def test_alias_combines_sources_and_keeps_legacy_history_readable(self):
        legacy = {'session_id': OTHER, 'source': 'cursor_cli', 'updated': '', 'resumable': True}
        with patch.object(agents, 'cursor_sessions', return_value=[legacy]), \
             patch.object(agents, 'cursor_history', return_value=[{'role': 'user', 'text': 'legacy'}]), \
             patch.object(agents, 'find_binary', return_value='/bin/agent'), \
             patch.object(agents, 'version_of', return_value='grok 2.0.7'), \
             patch.dict('os.environ', GROK_HOME=str(self.root / 'grok')):
            rows = agents.list_sessions('cursor', None, None)
            self.assertEqual([row['source'] for row in rows], ['grok_build', 'cursor_cli'])
            self.assertFalse(rows[1]['resumable'])
            self.assertEqual(agents.history('cursor', OTHER)[0]['text'], 'legacy')
            legacy['session_id'] = SID
            self.assertEqual(len(agents.list_sessions('cursor', None, None)), 1)

    def test_model_catalog_accepts_bullets_and_rejects_changed_output(self):
        models = model_info.parse_grok_models(CATALOG)
        self.assertEqual([row['id'] for row in models], ['default', 'model-x', 'model-y'])
        self.assertTrue(models[1]['is_default'])
        with self.assertRaises(ValueError):
            model_info.parse_grok_models(CATALOG + 'unknown format\n')
        with patch.object(agents, 'find_binary', return_value='/bin/agent'), \
             patch.object(agents, 'version_of', return_value='grok 2.0.7'), \
             patch.object(model_info, 'probe', return_value=dict(stdout=CATALOG, exit_code=0,
                                                                timed_out=False, stdout_truncated=False)):
            self.assertEqual(agents.model_catalog('cursor')['source'], 'grok.models_cli')
            self.assertEqual(agents.model_catalog('grok')['models'], models)

    def test_headless_argv_and_native_stream_id(self):
        argv = agents.build_argv('grok', '/bin/grok', 'hello', SID, 'readonly', 'model-x')
        self.assertEqual(argv[-2:], ['-p', 'hello'])
        self.assertEqual(argv[argv.index('--resume')+1], SID)
        self.assertIn('read_file,grep,list_dir', argv)
        self.assertIn('plan', argv)
        events = [{'type':'system', 'subtype':'init', 'model':'model-x', 'session_id':SID},
                  {'type':'assistant', 'session_id':SID, 'message':{'content':[{'type':'text','text':'hello'}]}},
                  {'type':'result', 'subtype':'success', 'session_id':SID, 'result':'hello'}]
        log = '\n'.join(map(json.dumps, events))
        self.assertEqual(agents.parse_output('grok', log)['final'], 'hello')
        self.assertEqual(agents.parse_output('grok', log)['reported_model'], 'model-x')
        self.assertEqual(provenance.observed_session('grok', json.dumps(events[0])), SID)

    def test_native_export_preserves_fenced_heading_and_refuses_truncation(self):
        export = '## User\n\nHello\n\n## Assistant\n\n```md\n## User\n```\n\nDone\n'
        result = dict(stdout=export, exit_code=0, timed_out=False, stdout_truncated=False)
        with patch.object(grok, 'execute', return_value=result) as execute:
            rows = grok.history('/bin/grok', SID, str(self.project))
            self.assertEqual(rows, [{'role':'user', 'text':'Hello'},
                                    {'role':'assistant', 'text':'```md\n## User\n```\n\nDone'}])
            self.assertEqual(execute.call_args.args[1], ['/bin/grok', 'export', SID])
            result['stdout_truncated'] = True
            with self.assertRaisesRegex(ValueError, 'exceeded'):
                grok.history('/bin/grok', SID, str(self.project))

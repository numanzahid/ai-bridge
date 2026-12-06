import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge.core import Config
from ai_bridge.execution import Descendants, cursor_worker, execute


class CursorWorkerTests(unittest.TestCase):
    def test_worker_identity_requires_exact_bundled_executable_and_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / 'bundle'
            entry = root / 'proc'
            bundle.mkdir()
            entry.mkdir()
            node = bundle / 'node'
            node.touch()
            (entry / 'exe').symlink_to(node)
            cmdline = entry / 'cmdline'
            for script, argv, expected in [
                (bundle / 'index.js', b'worker-server\0', True),
                (bundle / 'index.js', b'worker-server\0unexpected\0', False),
                (root / 'index.js', b'worker-server\0', False),
                (bundle / 'index.js', b'other-mode\0', False),
            ]:
                with self.subTest(script=script, argv=argv):
                    cmdline.write_bytes(os.fsencode(node) + b'\0' + os.fsencode(script) + b'\0' + argv)
                    self.assertEqual(cursor_worker(bundle, entry), expected)
            (entry / 'exe').unlink()
            self.assertFalse(cursor_worker(bundle, entry))

    def test_worker_that_execs_after_observation_is_excluded_from_cleanup(self):
        worker, other = 827, 828
        lineage = Descendants(-1, Path('/fixture/cursor'))
        lineage.known = {worker: {'pid': worker}, other: {'pid': other}}
        with patch('ai_bridge.execution.identity_matches', side_effect=lambda pid, _: pid in (worker, other)), \
             patch('ai_bridge.execution.cursor_worker', side_effect=lambda _, p: p.name == str(worker)), \
             patch('ai_bridge.execution.signal_verified') as signal, \
             patch.object(lineage, '_cgroup', return_value='fixture'):
            lineage.cgroup = 'fixture'
            result = lineage.cancel()
        self.assertEqual(result['surviving_observed_pids'], [str(other)])
        self.assertTrue(signal.call_args_list)
        self.assertTrue(all(call.args[0] == other for call in signal.call_args_list))


    def test_clean_legacy_turn_waits_briefly_for_helpers(self):
        lineage = unittest.mock.Mock()
        lineage.finished_at = False
        lineage.sample.side_effect = lambda: {} if lineage.finished_at else {'235': {}}
        # A fake CLI with no real descendants. The simulated helper exits only after the first
        # post-exit sample, while the original CLI is already done.
        with tempfile.TemporaryDirectory() as tmp, patch('ai_bridge.execution.Descendants', return_value=lineage), \
             patch('ai_bridge.execution.time.sleep', side_effect=lambda _: setattr(lineage, 'finished_at', True)):
            result = execute(Config(token=''), [sys.executable, '-c', 'print("ok")'], tmp, 5,
                             track_children=True, cursor_bundle=Path('/fixture/cursor'))
        self.assertEqual(result['exit_code'], 0)
        self.assertNotIn('cleanup', result)
        self.assertTrue(lineage.finished_at)

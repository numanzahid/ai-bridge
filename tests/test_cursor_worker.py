import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge.execution import Descendants, cursor_worker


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

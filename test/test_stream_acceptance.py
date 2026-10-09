"""Exercise failure reporting without launching C4D or contacting a phone."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


class AcceptanceFailureReportTests(unittest.TestCase):
    def test_cleanup_cancels_pending_input_and_does_not_overwrite_finish(self):
        tools = Path(__file__).resolve().parents[1] / 'scripts' / 'acceptance'
        with mock.patch.object(sys, 'path', [str(tools), *sys.path]):
            spec = importlib.util.spec_from_file_location('acceptance_finish_guard', tools / 'run_phone_acceptance.py')
            runner = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(runner)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exchange = runner.Exchange('a'*64, root)
            suite = runner.Suite(root, 'a'*64, exchange, None, None, {})
            pending = suite.device('ar_run', mode='synthetic', duration=30)
            finish = suite.finish_device()
            self.assertEqual(finish, pending+1)
            self.assertEqual(exchange.command['action'], 'finish')
            self.assertEqual(suite.finish_device(), finish)
            self.assertEqual(exchange.command['id'], finish)

    def test_next_phone_command_cannot_overwrite_an_unacknowledged_command(self):
        tools = Path(__file__).resolve().parents[1] / 'scripts' / 'acceptance'
        with mock.patch.object(sys, 'path', [str(tools), *sys.path]):
            spec = importlib.util.spec_from_file_location('acceptance_command_guard', tools / 'run_phone_acceptance.py')
            runner = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(runner)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exchange = runner.Exchange('a'*64, root)
            suite = runner.Suite(root, 'a'*64, exchange, None, None, {})
            first = suite.device('ar_joystick', enabled=True)
            with self.assertRaisesRegex(RuntimeError, 'not acknowledged'):
                suite.device('timeline_range', start=0, end=120)
            self.assertEqual(exchange.command['action'], 'ar_joystick')
            exchange.update({'token':'a'*64, 'sequence':1, 'command_id':first})
            self.assertEqual(suite.device('timeline_range', start=0, end=120), first+1)

    def test_benchmark_tuple_checks_survive_early_failure_and_write_report(self):
        tools = Path(__file__).resolve().parents[1] / 'scripts' / 'acceptance'
        with mock.patch.object(sys, 'path', [str(tools), *sys.path]):
            spec = importlib.util.spec_from_file_location('acceptance_failure_report', tools / 'run_phone_acceptance.py')
            runner = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(runner)
        # The benchmark replaces the functional check list with a tuple.
        checks = ('performance_config', 'idle', 'motion', 'record', 'cooldown', 'owned_shutdown')
        for extended in (False, True):
            with self.subTest(extended=extended), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / 'report'
                argv = ['acceptance', '--package', str(root / 'missing.zip'),
                        '--ios-app', str(root / 'missing.app'), '--output-dir', str(output)]
                if extended:
                    argv.append('--extended-parity')
                with mock.patch.object(runner, 'CHECKS', checks), mock.patch.object(sys, 'argv', argv):
                    with contextlib.redirect_stdout(io.StringIO()):
                        result = runner.main()
                self.assertEqual(result, 1)
                report = json.loads((output / 'summary.json').read_text())
                self.assertEqual(report['status'], 'failed')
                self.assertEqual(report['cleanup_errors'], [])
                expected = set(checks) | (set(runner.PARITY_CHECKS) if extended else set())
                self.assertEqual({c['name'] for c in report['checks']}, expected)
                self.assertTrue(all(c['status'] == 'not_run' for c in report['checks']))
                self.assertTrue((output / 'summary.md').is_file())

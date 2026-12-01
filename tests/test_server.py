import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from funding_arbi import server


class ServerTests(unittest.TestCase):
    def test_lines_and_flush(self):
        logger = Mock()
        stream = server.LogStream(logger)
        stream.write('中文')
        logger.info.assert_not_called()
        stream.write('通知\nnext')
        logger.info.assert_called_once_with('中文通知')
        stream.flush()
        self.assertEqual(logger.info.call_args.args, ('next',))
        stream.flush()
        self.assertEqual(logger.info.call_count, 2)

    def run_server(self, folder, error=None):
        fake_file = Path(folder) / 'funding_arbi' / 'server.py'
        with patch.object(server, '__file__', str(fake_file)), \
             patch.object(server.spot_monitor, 'main', side_effect=error) as monitor:
            code = server.main()
        return code, monitor

    def test_root_directory_and_safe_failure_log(self):
        original = Path.cwd()
        try:
            with tempfile.TemporaryDirectory() as folder:
                code, monitor = self.run_server(folder, RuntimeError('SECRET_URL'))
                self.assertEqual(code, 1)
                self.assertEqual(Path.cwd().resolve(), Path(folder).resolve())
                log = (Path(folder)/'data/logs/monitor.log').read_text()
                self.assertIn('RuntimeError', log)
                self.assertNotIn('SECRET_URL', log)
                monitor.assert_called_once_with()
                # Handle and lock released: a subsequent run succeeds.
                self.assertEqual(self.run_server(folder)[0], 0)
                os.chdir(original)
        finally:
            os.chdir(original)

    def test_duplicate_instance_does_not_start_monitor(self):
        original = Path.cwd()
        try:
            with tempfile.TemporaryDirectory() as folder:
                with patch.object(server.spot_monitor, 'lock_database', side_effect=OSError):
                    code, monitor = self.run_server(folder)
                self.assertEqual(code, 2)
                monitor.assert_not_called()
                self.assertFalse((Path(folder)/'data/logs/monitor.log').exists())
                os.chdir(original)
        finally:
            os.chdir(original)

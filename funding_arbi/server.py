"""Server entry point for read-only spot monitoring with bounded UTF-8 logs."""
import contextlib
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys

from . import spot_monitor


class LogStream:
    def __init__(self, logger):
        self.logger = logger
        self.pending = ''

    def write(self, text):
        self.pending += text
        while '\n' in self.pending:
            line, self.pending = self.pending.split('\n', 1)
            self.logger.info(line)
        return len(text)

    def flush(self):
        if self.pending:
            self.logger.info(self.pending)
            self.pending = ''


def main():
    root = Path(__file__).resolve().parent.parent
    os.chdir(root)
    log_dir = root / 'data' / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    # Lock before opening rotating logs, including when the database path differs.
    with (log_dir / 'server.lock').open('a+b') as lock:
        try:
            spot_monitor.lock_database(lock)
        except OSError:
            print('Another server instance holds the log lock.', file=sys.stderr)
            return 2
        handler = RotatingFileHandler(log_dir / 'monitor.log', maxBytes=5*1024*1024,
                                      backupCount=5, encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
        logger = logging.getLogger('funding_arbi.server')
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(handler)
        stream = LogStream(logger)
        try:
            logger.info('Read-only monitor starting; pid=%s', os.getpid())
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                spot_monitor.main()
            return 0
        except Exception as exc:
            # Exception URLs or payloads may contain credentials: log only the type.
            logger.error('Monitor stopped unexpectedly: %s', type(exc).__name__)
            return 1
        finally:
            stream.flush()
            logger.info('Monitor process exiting')
            logger.removeHandler(handler)
            handler.close()


if __name__ == '__main__':
    sys.exit(main())

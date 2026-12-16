"""Parser entry point, with supervision for its long-running worker."""

import os
from pathlib import Path
import sys
import tempfile
import time

from database.supervisor import database_reachable, http_ready, supervise


PULSE_FILE = Path(tempfile.gettempdir()) / 'labor-market-parser-pulse'
HEALTH_URL = 'http://127.0.0.1:8091/health'
PULSE_MAX_AGE = 45


def problem():
    if not http_ready(HEALTH_URL):
        return 'login_api_unavailable'
    try:
        age = time.monotonic() - float(PULSE_FILE.read_text(encoding='ascii'))
    except (OSError, ValueError):
        return 'database_heartbeat_stale'
    return None if 0 <= age < PULSE_MAX_AGE else 'database_heartbeat_stale'


def main(args):
    if args == ['--health']:
        return int(problem() is not None)
    command = [sys.executable, '-m', 'parsers', *args]
    if '--worker' not in args or {'-h', '--help'}.intersection(args):
        os.execv(sys.executable, command)
    PULSE_FILE.unlink(missing_ok=True)
    return supervise('supervisor', command, problem, dependency=database_reachable,
                     env={**os.environ, 'PARSER_PULSE_FILE': str(PULSE_FILE)})


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

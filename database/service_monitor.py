"""Service-specific probes and safe diagnostics for bot, PostgreSQL and Caddy."""

import argparse
import json
import logging
import os
import re
import signal
import sys

from database.supervisor import command_ready, database_reachable, http_ready, supervise


_POSTGRES_EVENT = re.compile(rb'^\d{4}-\d\d-\d\d [^\r\n]{1,60} \[\d+\] \[([0-9A-Z]{5})\] (WARNING|ERROR|FATAL|PANIC):')
_CADDY_LOGGERS = (
    ('http.log.error', 'proxy'), ('tls', 'tls'), ('http', 'http'),
    ('admin', 'admin'), ('config', 'config'),
)


def postgres_event(line):
    match = _POSTGRES_EVENT.match(line)
    if match is None:
        return None
    code, severity = (value.decode('ascii') for value in match.groups())
    level = logging.WARNING if severity == 'WARNING' else logging.ERROR
    return level, 'PostgreSQL reported an error' if level == logging.ERROR else 'PostgreSQL reported a warning', {
        'sqlstate': code, 'severity': severity,
    }


def caddy_event(line):
    try:
        event = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(event, dict) or event.get('level') not in ('warn', 'error', 'panic', 'fatal'):
        return None
    logger = event.get('logger')
    logger = logger if isinstance(logger, str) else ''
    category = next((name for prefix, name in _CADDY_LOGGERS if logger == prefix or logger.startswith(prefix+'.')), 'runtime')
    level = logging.WARNING if event['level'] == 'warn' else logging.ERROR
    details = {'category':category}
    if type(event.get('status')) is int and 400 <= event['status'] <= 599:
        details['http_status'] = event['status']
    return level, 'Caddy reported an error' if level == logging.ERROR else 'Caddy reported a warning', details


def postgres_problem():
    env = {**os.environ, 'PGPASSWORD':os.environ.get('POSTGRES_PASSWORD',''),
           'PGCONNECT_TIMEOUT':'3', 'PGOPTIONS':'-c statement_timeout=2500'}
    ready = command_ready(['psql', '-X', '-w', '-h', '127.0.0.1', '-U', os.environ.get('POSTGRES_USER','postgres'),
                           '-d', os.environ.get('POSTGRES_DB','postgres'), '-c', 'SELECT 1'], env=env)
    return None if ready else 'postgres_query_failed'


def bot_problem():
    return None if http_ready('http://127.0.0.1:8000/live') else 'bot_http_unavailable'


def caddy_problem():
    return None if http_ready('http://127.0.0.1:2020/health') else 'caddy_http_unavailable'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service',choices=('bot','database','https'))
    parser.add_argument('--health',action='store_true')
    args = parser.parse_args(argv)
    if args.service == 'bot':
        if args.health:
            return int(bot_problem() is not None)
        return supervise('bot_watch', [sys.executable,'-m','bot'], bot_problem,
                         dependency=database_reachable, stop_timeout=10)
    if args.service == 'database':
        if args.health:
            return int(postgres_problem() is not None)
        return supervise('database', ['/usr/local/bin/docker-entrypoint.sh','postgres',
                                      '-c','log_line_prefix=%m [%p] [%e] '], postgres_problem,
                         stop_signal=signal.SIGINT,stop_timeout=40,decoder=postgres_event)
    if args.health:
        return int(caddy_problem() is not None)
    return supervise('https', ['caddy','run','--config','/etc/caddy/Caddyfile','--adapter','caddyfile'],
                     caddy_problem, stop_timeout=10, decoder=caddy_event)


if __name__ == '__main__':
    sys.exit(main())

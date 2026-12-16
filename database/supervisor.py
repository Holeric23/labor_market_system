"""Independent liveness supervision for a service that is the container's main process."""

from http.client import HTTPException
import logging
import signal
import subprocess
import sys
import threading
import time
from urllib.request import build_opener, ProxyHandler

from database.diagnostics import configure, log_event


CHECK_INTERVAL = 5
STARTUP_GRACE = 300
RECOVERY_GRACE = 90
MIN_RESTART_INTERVAL = 30
logger = logging.getLogger(__name__)


def http_ready(url):
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=2) as response:
            return response.status == 200
    except (OSError, HTTPException):
        return False


def command_ready(command, *, timeout=4, env=None):
    try:
        return subprocess.run(command, env=env, timeout=timeout, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def database_reachable():
    return command_ready([sys.executable, '-c',
                          'from database.connection import connect; c = connect(); c.execute("SELECT 1"); c.close()'])


def _relay(stream, decoder):
    # Keep the native Docker log intact. Only the decoder's metadata reaches the admin journal.
    with stream:
        for line in stream:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            event = decoder(line)
            if event is not None:
                level, operation, details = event
                log_event(logger, operation, level=level, **details)


def _stop_child(child, stop_signal, stop_timeout):
    if child.poll() is not None:
        return
    child.send_signal(stop_signal)
    try:
        child.wait(timeout=stop_timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            log_event(logger, 'Service process did not exit after stop', level=logging.ERROR)


def supervise(component, command, check, *, dependency=None, env=None,
              stop_signal=signal.SIGTERM, stop_timeout=5, decoder=None):
    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    def launch():
        child = subprocess.Popen(command, env=env, stdout=subprocess.PIPE if decoder else None,
                                 stderr=subprocess.STDOUT if decoder else None)
        relay = None
        if decoder:
            relay = threading.Thread(target=_relay, args=(child.stdout, decoder), daemon=True)
            relay.start()
        return child, relay

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    configure(component)
    child, relay = launch()
    started = time.monotonic()
    was_ready = False
    unhealthy_since = None
    previous_problem = None
    database_recovery_until = 0
    log_event(logger, 'Service process started')
    try:
        while not stopping:
            exit_code = child.poll()
            failure = 'process_exited' if exit_code is not None else check()
            dependency_down = bool(failure and dependency and not dependency())
            now = time.monotonic()
            if not dependency_down and previous_problem == 'database_unavailable':
                database_recovery_until = now + RECOVERY_GRACE
            if dependency_down:
                failure = 'database_unavailable'
                unhealthy_since = None
            elif exit_code is not None and now < database_recovery_until and not stopping:
                # PostgreSQL may have dropped the child's advisory lock or other live connections.
                # Reconnect by starting the child here, while keeping only the database restart visible to Docker.
                log_event(logger, 'Service process restarted after database recovered', exit_code=exit_code)
                if relay:
                    relay.join(timeout=2)
                child, relay = launch()
                started = now
                was_ready = False
                previous_problem = None
                database_recovery_until = 0
                continue
            elif failure is None:
                if not was_ready or previous_problem:
                    log_event(logger, 'Service recovered' if was_ready else 'Service ready')
                was_ready = True
                unhealthy_since = None
            elif unhealthy_since is None:
                unhealthy_since = now

            if failure and failure != previous_problem:
                if failure == 'process_exited':
                    log_event(logger, 'Service process exited', level=logging.ERROR, exit_code=exit_code)
                elif was_ready or dependency_down:
                    log_event(logger, 'Service health check failed', level=logging.WARNING, reason=failure)

            if failure and not dependency_down and not stopping:
                if exit_code is not None and now - started >= MIN_RESTART_INTERVAL:
                    return 1
                grace = RECOVERY_GRACE if was_ready else STARTUP_GRACE
                if now - unhealthy_since >= grace:
                    log_event(logger, 'Watchdog requested a restart', level=logging.ERROR, reason=failure)
                    return 1
            previous_problem = failure
            time.sleep(CHECK_INTERVAL)
        return 0
    finally:
        _stop_child(child, stop_signal, stop_timeout)
        if relay:
            relay.join(timeout=2)

"""Allowlisted operational events for stdout and a bounded on-disk journal."""
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import traceback


COMPONENTS = {
    'bot': 'Бот и админка', 'bot_watch': 'Контроль бота',
    'parser': 'Парсер', 'supervisor': 'Контроль парсера',
    'database': 'PostgreSQL', 'https': 'Caddy',
}
LEVELS = {'INFO': 'Информация', 'WARNING': 'Предупреждение', 'ERROR': 'Ошибка'}
FILE_SIZE = 256 * 1024
BACKUPS = 2
DISPLAY_LIMIT = 500


def _directory():
    value = os.environ.get('DIAGNOSTICS_DIR')
    return Path(value) if value else None


class _JournalFormatter(logging.Formatter):
    def format(self, record):
        entry = dict(record.diagnostic)
        entry.update(time=datetime.fromtimestamp(record.created, timezone.utc).isoformat(), level=record.levelname)
        return json.dumps(entry, ensure_ascii=False)


def configure(component):
    directory = _directory()
    if directory is None:
        return
    if component not in COMPONENTS:
        raise ValueError('Unknown diagnostic component')
    root = logging.getLogger()
    if any(getattr(handler, 'diagnostic_component', None) == component for handler in root.handlers):
        return
    try:
        handler = RotatingFileHandler(directory / f'{component}.jsonl', maxBytes=FILE_SIZE,
                                      backupCount=BACKUPS, encoding='utf-8')
    except OSError:
        root.warning('Diagnostic journal is unavailable: component=%s', component)
        return
    handler.diagnostic_component = component
    handler.setFormatter(_JournalFormatter())
    handler.addFilter(lambda record: hasattr(record, 'diagnostic'))
    root.addHandler(handler)


def log_event(logger, operation, *, level=logging.INFO, **details):
    # Callers pass only application-authored descriptions and explicitly selected metadata.
    event = {'operation': operation, **details}
    summary = ' '.join(f'{key}={value}' for key, value in details.items())
    logger.log(level, '%s%s', operation, ': '+summary if summary else '', extra={'diagnostic': event})


def log_error(logger, operation, exc, *, level=logging.ERROR, **details):
    frames = traceback.extract_tb(exc.__traceback__)
    location = ' -> '.join(f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}' for frame in frames[-10:])
    log_event(logger, operation, level=level, error=type(exc).__name__, location=location or 'unknown', **details)


def recent(component='', level=''):
    directory = _directory()
    if directory is None:
        return []
    entries = []
    for service in (component,) if component else COMPONENTS:
        for suffix in ('', *(f'.{number}' for number in range(1, BACKUPS+1))):
            try:
                with (directory / f'{service}.jsonl{suffix}').open('rb') as journal:
                    lines = journal.read(FILE_SIZE).splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict) and isinstance(event.get('time'), str) and (not level or event.get('level') == level):
                    entries.append({**event, 'component': service})
    entries.sort(key=lambda event: event['time'], reverse=True)
    return entries[:DISPLAY_LIMIT]

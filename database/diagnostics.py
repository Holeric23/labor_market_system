"""Exception locations without exception text, source lines or local values."""
import logging
from pathlib import Path
import traceback


def log_error(logger, operation, exc, *, level=logging.ERROR):
    frames = traceback.extract_tb(exc.__traceback__)
    location = ' -> '.join(f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}' for frame in frames)
    logger.log(level,'%s: error=%s location=%s',operation,type(exc).__name__,location or 'unknown')

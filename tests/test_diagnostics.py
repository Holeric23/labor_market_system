import asyncio
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from bot.config import Settings
from bot.miniapp.app import create_app
from bot.telegram import AvailabilityMiddleware
from database.diagnostics import log_error


def test_safe_error_has_location_but_no_exception_data(caplog):
    try:
        raise RuntimeError('private-token-and-password')
    except RuntimeError as exc:
        log_error(logging.getLogger('test'),'Operation failed',exc)
    assert 'RuntimeError' in caplog.text and 'test_diagnostics.py:' in caplog.text
    assert 'private-token-and-password' not in caplog.text


def test_panel_unexpected_error_and_http_rejection_are_logged(monkeypatch,caplog):
    from bot.miniapp import sessions
    app=create_app(Settings('',frozenset(),None,('testserver',)))
    with TestClient(app,raise_server_exceptions=False) as client:
        assert client.get('/clients?secret=private-query').status_code==401
        assert 'status=401' in caplog.text and 'private-query' not in caplog.text
        def broken(*args): raise RuntimeError('private-database-url')
        monkeypatch.setattr(sessions,'get',broken)
        assert client.get('/clients').status_code==500
    assert 'Admin request failed' in caplog.text and 'RuntimeError' in caplog.text
    assert 'private-database-url' not in caplog.text


def test_availability_failure_is_logged_and_still_denies_access(caplog):
    class Repository:
        def bot_available(self): raise OSError('private-db-credentials')
    async def handler(*args): pytest.fail('must fail closed')
    middleware=AvailabilityMiddleware(Repository(),frozenset(),None)
    asyncio.run(middleware(handler,SimpleNamespace(),{}))
    assert 'Bot availability lookup failed' in caplog.text
    assert 'OSError' in caplog.text and 'private-db-credentials' not in caplog.text

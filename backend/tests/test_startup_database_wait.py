"""Starting the API must never hang silently on the database (2026-12-05: a Render deploy sat at 'Waiting for application startup' for 13 minutes with no output).
The first connection is tried a few times, each failure is logged with its reason, and in the end the error is raised so the host restarts the service."""
import logging

import pytest

from app import db


class _Conn:
    async def execute(self, *_a, **_k):
        return None


class _Engine:
    def __init__(self, failures: int):
        self.failures, self.calls = failures, 0

    def connect(self):
        engine = self

        class _CM:
            async def __aenter__(self):
                engine.calls += 1
                if engine.calls <= engine.failures:
                    raise OSError("connection timed out")
                return _Conn()

            async def __aexit__(self, *a):
                return False

        return _CM()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def fast(_s):
        return None

    monkeypatch.setattr(db.asyncio, "sleep", fast)


async def test_a_slow_start_is_retried_and_each_failure_is_logged(monkeypatch, caplog):
    engine = _Engine(failures=2)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    caplog.set_level(logging.WARNING)
    await db.wait_for_database()
    assert engine.calls == 3
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "attempt 1/4" in text and "attempt 2/4" in text and "OSError" in text and "database ready" in text


async def test_a_database_that_never_answers_ends_in_an_error_not_a_hang(monkeypatch):
    engine = _Engine(failures=99)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    with pytest.raises(OSError):
        await db.wait_for_database()
    assert engine.calls == 4

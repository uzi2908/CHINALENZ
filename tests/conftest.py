"""Shared by all tests."""
import time

import itsdangerous
import pytest

_start, _steady = int(time.time()), time.monotonic()


@pytest.fixture(autouse=True)
def steady_clock(monkeypatch):
    """Some computers set their clock back a second now and then. A sign-in cookie from "the future" is refused,
    so tests failed by chance. Here cookies are dated by a clock that only moves forward."""
    monkeypatch.setattr(itsdangerous.TimestampSigner, "get_timestamp", lambda self: _start + int(time.monotonic() - _steady))

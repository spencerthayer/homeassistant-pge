"""Recorder suite uses the homeassistant pytest plugin enabled via CLI:

`.venv/bin/python -m pytest tests/recorder -p homeassistant -o addopts= -q`
"""

from __future__ import annotations

import asyncio
import threading

import pytest
from homeassistant.core import HomeAssistant


@pytest.fixture
def off_loop_event_sets(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record unsafe Event.set calls and deliver them on the event loop.

    In asyncio debug mode a cross-thread set can raise inside the recorder
    and leave the waiter stuck during teardown. Delivering it safely lets
    the test report the offending thread and shut down normally.
    """
    original = asyncio.Event.set
    calls: list[str] = []

    def checked_set(event: asyncio.Event) -> None:
        if threading.get_ident() == hass.loop_thread_id:
            original(event)
            return
        calls.append(f"asyncio.Event.set() on thread {threading.current_thread().name}")
        hass.loop.call_soon_threadsafe(original, event)

    monkeypatch.setattr(asyncio.Event, "set", checked_set)
    return calls

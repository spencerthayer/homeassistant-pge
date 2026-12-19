"""Exercise statistics cleanup callbacks on Home Assistant's recorder thread."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_block_recorder,
    async_wait_recording_done,
)

from custom_components.pge_energy.billing_statistics import (
    _MONETARY_MEAN_ENTITY_SUFFIXES,
    async_cleanup_orphaned_billing_entity_mirrors,
    async_clear_bill_avg_temp_entity_statistics,
)
from custom_components.pge_energy.const import DOMAIN, ENTITY_UNIQUE_BILL_AVG_TEMPERATURE
from custom_components.pge_energy.statistics import async_clear_entry_statistics
from custom_components.pge_energy.store import ImportStoreData

ACCOUNT_KEY = "wakeupkey0000000"
ENTRY_ID = "wakeup_entry"
# Far below the clean-ups' own 60-second timeout, far above a healthy run.
WAKE_DEADLINE = 5.0


def _register_sensor(hass: HomeAssistant, suffix: str) -> None:
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, f"{ACCOUNT_KEY}_{suffix}")


async def _entry_statistics(hass: HomeAssistant) -> bool:
    return await async_clear_entry_statistics(hass, ACCOUNT_KEY)


async def _billing_mirrors(hass: HomeAssistant) -> bool:
    for suffix in _MONETARY_MEAN_ENTITY_SUFFIXES:
        _register_sensor(hass, suffix)
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    result = await async_cleanup_orphaned_billing_entity_mirrors(
        hass, entry_id=ENTRY_ID, account_key=ACCOUNT_KEY, store=store
    )
    assert store.billing_mirror_cleanup_done is True
    return result


async def _bill_avg_temperature(hass: HomeAssistant) -> bool:
    _register_sensor(hass, ENTITY_UNIQUE_BILL_AVG_TEMPERATURE)
    store = ImportStoreData(account_key=ACCOUNT_KEY)
    result = await async_clear_bill_avg_temp_entity_statistics(
        hass, entry_id=ENTRY_ID, account_key=ACCOUNT_KEY, store=store
    )
    assert store.bill_avg_temp_mirror_cleanup_done is True
    return result


@pytest.mark.parametrize(
    "clean_up",
    [_entry_statistics, _billing_mirrors, _bill_avg_temperature],
    ids=["entry_statistics", "billing_mirrors", "bill_avg_temperature"],
)
async def test_recorder_on_done_wakes_the_waiting_task(
    recorder_mock: Any,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    off_loop_event_sets: list[str],
    clean_up: Callable[[HomeAssistant], Awaitable[bool]],
) -> None:
    await async_wait_recording_done(hass)
    caplog.set_level(logging.WARNING)

    # Let the cleanup start waiting before the recorder runs on_done.
    recorder = get_instance(hass)
    await async_block_recorder(hass, 0.2)
    with patch.object(recorder, "async_clear_statistics", wraps=recorder.async_clear_statistics) as clear:
        async with asyncio.timeout(WAKE_DEADLINE):
            assert await clean_up(hass) is True
        # Missing entities also return success without submitting a clear.
        clear.assert_called_once()
        assert callable(clear.call_args.kwargs["on_done"])
    await async_wait_recording_done(hass)
    assert off_loop_event_sets == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text

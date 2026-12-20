from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import date, datetime

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later

from .api import PGEApiClient
from .api_host import apply_configured_host, forget_resolver
from .auth import PGEAuthManager
from .backfill import async_backfill_range, async_fetch_hourly_day
from .billing_statistics import (
    async_cleanup_orphaned_billing_entity_mirrors,
    async_clear_bill_avg_temp_entity_statistics,
)
from .billing_sync import async_run_billing_sync
from .const import (
    AUTH_MODE_CREDENTIAL,
    BACKFILL_CANCEL_GRACE,
    BACKFILL_STALL_POLL_SECONDS,
    BACKFILL_STALL_TIMEOUT,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_KEY,
    CONF_API_HOST,
    CONF_AUTH_MODE,
    CONF_AUTO_BACKFILL,
    CONF_BEARER_TOKEN,
    CONF_CAPTURE_GRAPHQL_DIAGNOSTICS,
    CONF_EMAIL,
    CONF_ENCRYPTED_ACCOUNT_NUMBER,
    CONF_ENCRYPTED_PERSON_ID,
    CONF_ENCRYPTED_PREMISE_ID,
    CONF_ENCRYPTED_SA_ID,
    CONF_INCLUDE_COST,
    CONF_PASSWORD,
    CONF_REFRESH_CREDENTIAL,
    CONF_TOKEN_EXPIRES_AT,
    DEFAULT_AUTO_BACKFILL,
    DEFAULT_CAPTURE_GRAPHQL_DIAGNOSTICS,
    DEFAULT_INCLUDE_COST,
    DOMAIN,
    PLATFORMS,
    SYNC_PHASE_HOURLY,
    SYNC_STATUS_BACKFILLING,
)
from .coordinator import PGECoordinator, clear_refresh_admission
from .day_validation import clip_hourly_to_local_day, is_invalid_closed_day, validate_hourly_day
from .device_lookup import async_device_for_entry
from .options import (
    get_entry_option,
    history_incomplete,
    history_window_datetimes,
    pge_display_name,
    resolve_history_bounds,
)
from .panel import async_setup_panel, async_teardown_panel
from .ptr_events import validate_ptr_event_window
from .statistics import (
    async_clear_entry_statistics,
    async_import_with_baseline,
    async_migrate_signed_usage_split,
    setup_statistics_sensors,
)
from .store import (
    async_flush_import_state,
    async_save_import_state,
    clear_retired_import_object,
    discard_store_cache,
)
from .tariff_updater import TariffUpdaterCoordinator
from .time_util import iter_local_days, today_local
from .websocket import async_setup_websocket

_LOGGER = logging.getLogger(__name__)

type PGEConfigEntry = ConfigEntry[PGECoordinator]

# Generation of the update listener that is allowed to reload this entry.
# A queued listener from a previous setup sees a mismatched generation and returns.
_UPDATE_LISTENER_GENERATION: dict[str, int] = {}
_POST_SETUP_RESUMES: dict[str, Callable[[], None]] = {}
_RELOAD_GUARD_STOP = f"{DOMAIN}_reload_guard_stop"


def _cancel_post_setup_resume(entry_id: str) -> None:
    unsub = _POST_SETUP_RESUMES.pop(entry_id, None)
    if unsub is not None:
        unsub()


def _schedule_post_setup_resume(hass: HomeAssistant, entry_id: str, delay: float) -> None:
    """One deferred post-setup per entry. A newer reload replaces the timer."""
    _cancel_post_setup_resume(entry_id)

    async def _resume(_now: datetime) -> None:
        _POST_SETUP_RESUMES.pop(entry_id, None)
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None or coordinator.retired:
            return
        entry = coordinator.entry
        task = entry.async_create_background_task(
            hass,
            _async_post_setup_body(hass, entry, coordinator),
            name=f"{DOMAIN}_post_setup_{entry_id[:8]}",
        )
        coordinator.bind_post_setup_task(task)

    _POST_SETUP_RESUMES[entry_id] = async_call_later(hass, max(delay, 0.0), _resume)


def _install_reload_guard_stop(hass: HomeAssistant) -> None:
    if hass.data.get(_RELOAD_GUARD_STOP):
        return
    hass.data[_RELOAD_GUARD_STOP] = True

    async def _stop(_event: Event) -> None:
        for entry_id in list(_POST_SETUP_RESUMES):
            _cancel_post_setup_resume(entry_id)
        clear_refresh_admission()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop)


def _attach_update_listener(entry: PGEConfigEntry) -> None:
    """Reload only when options change. Token writes touch entry data and do not."""
    generation = _UPDATE_LISTENER_GENERATION.get(entry.entry_id, 0) + 1
    _UPDATE_LISTENER_GENERATION[entry.entry_id] = generation
    seen_options = dict(entry.options)

    async def _listener(hass: HomeAssistant, updated: PGEConfigEntry) -> None:
        nonlocal seen_options
        if _UPDATE_LISTENER_GENERATION.get(updated.entry_id) != generation:
            return
        current = dict(updated.options)
        if current == seen_options:
            return
        # Advance before the await so a second queued callback cannot reload again.
        seen_options = current
        await hass.config_entries.async_reload(updated.entry_id)

    entry.async_on_unload(entry.add_update_listener(_listener))

    def _retire_generation() -> None:
        if _UPDATE_LISTENER_GENERATION.get(entry.entry_id) == generation:
            _UPDATE_LISTENER_GENERATION[entry.entry_id] = generation + 1

    entry.async_on_unload(_retire_generation)


BACKFILL_SCHEMA = vol.Schema(
    {
        vol.Required("entry_id"): cv.string,
        vol.Required("start_date"): str,
        vol.Required("end_date"): str,
    }
)

ENTRY_SCHEMA = vol.Schema(
    {
        vol.Required("entry_id"): cv.string,
    }
)

DOWNLOAD_BILL_PDF_SCHEMA = vol.Schema(
    {
        vol.Required("entry_id"): cv.string,
        vol.Required("bill_date"): cv.string,
        vol.Optional("form"): vol.In({"detailed", "simplified"}),
        vol.Optional("force", default=False): cv.boolean,
    }
)

REPARSE_BILL_PDFS_SCHEMA = vol.Schema(
    {
        vol.Required("entry_id"): cv.string,
        vol.Optional("bill_date"): cv.string,
    }
)

SET_PTR_EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("entry_id"): cv.string,
        vol.Required("start_date"): cv.string,
        vol.Required("end_date"): cv.string,
        vol.Optional("label", default=""): cv.string,
    }
)


def _parse_expires_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


async def async_setup_entry(hass: HomeAssistant, entry: PGEConfigEntry) -> bool:
    token = entry.data.get(CONF_BEARER_TOKEN, "")
    encrypted_person_id = entry.data[CONF_ENCRYPTED_PERSON_ID]
    account_id = entry.data[CONF_ACCOUNT_ID]
    account_key = entry.data.get(CONF_ACCOUNT_KEY)
    auth_mode = entry.data.get(CONF_AUTH_MODE, AUTH_MODE_CREDENTIAL)

    auth_manager = PGEAuthManager(
        token=token,
        encrypted_person_id=encrypted_person_id,
        account_id=account_id,
        account_key=account_key,
        email=entry.data.get(CONF_EMAIL),
        password=entry.data.get(CONF_PASSWORD),
        refresh_credential=entry.data.get(CONF_REFRESH_CREDENTIAL),
        auth_mode=auth_mode,
        token_expires_at=_parse_expires_at(entry.data.get(CONF_TOKEN_EXPIRES_AT)),
        encrypted_account_number=entry.data.get(CONF_ENCRYPTED_ACCOUNT_NUMBER),
        encrypted_premise_id=entry.data.get(CONF_ENCRYPTED_PREMISE_ID),
        encrypted_sa_id=entry.data.get(CONF_ENCRYPTED_SA_ID),
        hass=hass,
    )

    # Persist immutable account_key on first run / migration.
    if CONF_ACCOUNT_KEY not in entry.data:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_ACCOUNT_KEY: auth_manager.account_key},
        )

    desired_title = pge_display_name(account_id)
    if entry.title != desired_title:
        hass.config_entries.async_update_entry(entry, title=desired_title)

    resolver = apply_configured_host(get_entry_option(entry, CONF_API_HOST, None), entry.entry_id)
    auth_manager.host_resolver = resolver

    session = aiohttp_client.async_get_clientsession(hass)
    client = PGEApiClient(
        session,
        auth_manager=auth_manager,
        host_resolver=resolver,
        capture_graphql_diagnostics=bool(
            get_entry_option(
                entry,
                CONF_CAPTURE_GRAPHQL_DIAGNOSTICS,
                DEFAULT_CAPTURE_GRAPHQL_DIAGNOSTICS,
            )
        ),
    )

    coordinator = PGECoordinator(hass, entry, auth_manager, client)
    try:
        await coordinator.async_load_store()
    except TimeoutError as exc:
        # A parked import-state write is still draining on slow storage: retry
        # setup rather than hydrating stale checkpoint data mid-write.
        raise ConfigEntryNotReady("PGE import state write still draining on slow storage") from exc

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    setup_statistics_sensors(hass, coordinator.account_key)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    device_registry = dr.async_get(hass)
    device = async_device_for_entry(hass, entry.entry_id, coordinator.account_key)
    if device is not None and device.name_by_user is None and device.name != desired_title:
        device_registry.async_update_device(device.id, name=desired_title)

    _attach_update_listener(entry)
    _install_reload_guard_stop(hass)

    if not hass.services.has_service(DOMAIN, "refresh"):
        _async_setup_services(hass)

    async_setup_websocket(hass)
    await async_setup_panel(hass)

    # Domain-global tariff updater (shared by all PGE entries).
    tariff_key = f"{DOMAIN}_tariff_updater"
    tariff_coord = hass.data.get(DOMAIN, {}).get(tariff_key)
    if tariff_coord is None:
        tariff_coord = TariffUpdaterCoordinator(hass)
        hass.data[DOMAIN][tariff_key] = tariff_coord
    await tariff_coord.async_start(entry)

    # Never await PGE network / recorder drains inside async_setup_entry —
    # that deadlocks HA bootstrap (entry waits on I/O; bootstrap waits on entry).
    # The task is owned by the config entry so unload cancels it with the entry.
    task = entry.async_create_background_task(
        hass,
        _async_post_setup_body(hass, entry, coordinator),
        name=f"{DOMAIN}_post_setup_{entry.entry_id[:8]}",
    )
    coordinator.bind_post_setup_task(task)

    return True


async def _async_maybe_start_auto_backfill(
    hass: HomeAssistant,
    entry: PGEConfigEntry,
    coordinator: PGECoordinator,
) -> None:
    """Kick tiered history sync when auto_backfill is on and history is incomplete."""
    if not bool(get_entry_option(entry, CONF_AUTO_BACKFILL, DEFAULT_AUTO_BACKFILL)):
        return
    start_day, end_day = resolve_history_bounds(entry)
    if not history_incomplete(start_day, end_day, coordinator.import_store.completed_local_dates):
        return
    if not coordinator.try_reserve_backfill():
        return
    start, end = history_window_datetimes(start_day, end_day)
    _LOGGER.info(
        "Auto backfill starting for %s (%s .. %s)",
        coordinator.account_key[:8],
        start_day.isoformat(),
        end_day.isoformat(),
    )
    _start_backfill_task(
        hass,
        entry.entry_id,
        coordinator,
        coroutine=_async_backfill_with_watchdog(hass, entry.entry_id, coordinator, start, end),
        name_suffix="auto",
    )


def _start_backfill_task(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    *,
    coroutine,
    name_suffix: str,
) -> None:
    """Launch a long-lived backfill as a background task (never tracked by block_till_done)."""
    # Reset the stall heartbeat up front: a stale timestamp from an earlier job would
    # otherwise let the watchdog abort this one on its first tick.
    coordinator.note_backfill_activity()
    task = hass.async_create_background_task(
        coroutine,
        name=f"{DOMAIN}_backfill_{name_suffix}_{entry_id[:8]}",
        eager_start=False,
    )
    coordinator.set_backfill_task(task)


def _coordinator_for_entry(hass: HomeAssistant, entry_id: str) -> PGECoordinator | None:
    return hass.data.get(DOMAIN, {}).get(entry_id)


def async_device_progress_path(hass: HomeAssistant, entry_id: str, account_key: str) -> str | None:
    """Return `/config/devices/device/<id>` for the PGE device, if registered."""
    device = async_device_for_entry(hass, entry_id, account_key)
    if device is None:
        return None
    return f"/config/devices/device/{device.id}"


async def async_notify_sync_started(
    hass: HomeAssistant,
    *,
    entry_id: str,
    account_id: str,
    account_key: str,
    kind: str,
) -> str | None:
    """Create a persistent notification with a device deep link. Return the path."""
    path = async_device_progress_path(hass, entry_id, account_key)
    link = f"[View progress]({path})" if path else "Open the PGE device to view progress."
    persistent_notification.async_create(
        hass,
        f"A {kind} job is running. {link}",
        title=f"PGE {account_id} sync started",
        notification_id=f"{DOMAIN}_sync_{account_key}",
    )
    return path


async def async_start_manual_refresh(hass: HomeAssistant, entry_id: str) -> str | None:
    """Start a tracked correction-window refresh. Return error reason or None."""
    coordinator = _coordinator_for_entry(hass, entry_id)
    if coordinator is None:
        return "unknown_entry"
    if coordinator.sync_job_in_progress:
        return "busy"
    await coordinator.async_start_refresh_job()
    await async_notify_sync_started(
        hass,
        entry_id=entry_id,
        account_id=coordinator.account_id,
        account_key=coordinator.account_key,
        kind="refresh",
    )
    return None


async def async_start_history_backfill(hass: HomeAssistant, entry_id: str) -> str | None:
    """Start tiered backfill using Sync settings history bounds. Return error or None."""
    coordinator = _coordinator_for_entry(hass, entry_id)
    if coordinator is None:
        return "unknown_entry"
    if coordinator.sync_job_in_progress:
        return "busy"
    if not coordinator.try_reserve_backfill():
        return "busy"

    entry = coordinator.entry
    start_day, end_day = resolve_history_bounds(entry)
    start, end = history_window_datetimes(start_day, end_day)
    incomplete = [
        d
        for d in iter_local_days(start, end)
        if d != today_local() and d.isoformat() not in coordinator.import_store.completed_local_dates
    ]
    coordinator.begin_sync_job(
        status=SYNC_STATUS_BACKFILLING,
        phase=SYNC_PHASE_HOURLY,
        total=len(incomplete),
        message=f"Hourly 0/{len(incomplete)}",
    )
    await coordinator.async_persist_sync_progress()
    _start_backfill_task(
        hass,
        entry_id,
        coordinator,
        coroutine=_async_backfill_with_watchdog(hass, entry_id, coordinator, start, end),
        name_suffix="manual",
    )
    await async_notify_sync_started(
        hass,
        entry_id=entry_id,
        account_id=coordinator.account_id,
        account_key=coordinator.account_key,
        kind="backfill",
    )
    return None


def _async_setup_services(hass: HomeAssistant) -> None:
    async def async_refresh(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        if entry_id:
            err = await async_start_manual_refresh(hass, entry_id)
            if err == "busy":
                _LOGGER.warning("Refresh already in progress for %s", entry_id)
            elif err == "unknown_entry":
                _LOGGER.error("Unknown entry_id for refresh: %s", entry_id)
            return
        for eid, coordinator in list(hass.data.get(DOMAIN, {}).items()):
            if coordinator.sync_job_in_progress:
                continue
            await async_start_manual_refresh(hass, eid)

    async def async_backfill(call: ServiceCall) -> None:
        entry_id = call.data["entry_id"]
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            _LOGGER.error("Unknown entry_id for backfill: %s", entry_id)
            return
        if coordinator.sync_job_in_progress or not coordinator.try_reserve_backfill():
            _LOGGER.warning("Backfill already in progress for %s", entry_id)
            return

        start = datetime.fromisoformat(call.data["start_date"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(call.data["end_date"].replace("Z", "+00:00"))
        if start >= end:
            coordinator.release_backfill_reservation()
            _LOGGER.error("backfill: start_date must be before end_date")
            return

        incomplete = [
            d
            for d in iter_local_days(start, end)
            if d != today_local() and d.isoformat() not in coordinator.import_store.completed_local_dates
        ]
        coordinator.begin_sync_job(
            status=SYNC_STATUS_BACKFILLING,
            phase=SYNC_PHASE_HOURLY,
            total=len(incomplete),
            message=f"Hourly 0/{len(incomplete)}",
        )
        await coordinator.async_persist_sync_progress()
        _start_backfill_task(
            hass,
            entry_id,
            coordinator,
            coroutine=_async_backfill_with_watchdog(hass, entry_id, coordinator, start, end),
            name_suffix="service",
        )
        await async_notify_sync_started(
            hass,
            entry_id=entry_id,
            account_id=coordinator.account_id,
            account_key=coordinator.account_key,
            kind="backfill",
        )

    async def async_retry_failed(call: ServiceCall) -> None:
        entry_id = call.data["entry_id"]
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            return
        if coordinator.backfill_in_progress:
            _LOGGER.error("Cannot retry while backfill is running for %s", entry_id)
            return
        await _async_retry_failed_ranges(hass, coordinator)

    async def async_reset_checkpoint(call: ServiceCall) -> None:
        entry_id = call.data["entry_id"]
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            return
        try:
            await coordinator.async_reset_checkpoint()
        except Exception as exc:
            _LOGGER.error("reset_import_checkpoint failed: %s", exc)
            return
        _LOGGER.info("Import checkpoint reset for %s", coordinator.account_key)

    async def async_download_bill_pdf(call: ServiceCall) -> None:
        from homeassistant.exceptions import HomeAssistantError

        from .bill_pdf_sync import async_sync_bill_pdfs

        entry_id = call.data["entry_id"]
        bill_date = str(call.data["bill_date"])
        force = bool(call.data.get("force", False))
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            raise HomeAssistantError("Config entry not found")
        if bill_date not in coordinator.import_store.bill_pdf_index:
            raise HomeAssistantError(f"Unknown bill date: {bill_date}")
        try:
            await async_sync_bill_pdfs(
                hass,
                coordinator,
                extra_bill_dates={bill_date},
                force_bill_dates={bill_date} if force else None,
            )
        except Exception as exc:
            raise HomeAssistantError(f"Bill PDF download failed: {exc.__class__.__name__}") from exc

    async def async_reparse_bill_pdfs(call: ServiceCall) -> None:
        from homeassistant.exceptions import HomeAssistantError

        from .bill_pdf_sync import async_reparse_bill_pdfs

        entry_id = call.data["entry_id"]
        bill_date = call.data.get("bill_date")
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            raise HomeAssistantError("Config entry not found")
        try:
            await async_reparse_bill_pdfs(
                hass,
                coordinator,
                bill_date=str(bill_date) if bill_date else None,
            )
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc
        except Exception as exc:
            raise HomeAssistantError(f"Bill PDF reparse failed: {exc.__class__.__name__}") from exc

    async def async_set_ptr_event(call: ServiceCall) -> None:
        from homeassistant.exceptions import HomeAssistantError

        entry_id = call.data["entry_id"]
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            raise HomeAssistantError("Config entry not found")
        start_raw = str(call.data["start_date"])
        end_raw = str(call.data["end_date"])
        label = str(call.data.get("label", ""))
        start, end = validate_ptr_event_window(start_raw, end_raw)
        if start is None or end is None:
            raise HomeAssistantError(
                "Invalid PTR event window: end must be after start, duration 1-8 hours, "
                "and start not more than 7 days in the past."
            )
        store = coordinator.import_store
        store.ptr_scheduled_event = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "label": label,
        }
        await coordinator.async_persist_sensor_snapshots()
        await coordinator.ptr.async_refresh()

    async def async_clear_ptr_event(call: ServiceCall) -> None:
        from homeassistant.exceptions import HomeAssistantError

        entry_id = call.data["entry_id"]
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            raise HomeAssistantError("Config entry not found")
        coordinator.import_store.ptr_scheduled_event = None
        await coordinator.async_persist_sensor_snapshots()
        await coordinator.ptr.async_refresh()

    async def async_acknowledge_ptr_event(call: ServiceCall) -> None:
        from homeassistant.exceptions import HomeAssistantError

        entry_id = call.data["entry_id"]
        coordinator = _coordinator_for_entry(hass, entry_id)
        if coordinator is None:
            raise HomeAssistantError("Config entry not found")
        await coordinator.ptr.async_acknowledge_detection()

    hass.services.async_register(DOMAIN, "refresh", async_refresh)
    hass.services.async_register(DOMAIN, "backfill", async_backfill, BACKFILL_SCHEMA)
    hass.services.async_register(DOMAIN, "retry_failed_ranges", async_retry_failed, ENTRY_SCHEMA)
    hass.services.async_register(DOMAIN, "reset_import_checkpoint", async_reset_checkpoint, ENTRY_SCHEMA)
    hass.services.async_register(DOMAIN, "download_bill_pdf", async_download_bill_pdf, DOWNLOAD_BILL_PDF_SCHEMA)
    hass.services.async_register(DOMAIN, "reparse_bill_pdfs", async_reparse_bill_pdfs, REPARSE_BILL_PDFS_SCHEMA)
    hass.services.async_register(DOMAIN, "set_ptr_event", async_set_ptr_event, SET_PTR_EVENT_SCHEMA)
    hass.services.async_register(DOMAIN, "clear_ptr_event", async_clear_ptr_event, ENTRY_SCHEMA)
    hass.services.async_register(DOMAIN, "acknowledge_ptr_event", async_acknowledge_ptr_event, ENTRY_SCHEMA)


async def _async_resume_backfill(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
) -> None:
    store = coordinator.import_store
    if not store.target_start or not store.target_end:
        coordinator.release_backfill_reservation()
        coordinator.set_backfill_task(None, generation=coordinator.backfill_generation)
        return
    start = datetime.fromisoformat(store.target_start)
    end = datetime.fromisoformat(store.target_end)
    await _async_backfill_with_watchdog(hass, entry_id, coordinator, start, end)


async def _async_persist_on_teardown(
    hass: HomeAssistant,
    coordinator: PGECoordinator,
    entry_id: str,
    store,
    *,
    generation: int,
) -> None:
    """Best-effort persist during cancel/fail; never raise during HA shutdown.

    Skipped for a stale generation: the ``ImportStoreData`` instance is shared with
    whatever job replaced us, so an orphan must not flush its own view of it.
    """
    if hass.is_stopping or not coordinator.owns_backfill_generation(generation):
        return
    with contextlib.suppress(Exception):
        await async_save_import_state(hass, entry_id, store, critical=False)
    with contextlib.suppress(Exception):
        await coordinator.async_persist_sync_progress()


async def _async_watch_backfill_stall(hass: HomeAssistant, coordinator: PGECoordinator) -> None:
    """Abort (and hard-release) a backfill that stops making progress."""
    while coordinator.backfill_in_progress:
        await asyncio.sleep(BACKFILL_STALL_POLL_SECONDS)
        if not coordinator.backfill_in_progress:
            return
        if not coordinator.progress_stalled(BACKFILL_STALL_TIMEOUT):
            continue
        _LOGGER.error("Backfill made no progress for %s — aborting", BACKFILL_STALL_TIMEOUT)
        coordinator.request_backfill_abort(
            f"Stalled: no progress for {BACKFILL_STALL_TIMEOUT}",
            clear_targets=True,
        )
        await asyncio.sleep(BACKFILL_CANCEL_GRACE)
        if coordinator.backfill_in_progress:
            await coordinator.force_release_backfill("Stalled backfill did not respond to cancel")
        return


async def _async_backfill_with_watchdog(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    start: datetime,
    end: datetime,
) -> None:
    """Run backfill with a sibling progress-stall watchdog."""
    stall_task = hass.async_create_background_task(
        _async_watch_backfill_stall(hass, coordinator),
        name=f"{DOMAIN}_backfill_watchdog_{entry_id[:8]}",
        eager_start=False,
    )
    try:
        await _async_run_backfill(hass, entry_id, coordinator, start, end)
    finally:
        stall_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stall_task


async def _async_run_backfill(
    hass: HomeAssistant,
    entry_id: str,
    coordinator: PGECoordinator,
    start: datetime,
    end: datetime,
) -> None:
    store = coordinator.import_store
    generation = coordinator.backfill_generation
    token = coordinator.bind_backfill_run_generation(generation)
    try:
        try:
            coordinator.set_backfill_state(True, start, end, generation=generation)
            store.target_start = start.isoformat()
            store.target_end = end.isoformat()
            await async_save_import_state(hass, entry_id, store)

            await async_backfill_range(hass, entry_id, coordinator, start, end)
            # Finish the billing ledger + programs alongside history backfill.
            await async_run_billing_sync(hass, coordinator)
        except asyncio.CancelledError:
            reason, clear_targets = coordinator.consume_backfill_abort(generation)
            coordinator.fail_sync_job(reason or "Cancelled")
            # `store` is shared with any successor job — an orphan must not touch it.
            if clear_targets and coordinator.owns_backfill_generation(generation):
                store.target_start = None
                store.target_end = None
            await _async_persist_on_teardown(hass, coordinator, entry_id, store, generation=generation)
            raise
        except Exception as exc:
            _LOGGER.error("Backfill job failed for %s: %s", entry_id[:8], exc)
            coordinator.fail_sync_job(str(exc))
            if coordinator.owns_backfill_generation(generation):
                store.target_start = None
                store.target_end = None
            await _async_persist_on_teardown(hass, coordinator, entry_id, store, generation=generation)
        finally:
            coordinator.set_backfill_state(False, generation=generation)
            coordinator.set_backfill_task(None, generation=generation)
            if not hass.is_stopping:
                # Do not wait for the next 4h grid slot after a long history job.
                await coordinator.async_request_refresh()
    finally:
        coordinator.reset_backfill_run_generation(token)


async def _async_retry_checkpoint_save(hass: HomeAssistant, coordinator: PGECoordinator) -> bool:
    """Durable checkpoint save for retry loops; False when it cannot land.

    Callers must not mutate recorder data after False: without the durable
    ``dirty_from`` marker a crash during import loses boot repair.
    """
    try:
        result = await async_save_import_state(hass, coordinator.entry.entry_id, coordinator.import_store)
    except TimeoutError:
        return False
    return result is not False


async def _async_retry_failed_ranges(
    hass: HomeAssistant,
    coordinator: PGECoordinator,
) -> None:
    store = coordinator.import_store
    failed = list(store.failed_local_dates)
    if not failed:
        _LOGGER.info("No failed ranges to retry")
        return

    include_cost = bool(get_entry_option(coordinator.entry, CONF_INCLUDE_COST, DEFAULT_INCLUDE_COST))
    for iso in failed:
        day = date.fromisoformat(iso)
        try:
            _, intervals = await async_fetch_hourly_day(coordinator, day)
            clipped = clip_hourly_to_local_day(day, intervals or [])
            ok_complete, reason = validate_hourly_day(day, clipped, clip_boundary=False)
            if is_invalid_closed_day(ok_complete, reason):
                _LOGGER.warning("Retry day %s still invalid (%s)", iso, reason)
                continue
            import_failed: Exception | None = None
            marker_blocked = False
            if clipped:
                async with coordinator.import_lock:
                    # Rebind to the CURRENT store: a concurrent checkpoint
                    # reset may have replaced it while the network fetch ran.
                    # Mutating/persisting the captured (obsolete) object would
                    # import without a durable marker on the live store.
                    store = coordinator.import_store
                    # A prior importer's hard failure left its recovery marker
                    # unrepaired. Replacing dirty_from here would destroy that
                    # earliest repair boundary — stop retrying until repair
                    # clears it (best-effort below, boot/correction otherwise).
                    if store.dirty_from is not None:
                        marker_blocked = True
                    else:
                        # Crash-recovery transaction under import_lock: set the
                        # marker, land it durably, import, then clear it. A
                        # scheduled correction poll or backfill batch shares this
                        # lock and dirty_from, so holding it end-to-end stops the
                        # other importer from overwriting/clearing this day's
                        # marker between save and clear (boot repair would lose
                        # its boundary). The API fetch above stays lock-free.
                        store.dirty_from = min(iv.start for iv in clipped).isoformat()
                        # Gate on the durable marker: importing without it removes the
                        # boot-repair guarantee on exactly the slow-storage path this
                        # service exists for. The day stays failed for a later retry.
                        if not await _async_retry_checkpoint_save(hass, coordinator):
                            _LOGGER.warning("Retry %s skipped: checkpoint save timed out", iso)
                            # Marker never reached disk — drop the in-memory value so a
                            # later day/completion save cannot persist a phantom dirty_from.
                            store.dirty_from = None
                            continue
                        try:
                            import_result = await async_import_with_baseline(
                                hass,
                                coordinator.account_key,
                                clipped,
                                include_cost=include_cost,
                                account_id=coordinator.account_id,
                            )
                        except Exception as exc:
                            # Marker stays retained (memory + disk): a partial
                            # recorder write may exist. Stop the loop so the next
                            # day's transaction cannot replace this earliest
                            # boundary; best-effort repair runs after release.
                            import_failed = exc
                            _LOGGER.warning("Retry import failed for %s: %s — keeping recovery marker", iso, exc)
                        else:
                            store.dirty_from = None
                            if iso in import_result.cost_failed_days:
                                ok_complete = False
                                if iso not in store.failed_local_dates:
                                    store.failed_local_dates.append(iso)
                            # Land the cleared marker before releasing the lock so the
                            # next importer starts from an on-disk clean boundary.
                            await _async_retry_checkpoint_save(hass, coordinator)
                if marker_blocked or import_failed is not None:
                    # Repair outside the lock (repair takes import_lock itself).
                    # On failure the marker persists and gates every importer
                    # until boot or a correction poll heals it.
                    await coordinator.async_repair_dirty_if_needed()
                    return
            if ok_complete:
                if iso in store.failed_local_dates:
                    store.failed_local_dates.remove(iso)
                if iso not in store.completed_local_dates:
                    store.completed_local_dates.append(iso)
            await _async_retry_checkpoint_save(hass, coordinator)
        except Exception as exc:
            _LOGGER.warning("Retry failed for %s: %s", iso, exc)


async def async_unload_entry(hass: HomeAssistant, entry: PGEConfigEntry) -> bool:
    _cancel_post_setup_resume(entry.entry_id)
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None:
        # Retire before the first await so a still-running post-setup cannot
        # persist a token onto the entry this unload is replacing.
        coordinator.retire()
        coordinator.cancel_post_setup_task()
        await coordinator.async_stop_tod()
        await coordinator.async_stop_ptr()
        await coordinator.async_cancel_backfill()

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if coordinator is not None and not unload_ok:
        coordinator.unretire()
    if unload_ok:
        # Stop domain-global tariff updater after platforms unload successfully.
        tariff_key = f"{DOMAIN}_tariff_updater"
        tariff_coord = hass.data.get(DOMAIN, {}).get(tariff_key)
        if tariff_coord is not None:
            await tariff_coord.async_stop(entry)
        with contextlib.suppress(Exception):
            # Land any coalesced write before the store cache is dropped.
            await async_flush_import_state(hass, entry.entry_id, allow_retired=True)
        discard_store_cache(entry.entry_id)
        forget_resolver(entry.entry_id)
        hass.data[DOMAIN].pop(entry.entry_id, None)
        remaining = [key for key, value in hass.data.get(DOMAIN, {}).items() if isinstance(value, PGECoordinator)]
        if not remaining:
            # Clean up domain-global tariff updater when last entry unloads.
            tariff_coord = hass.data.get(DOMAIN, {}).get(tariff_key)
            if tariff_coord is not None:
                hass.data[DOMAIN].pop(tariff_key, None)
            hass.data.pop(DOMAIN, None)
            async_teardown_panel(hass)
            if hass.services.has_service(DOMAIN, "refresh"):
                hass.services.async_remove(DOMAIN, "refresh")
                hass.services.async_remove(DOMAIN, "backfill")
                hass.services.async_remove(DOMAIN, "retry_failed_ranges")
                hass.services.async_remove(DOMAIN, "reset_import_checkpoint")
            if hass.services.has_service(DOMAIN, "refresh_tariffs"):
                hass.services.async_remove(DOMAIN, "refresh_tariffs")
            for service in (
                "set_ptr_event",
                "clear_ptr_event",
                "acknowledge_ptr_event",
                "download_bill_pdf",
                "reparse_bill_pdfs",
            ):
                if hass.services.has_service(DOMAIN, service):
                    hass.services.async_remove(DOMAIN, service)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Purge this entry's external statistics so delete/re-add does not orphan history."""
    _cancel_post_setup_resume(entry.entry_id)
    clear_refresh_admission(entry.entry_id)
    clear_retired_import_object(entry.entry_id)
    _UPDATE_LISTENER_GENERATION.pop(entry.entry_id, None)
    account_key = entry.data.get(CONF_ACCOUNT_KEY)
    if not account_key:
        return
    await async_clear_entry_statistics(hass, str(account_key))


async def _async_post_setup_refresh(entry: PGEConfigEntry, coordinator: PGECoordinator) -> None:
    """Refresh usage for post-setup.

    ``async_config_entry_first_refresh`` is legal only while the entry is
    ``SETUP_IN_PROGRESS``. Post-setup is a background task, and a deferred
    resume runs after the entry is loaded, so that path uses a runtime refresh.
    """
    if entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
        await coordinator.async_config_entry_first_refresh()
        return
    await coordinator.async_refresh()
    if isinstance(coordinator.last_exception, ConfigEntryAuthFailed):
        raise coordinator.last_exception


async def _async_post_setup_body(
    hass: HomeAssistant,
    entry: PGEConfigEntry,
    coordinator: PGECoordinator,
) -> None:
    """First refresh, repair, and backfill for one coordinator lifetime."""
    if coordinator.retired:
        return
    if not coordinator.claim_network_refresh():
        delay = coordinator.note_refresh_suppressed()
        _schedule_post_setup_resume(hass, entry.entry_id, delay)
        return
    coordinator._setup_refresh_claimed = True
    try:
        await coordinator.async_start_tod()
        await coordinator.async_start_ptr()
        await _async_post_setup_refresh(entry, coordinator)
    except ConfigEntryAuthFailed:
        _LOGGER.error("PGE authentication failed during initial refresh — update credentials")
        return
    except Exception as exc:
        _LOGGER.error("Failed initial PGE data refresh: %s", exc)
        # Continue to repair/backfill attempts only after a successful refresh.

    if coordinator.retired or coordinator._initial_refresh_suppressed:
        return

    await coordinator.async_repair_dirty_if_needed()
    await coordinator.async_repair_coarse_fine_if_needed()
    await async_cleanup_orphaned_billing_entity_mirrors(
        hass,
        entry_id=entry.entry_id,
        account_key=coordinator.account_key,
        store=coordinator.import_store,
    )
    await async_clear_bill_avg_temp_entity_statistics(
        hass,
        entry_id=entry.entry_id,
        account_key=coordinator.account_key,
        store=coordinator.import_store,
    )
    await async_migrate_signed_usage_split(
        hass,
        coordinator.account_key,
        coordinator.import_store,
        account_id=coordinator.account_id,
        entry_id=entry.entry_id,
    )
    await coordinator.async_refresh_lifetime_totals()
    if (
        coordinator.import_store.target_start
        and coordinator.import_store.target_end
        and coordinator.try_reserve_backfill()
    ):
        _start_backfill_task(
            hass,
            entry.entry_id,
            coordinator,
            coroutine=_async_resume_backfill(hass, entry.entry_id, coordinator),
            name_suffix="resume",
        )
        return
    await _async_maybe_start_auto_backfill(hass, entry, coordinator)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate config entry to add immutable account_key."""
    if entry.version > 2:
        return False

    data = dict(entry.data)
    if CONF_ACCOUNT_KEY not in data:
        auth = PGEAuthManager(
            token=data.get(CONF_BEARER_TOKEN, ""),
            encrypted_person_id=data[CONF_ENCRYPTED_PERSON_ID],
            account_id=data[CONF_ACCOUNT_ID],
        )
        data[CONF_ACCOUNT_KEY] = auth.account_key

    hass.config_entries.async_update_entry(entry, data=data, version=2)
    return True

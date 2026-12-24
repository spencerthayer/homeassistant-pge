# PGE Energy Integration Architecture

## Component Diagram

```mermaid
flowchart TD
  A1["Config flow<br/> (email + password + account number)"]
  A2["Options flow<br/> (Configure)"]
  A1 -->|"one HA entry per PGE account number<br/>unique id pge_account_#lt;id#gt;"| A2

  A2 -->|"Sync settings / credentials"| EntryOptions["entry.options + entry.data"]
  A2 -->|"Panel"| PanelStore["domain Store pge_energy.panel<br/>(integration-wide chrome)"]
  A2 --> PortalAuth[portal_auth]

  PortalAuth --> AuthSnapshot[AuthSnapshot]
  AuthSnapshot --> AuthManager[Auth Manager]
  AuthManager --> HostResolver["API host resolver<br/>(probe, then sticky host)"]
  HostResolver --> PGEAPI["PGE GraphQL API<br/>(resolved origin)"]

  PGEAPI --> PGEUsage["PGE API Client<br/>(usage)"]
  PGEAPI --> PGEBilling[PGEBillingApiClient]

  PGEUsage --> Coordinator["PGE Data Coordinator"]
  PGEBilling --> Coordinator

  Coordinator --> StatsImporter["Statistics importer<br/>(usage + billing dual)"]
  Coordinator --> Sensors["Sensor + binary_sensor<br/>(usage + billing/programs)"]
  Coordinator --> Diagnostics["Diagnostics<br/>(redacted)"]

  StatsImporter --> Recorder["HA Recorder<br/>Energy Dashboard / History / Statistics"]
  PanelStore --> Panel["Panel /pge<br/>(optional sidebar link)"]
  Panel --> Recorder

  Coordinator --> Note["Tiered usage history<br/>(auto_backfill / pge_energy.backfill)<br/>hourly → daily → monthly"]
  Coordinator --> BillingNote["Billing ledger paging<br/>(billing_sync + Store checkpoint; soft-fail)"]
```

## Trust Boundaries

1. **PGE Portal** (external): Login + GraphQL. MFA/CAPTCHA unsupported.
2. **Home Assistant** (trusted): Config entry storage, Store for backfill state, recorder.
3. **Stable `account_key`**: New installs derive an opaque key from the PGE account number so delete/re-add keeps the same `pge_energy:<account_key>_*` statistic ids. Persisted keys survive person-ID/token rotation and are never recomputed from renewable secrets. Entry removal clears that entry's external statistics (see [#10](https://github.com/spencerthayer/homeassistant-pge/issues/10)).
4. **Local CLI / UAT**: Optional `.env` + packaged CLI (`docs/LIVE_TESTING.md`); HA owner login is separate from PGE portal credentials.

## Runtime Flows

### Authentication (production)

1. Setup collects **email + password + account number** (required). Same login may create multiple entries with different account numbers; separate logins each get their own entry.
2. `portal_auth` login (Cognito `USER_PASSWORD_AUTH` → Apigee bearer → `getAccountInfo` defaults merged with `getAccountDetailList` ACTIVE accounts, gated on `accountMeta.totalAccounts`); match the entered account number to discovered accounts (exact or digits-only).
3. Validate with HOURLY yesterday `GetUsageCompare`; persist email, renewal secret (or password fallback), account id, person id, and a stable `account_key` derived from the account number. Best-effort AccountDetail discovery also persists encrypted account / premise / SA ids for programs and ledger. Entry unique id is account-scoped (`pge_account_<id>`). Title/device name: `PGE <accountnum>` (entity ids use the account number; Energy statistic ids use `account_key`).
4. Keep access token in memory; renew under async lock before GraphQL calls (skew before expiry; forced 401 renew+retry on credential mode). Tokens are short-lived — password/refresh re-login may run nearly every sync.
5. Cognito `TooManyRequests` / “Password attempts exceeded” → `PGERateLimitError` with a shared per-email cooldown (no further InitiateAuth while cooling down; no password→refresh amplify; soft-fail retains sensors without reauth UI). Concurrent `force_renew` waiters coalesce onto one login. See [`AUTH_DISCOVERY.md`](AUTH_DISCOVERY.md).
6. Setup and options still reject MFA and CAPTCHA. A runtime poll that hits CAPTCHA stops that attempt, keeps downloaded usage and billing, and does not open a password reauth flow; with nothing retained it raises `UpdateFailed`, not `ConfigEntryAuthFailed`. MFA on a poll still raises `ConfigEntryAuthFailed`, including a usage 401 whose renewal returns MFA while another job holds the login. That path does not open Update credentials through the password soft-fail. Ordinary credential failures request one reauth flow until a successful token resets that debounce. The poll log includes the safe cause and exception class. Usage GraphQL authentication, authorization, and other errors use a fixed category and do not copy server text. This does not add CAPTCHA support and does not identify an earlier outage as a challenge. Manual bearer-token paste is removed (legacy `auth_mode=manual_token` entries may still load until reauth upgrades them).
7. Options → **Update credentials** re-runs login; account number / `account_key` / statistic IDs stay fixed. Reauth is email/password only.

### Options / Configure

Settings → Devices & services → PGE Energy → **Configure** (from any account entry):

1. **Sync settings** — stored in `entry.options` (per account).
2. **Panel** — integration-wide presentation for `/pge`, persisted in domain Store `pge_energy.panel` (not `entry.options`). Fields: `show_sidebar`, `sidebar_title`, `sidebar_icon`, `require_admin`, `default_section`. Save validates → writes Store → serialized remove/register of the panel (`async_apply_panel`); aborts the OptionsFlow without `async_create_entry` so account options, reload, and in-flight sync are untouched. Apply failure rolls back Store + registration when possible. Hiding the sidebar omits chrome (`sidebar_title=None`) but keeps the `/pge` route. Never mutates frontend user-store `sidebar` / `panelOrder` / `hiddenPanels`. Websocket `pge_energy/*` APIs stay `@require_admin` even when `require_admin` is false on the panel.
3. **Update credentials** — updates `entry.data` and reloads the entry.
4. **Manual sync** — starts a background refresh or history backfill (Sync settings bounds); progress on coordinator `SyncProgressSnapshot` + device diagnostic sensors; persistent notification deep-links to the device page (does not reload the entry). Remains available when the sidebar link is hidden.

Polling is `polling_interval` + `polling_interval_unit` (`minutes`|`hours`|`days`) plus `sync_local_time` (`HH:MM:SS`, default **00:00:00** America/Los_Angeles). Default cadence is **every 4 hours** on that clock grid (00:00 / 04:00 / 08:00 / 12:00 / 16:00 / 20:00). Hour and day units align to `sync_local_time`; minute units use a fixed interval (min 15). Legacy options with only a numeric interval (no unit) are treated as minutes.

### Routine Polling

1. Coordinator delay from options (default next configured Pacific sync time; otherwise fixed minutes/hours).
2. `ensure_valid_token()` / renewal-aware fetch.
3. Fetch **correction window** as one PGE-local day per hourly request (re-fetch closed days for estimated→actual / cost corrections). Imports are merge/upsert only — never purge already-downloaded history.
4. Clip hourly rows to `[day_start, day_end)`; validate closed days (including `complete_with_gap` for explicit null-kWh hours); split signed HOURLY rows into non-negative `_consumption` / `_return` / `_cost` / `_compensation` via `usage_direction.split_signed_usage`; suffix-rebuild import under per-entry lock; persist `dirty_from` around writes. Coarse DAILY/MONTHLY rows never invent return/compensation.
5. After each external write, `async_ack_external_statistics` drains the recorder queue and verifies exact `state` values. On mismatch it **re-issues** `async_add_external_statistics` (bounded write attempts) before failing — re-reading alone cannot converge when HA's `import_statistics` dropped the job (SQLAlchemy errors inside `_update_statistics` are swallowed). Persistent mismatch means a dropped write / unhealthy recorder DB, not a benign overwrite (`_update_statistics` always writes `state`/`sum`). Consumption ack failure soft-fails the poll and leaves `dirty_from` for boot repair; cost/return/compensation/temperature ack failures mark the affected Pacific days failed, keep external + entity mirrors in step, and still clear `dirty_from`. Boot runs a one-time signed-usage migration that moves fine-grained negative consumption/cost states into `_return` / `_compensation`.
6. When `include_billing` (default on): `billing_sync` runs AccountDetail snapshot → paged payment history → open-cycle estimates → programs → optional bill PDF phase when `download_bill_pdfs` is also on (`bill_pdf_sync`: REST download, local parse, 18 `_bill_pdf_*` statistics, binary retention GC). Dual-publishes billing statistics; soft-fails into `billing_last_error` without failing the usage poll. PDF failures use separate `bill_pdf_last_*` summaries. Manual sync phases include `billing_snapshot` / `billing_history` / `programs` / `downloading_pdfs` / `parsing_pdfs` / `importing_pdf_statistics`.
7. Recompute the next poll delay after each cycle so day-unit schedules stay on the configured Pacific clock.

### Auth / sync failure retention

Auth blips and partial poll failures must **not** blank the panel or erase recorder history:

- Soft-fail returns the previous coordinator payload when retained state exists (tip intervals, lifetime totals, billing snapshot, or import-store checkpoints).
- Token renew DNS/TLS blips (`PGEConnectionError` during Cognito/Apigee login) soft-fail the same way — they must not raise `UpdateFailed` and blank cold-start sensors. Tip intervals, account/programs/tracker snapshots, and freshness timestamps are persisted on the import Store and rehydrated in `async_load_store` so a failed **first** poll after HA restart keeps yesterday/billing/program entities at last-known values (not `unknown`). Recorder-backed lifetime totals still refresh from statistics; Store checkpoints alone are not enough for tip/billing sensors.
- Tip intervals are only replaced when the poll returns new intervals — an empty/failed correction window keeps the prior tip.
- Entities stay `available` while retained state exists (`PGEBaseEntity.available`), so At a glance / billing keep last-known values.
- Transient credential auth failure requests a single reauth flow; it does not unload the entry or clear statistics. Cognito / GraphQL **rate limits** and a runtime CAPTCHA/device challenge soft-fail without reauth. Hard `ConfigEntryAuthFailed` only when there is nothing retained yet (first setup) or MFA is permanently unsupported. A CAPTCHA with nothing retained is `UpdateFailed`.

### Config-entry reload

Token and title writes update `entry.data` and do not reload. The update listener compares options and reloads once when they change. Reauth and Update credentials already call `async_reload` once; the listener does not add a second reload. A listener left from a previous setup sees a retired generation and returns.

Post-setup (first refresh, repair, backfill) is an entry-owned background task. `async_config_entry_first_refresh` runs only while the entry is still `SETUP_IN_PROGRESS`. After the entry is loaded, including the deferred resume, post-setup uses a runtime refresh. Unload retires the coordinator before its first await, cancels that task, and rejects later token, checkpoint, and backfill writes from it. The unload flush still persists import state that was already accepted. A failed platform unload un-retires the same coordinator.

At most one automatic network refresh is admitted per entry per 60 seconds (`RELOAD_REFRESH_COOLDOWN_SECONDS`), including across coordinator replacement. Further automatic attempts log `PGE reload loop detected` and keep the last payload. A manual refresh is outside that window. Post-setup schedules one resume timer for that deferred refresh and does not also shorten the coordinator interval. A suppressed coordinator poll waits out the remaining deadline; the next successful poll restores the configured schedule. Cognito cooldown and a stalled import-state write use the later deadline and do not pull a longer schedule forward. The admission map is in memory and is cleared when the entry is removed or Home Assistant stops.

A known-stalled import-state write — one that already used its 60-second window and is still in flight — makes later critical saves, loads, and clears fail immediately instead of opening another 60-second wait. One follower writes the newest critical snapshot after the parked write finishes, and a later save that already landed keeps that newer checkpoint. A reload that finds the parked write finished lands the waiting snapshot before it reads the file. Noncritical saves sleep out the backoff. Loading a known stall raises instead of hydrating a stale file. A failed checkpoint reset restores the previous payload only while no newer checkpoint has landed. The coordination record survives `discard_store_cache` until that parked write drains.

### Tiered history / backfill

1. History start from options: `full` → floor `2019-01-01`, or `start_date`.
2. End = yesterday (closed local days, `America/Los_Angeles`).
3. **Hourly** for newest `hourly_backfill_days`; **daily** for older incomplete days (month windows, padded ≥31d for API); **monthly** via paged `get_monthly_usage_paged` for remaining gaps.
4. MONTHLY stats write a billing-period total onto calendar month-start **only when that month has no finer completed days**. Otherwise gap days are closed without importing the lump (avoids double-count with hourly).
5. **Coarse/fine reconciliation** (`statistics.py::_reconcile_coarse_fine_rows`): a DAILY row at Pacific midnight or a MONTHLY row at month-start is that period's complete total. Whichever side arrives first, while the finer day is still incomplete the coarse total wins and the finer rows defer to zero; once the local day is complete (23/24/25 hours) the finer rows replace the coarse row. Cumulative `sum` is rebuilt from the predecessor anchor, so a period total is never counted twice nor replaced by a partial total. MONTHLY-sized lumps still retire as soon as finer rows share their day.
6. **Frontier guard** (`backfill.py::async_backfill_range`): a closed day inside `hourly_backfill_days` that hourly could not validate stays on the hourly tier. DAILY and MONTHLY receive `blocked_days` and neither import nor complete the newest closed day while PGE is still publishing it; older gaps and every other tier behavior are unchanged. With `hourly_backfill_days=0` the user disabled the hourly tier, so nothing is blocked.
7. **Startup repair** (`coordinator.async_repair_coarse_fine_if_needed` → `statistics.async_repair_coarse_fine_collisions`) runs before the signed-usage migration and is idempotent: a stored DAILY lump with an incomplete stored day keeps the lump and zeroes the finer rows, a complete stored day retires the lump, and unmatched deep-history rows are untouched.
8. Scheduled poll (default every 4 hours from midnight Pacific) re-fetches the correction window **even while history backfill is running**. Fetch is lock-free; `import_lock` only serializes recorder writes. If yesterday’s hourly is still incomplete, import any hours returned, demote the day from `completed`, and catch up every 2 hours until it validates. Skipping the poll during backfill froze `latest_available_interval` for hours.
9. Auto-backfill on setup/reload when `auto_backfill` and history is incomplete. Hourly walks **newest incomplete local days first**. When the backfill job exits, request an immediate correction-window refresh so the tip does not wait for the next 4h grid slot.
10. Service `pge_energy.backfill` uses the same tiering; reject overlapping jobs; persist completed/failed local dates; resume after restart (targets kept on unload cancel; cleared on stall abort / hard failure).
11. **Hang recovery:** long-lived jobs use `hass.async_create_background_task` (never `hass.async_block_till_done` from import paths — that deadlocks when a tracked backfill waits on `import_lock` held by a poll). Progress heartbeat + stall watchdog (default 30m), hard-release after cancel grace, generation-guarded state so orphans cannot clobber a newer job, per-tier `asyncio.wait_for` (2h), and I/O-resilient `.storage` saves: non-critical saves **coalesce** into one debounced background write (3s window) so backfill bursts produce one disk write instead of dozens; every save is content-hash **deduped** so an unchanged payload skips the disk entirely (and no longer bumps `last_commit`, which previously forced full rewrites); the wall-clock save timeout is 60…

Implemented in `backfill.py` + helpers in `options.py`; wired from `__init__.py`.

### Recorder cleanup

Entry removal clears the account's external statistics. After setup, two one-time cleanups clear obsolete entity statistics for monetary billing sensors and bill-period average temperature. Home Assistant runs the `async_clear_statistics` completion callback on the recorder thread. Each callback uses `hass.loop.call_soon_threadsafe(done.set)` to wake the waiting task on the event loop. The existing 60-second timeout still applies if the recorder does not finish.

## Local UAT lifecycle

| Script    | Role                                                                                                                           |
| --------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `./scripts/start.sh` | Resume latest `outputs/ha_live/20*` (or `current`); refresh `pge_energy` symlink; daemonize `.venv/bin/hass`; wait for `:8123` |
| `./scripts/stop.sh`  | SIGTERM/SIGKILL live hass; clear pid; confirm port closed                                                                      |

Bare `homeassistant.restart` from the UI **exits** this process (no Supervisor) — use `./scripts/stop.sh` && `./scripts/start.sh` to reload custom component code.

## Key Modules

| Module | Role |
| ------ | ---- |
| `.github/workflows/release.yml` | Publishes a HACS Latest release on every push to `main`. It waits for green CI and Prek on that SHA. A new manifest version is published at that commit. An already-published version is bumped one patch and published by the next run. |
| `portal_auth.py` | Email/password login/refresh (Cognito + Apigee) |
| `auth.py` | Auth manager, snapshots, immutable account key + encrypted billing ids |
| `api.py` | GraphQL client + monthly paging + error classification |
| `billing_api.py` / `billing_models.py` | AccountDetail, nested paymentHistory, energy-tracker estimates, programs GraphQL |
| `billing_sync.py` / `billing_statistics.py` | Soft-fail billing orchestration + dual-publish stats |
| `bill_pdf*.py` | Opt-in PDF REST download, parser, Store index, statistics, sync phase |
| `tod_schedule.py` / `tod_pricing.py` | Offline E-TOU schedule engine (3 periods, weekday Pacific windows, observed holidays) + rate-card resolution (override → catalog → portal snapshot → defaults) and transition coordinator |
| `tod_tariff.py` / `tariff_sources.py` / `tariff_store.py` / `tariff_updater.py` | On-device tariff catalog: effective-dated TOD + Basic rates auto-discovered from PGE public Gatsby page-data and PDF sources, with bundled seed rates, supersession audit trail, and domain-global coordinator. A missing TOD "As of" date uses the newest published tariff effective date (persisted across a 304), not the observation day. Unchanged rate triples mint no row; identical consecutive TOD rows are pruned on load |
| `coordinator.py` | Polling from options, correction window, import lock, billing hook, TOD transition watchdog, tariff updater lifecycle |
| `device_lookup.py` | Entry-scoped device lookup: `async_get_device_by_identifier` on HA 2026.8+, registry-wide fallback for the 2026.7 minimum in `hacs.json` |
| `options.py` | Option helpers, history bounds, tier date ranges, polling conversion |
| `backfill.py` | Tiered hourly→daily→monthly history import |
| `statistics.py` | External stats (`pge_energy:…`) + mirror onto sensor entity stats (`sensor.pge_…`) |
| `sensor.py` | Usage + billing sensors (dual-publish where graphable) |
| `binary_sensor.py` | Auto Pay / paperless / program enrollment |
| `store.py` | Versioned per-entry import state (+ billing ledger checkpoint); debounced/coalesced writer with content-hash dedupe, `async_flush_import_state`, and timeout-resilient critical saves |
| `config_flow.py` | Credential setup (email/password/account number), reauth, OptionsFlow |
| `day_validation.py` | Hourly local-day clip/validate (boundary hour) |
| `cli.py` | Offline login/renew/validate/fetch + billing-snapshot/history/programs |
| `panel_settings.py` | Domain Store `pge_energy.panel` for integration-wide panel chrome (load/save/normalize/validate); default landing sections include `tod` (Time of Day) |
| `panel.py` | Static paths once + locked setup/apply/teardown for `/pge` from Store settings; optional sidebar chrome; passes `config.default_section` to the frontend; never reads/writes user-store `sidebar` (`panelOrder` / `hiddenPanels`) |
| `websocket.py` | Admin WS: `pge_energy/accounts`, `pge_energy/sync/subscribe` (credential-free); account payload includes a `tod` block (period, rate, next transition, sources, savings) + sensor roles `tod_period`/`tod_price`/`tod_vs_basic_savings` |
| `frontend/data.js` + `charts.js` + `pge-panel.js` + `theme.js` | Buildless ES-module custom panel (Apache ECharts). The shell is a sticky tab row with the sync pill on the right (a 28px status dot below 560px card width), icon-only tab labels below 720px card width, and six hash-routed tabs. The range bar sits in the Usage chart card only and does not stick. Overview plots the last complete published 24 hours with no range toolbar. At a glance columns use window plus card width (two columns below 871px, four from 871px when `#kpis` ≥ 600px, seven when `#kpis` ≥ 1300px). Date ranges wrap at the arrow. Phone range presets use three equal columns. Waterfall negatives raise axisLabel.margin only. `mount()` sets `containLabel`. Theme maps are `todColors()`, `billFamilyColors()`, and `galleryPalette()`. Fetch path: recorder stats → `projectDirectionalUsage` / `projectUsageSeries` → Usage hero + Range accounting. Generating accounts render one signed **Grid flow** bar series (import above zero / export below) and **Net interval amount** when compensation is observed; import-only accounts keep positive bars + import cost. Primary range buttons `24h` / 3 days / 7 days / Month / This cycle / Last cycle plus More…; bill-bound ranges use statement dates; Range accounting / rollup `<details>` persist open/closed; Billing always expanded; ranges end at Pacific midnight exclusive. **At a glance** keeps Yesterday, This week, Statement, Since statement, and Account tiles visible (week import/cost, statement cycle, usage-cycle vs statement, since-statement, PGE estimates with day-of-cycle, amount due, last payment). KPI tiles copy label/value/delta to the clipboard on click (Enter/Space). `_renderHero()` starts the ECharts download in parallel with its recorder reads. Weather gallery daily charts start with the Analytics scatter and mount once the daily reads land; the hourly statement history is fetched afterwards and does not hold primary readiness. A large recorder result yields one frame before its rows are walked, so that walk cannot freeze a chart already in view. At a glance paints entity-state tiles first and recorder-derived tiles after the primary; absent rollup samples remain missing while recorded zero remains zero. Shell replacement clears primary readiness. The active tab's primary content renders before secondary recorder work; hass pushes and initial sync snapshots defer that work until ready. Landing galleries receive `{ primaryRendered: true }` to avoid duplicate primary rendering; a first ToD/Billing/Programs visit builds its body. Route exit invalidates render generations and disconnects the lazy observer. The **Sync status** collapsible (import progress and publication gaps) sits immediately above **Diagnostics**. Last Recorded PTR Event (newest `peak_time_events` date and credit) is a Diagnostics row. Programs grid includes EV Smart Charging / Smart Battery enrollment with Eligible/Enrolled/Not enrolled. **Time of Day** section: period/rate KPIs, week grid, usage-by-period, dual-source local estimate hero (catalog-based TOD vs Basic with official reconciliation, flat-rate detection), tariff status block, official portal rate-compare card when present. Theme tokens from `theme.js`. |

The recorder chart gallery aggregates series the panel already stores. Each gallery figure's about-text is a `?` hover popup on `.fig-head`, matching section titles. `frontend/chart-series.js` holds the pure functions. `frontend/chart-gallery.js` mounts them into collapsed `<details>` blocks (Load shape, Time of Day Charts, Billing Charts, Bill PDF) from the full panel render, not from every Home Assistant state push. The usage-chart range is a segmented preset control, a window stepper, and an Hour/Day/Month switch. Exact dates sit behind Custom. Heatmap day clicks call `_openUsageDay`, which rebuilds `#filters` before `_renderRangeScope` so the Usage range bar matches the selected Pacific day. `disconnectedCallback` removes the window `hashchange` listener and disconnects `_headerObserver` so leaving `/pge` does not keep the old panel reachable. Time of Day uses the same primary chips on one row with its calendar and More… controls. `presetProbeEffect` skips an unchanged preset probe and defers a real change while focus is inside `#filters`, so the open More… menu is not replaced and jumped back to the first item. Glance KPI markup is left in place when the displayed values are unchanged, so an idle state push does not reflow the page under that menu. That render awaits the galleries and drops a result when the account or render generation changed during the fetch. Opening a closed gallery resizes the charts inside it. Weather, load-shape, and insight charts still render when billing import is off. Analytics weather and cost charts use a fixed 12-month window because the header range is hidden on that tab. Those summaries, plus Tariff sources and Diagnostics, use the same disclosure chrome as Range accounting (`rollup-title`, chevron, hover fill). Chart instances in a section are disposed before that section's HTML is replaced. The catalog of every existing and new chart is `README.md` section `Panel charts`. `manifest.json`, `const.py` `VERSION`, and the frontend `?v=` query must stay the same, including `chart-series.js` importing `data.js?v=`.

Tab selection updates the active tab and accessibility state synchronously, paints a visible chart-loading skeleton on first visit, then starts gallery work after paint. Switching away cancels the pending tab render so stale work cannot block a later visit. Analytics limits hourly history to one year and keeps billing-ledger queries out of its load; full statement history loads only in Billing. The panel-level statistics cache shares identical in-flight recorder requests and uses a generation guard so a response started before invalidation cannot restore stale data. Analytics heatmap changes also use a render generation and chart-host mount tokens so an older concurrent render cannot detach or replace the newest canvas. These choices keep expensive data loading off the immediate interaction path without hiding the eventual charts.

On touch screens up to 870px, the sync diagnostics drawer uses a 52px minimum top safe-area fallback because embedded web views can report `env(safe-area-inset-top)` as zero; the close target remains below the phone status area.

At a glance checks the `.kpi-grid` itself at each responsive width: group labels stay two-line on phones and switch inline once the four- or seven-column layout has enough card width.

Mean billing series (account balance / amount due / last payment / bill period avg temperature / YTD savings) are **external-only** (`pge_energy:…`) and never mirrored onto recorder entity statistics: a snapshot-stamped row pre-seeds the current-hour slot, and HA Core's `compile_statistics` plain INSERT then fails with `UNIQUE constraint failed: statistics.metadata_id, statistics.start_ts` ("Blocked attempt to insert duplicated statistic rows"). Sum series (`_bill_amount`, `_payment_amount`) still mirror onto `sensor.pge_*_lifetime_billed` / `_lifetime_payments`, and usage energy/cost/outdoor-temperature history mirrors onto its entity ids. All remaining entity mirrors funnel through `_async_mirror_entity_statistics`, which caps mirrored rows at `utcnow` floored − 2h (current + last two closed hours) so a mirror can never pre-seed a slot before HA Core's `compile_statistics` finalizes it; the excluded newest hours are compiled natively and re-curated by the mirror on a later cycle.

## Related docs

- [`HA_SETTINGS_HISTORY.md`](HA_SETTINGS_HISTORY.md) — Configure options, manual sync, deferred bill PDFs
- [`LIVE_TESTING.md`](LIVE_TESTING.md) — CLI probes and maintainer UAT
- [`DATA_CONTRACT.md`](DATA_CONTRACT.md) — GraphQL shapes and retention
- [`../SECURITY.md`](../SECURITY.md) — Credential storage and redaction
- Auth: Cognito + Apigee hybrid email/password in `portal_auth.py` (MFA/CAPTCHA fail closed)

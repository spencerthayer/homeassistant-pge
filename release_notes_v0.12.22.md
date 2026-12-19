# v0.12.22 — Statistics cleanup during setup and removal

**Release type:** PATCH

## Why this update

Home Assistant could finish clearing statistics while PGE kept waiting for up to 60 seconds. This could delay the one-time cleanup of old billing and temperature statistics after setup, or slow down removal of a PGE entry.

## Changes

- PGE now signals completion on Home Assistant's event loop.
- The same statistics are cleared as before.

No user action is required.

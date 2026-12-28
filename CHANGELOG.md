# Changelog

## Unreleased

First release.

- `[fast_cancel]` takes over Moonraker cancel requests while a guarded
  section of a print macro runs: heaters off at once, print cancelled at the
  next guarded wait or checkpoint.
- Commands: `FAST_CANCEL_BEGIN`, `FAST_CANCEL_END`, `FAST_CANCEL_CHECK`,
  `FAST_CANCEL_WAIT_TEMPERATURE`, `FAST_CANCEL_WAIT_HEATER`,
  `FAST_CANCEL_DWELL`.
- `install.sh` links the module into Klipper or Kalico and supports
  `--uninstall`.
- Renamed from klipper-cancel-guard before this release. `install.sh` removes
  the link to the old module. In your config, rename `[cancel_guard]` to
  `[fast_cancel]`, `CANCEL_GUARD_*` commands to `FAST_CANCEL_*` and
  `printer.cancel_guard` to `printer.fast_cancel`.

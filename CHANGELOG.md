# Changelog

## Unreleased

First release.

- `[cancel_guard]` takes over Moonraker cancel requests while a guarded
  section of a print macro runs: heaters off at once, print cancelled at the
  next guarded wait or checkpoint.
- Commands: `CANCEL_GUARD_BEGIN`, `CANCEL_GUARD_END`, `CANCEL_GUARD_CHECK`,
  `CANCEL_GUARD_WAIT_TEMPERATURE`, `CANCEL_GUARD_WAIT_HEATER`,
  `CANCEL_GUARD_DWELL`.
- `install.sh` links the module into Klipper and supports `--uninstall`.

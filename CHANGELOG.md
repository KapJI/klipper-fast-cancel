# Changelog

## Unreleased

First release.

- `[fast_cancel]` makes cancels from Moonraker stop a running print at the next
  command of any macro and in Klipper's own waits, without changes to macros.
  Homing, leveling and other commands finish first. The heaters turn off, and
  `CANCEL_PRINT` runs once.
- `finish_macros` lists macros that must not stop halfway.
- **Breaking:** the `FAST_CANCEL_*` commands, `cancel_gcode` and
  `printer.fast_cancel.active` are gone. A print that uses an old command stops
  with the name of its replacement. Macros without these commands used to
  finish after a cancel and now stop, so check your `CANCEL_PRINT` macro first.
- `install.sh` links the module into Klipper or Kalico and supports
  `--uninstall`.
- Renamed from klipper-cancel-guard before this release. `install.sh` removes
  the link to the old module. In your config, rename `[cancel_guard]` to
  `[fast_cancel]` and `printer.cancel_guard` to `printer.fast_cancel`.

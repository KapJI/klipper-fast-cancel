# klipper-cancel-guard

[![Tests](https://github.com/KapJI/klipper-cancel-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/KapJI/klipper-cancel-guard/actions/workflows/ci.yml)

Make the slow part of your print start cancellable.

When you press **Cancel** during heating or heat soak, Klipper normally waits
until your whole start macro finishes (bed heating, chamber wait, homing,
leveling, meshing, nozzle heating) before it cancels. With cancel-guard:

- The heaters turn off as soon as you press Cancel.
- A guarded wait (heating, heat soak) stops within about a second, and your
  normal `CANCEL_PRINT` runs.
- Steps that can't be interrupted, such as homing or leveling, finish first,
  and the print is cancelled at the next checkpoint.

It works with any front end that cancels through Moonraker, including Fluidd,
Mainsail and KlipperScreen.

## Why Klipper waits

Klipper runs a whole G-code macro as one block. A cancel request is queued
behind it, and `TEMPERATURE_WAIT`, `M109` and `M190` only stop waiting when
the temperature is reached. No macro can break into that wait.

cancel-guard adds cancellable versions of those waits. While your start macro
is inside a *guarded section*, it takes over cancel requests from Moonraker.

## Requirements

- Klipper with `[virtual_sdcard]` and `[pause_resume]` in your config. Both
  are standard in Mainsail, Fluidd and KIAUH setups.
- Prints started from Klipper's virtual SD card, which is how Moonraker
  starts every print.
- Python 3.9 or newer in Klipper's environment. Check it with
  `~/klippy-env/bin/python --version`.
- Klipper v0.12.0 or newer. The cancel handling was tested with v0.12.0,
  v0.13.0, v0.14.0 and the December 2026 development version, running without
  printer hardware.

## Install

On the printer's host, as the user that runs Klipper:

```sh
cd ~
git clone https://github.com/KapJI/klipper-cancel-guard.git
cd klipper-cancel-guard
./install.sh
```

The installer links `cancel_guard.py` into `~/klipper/klippy/extras/` and
hides the link from Klipper's `git status`, so Klipper updates keep working.
If Klipper is somewhere else, pass `-k /path/to/klipper`.

Add this to `printer.cfg`:

```ini
[cancel_guard]
```

Then restart Klipper:

```sh
sudo systemctl restart klipper
```

If Klipper reports `[cancel_guard] requires [pause_resume]` or
`requires [virtual_sdcard]`, add that section to your config.

### Automatic updates with Moonraker

Add this to `moonraker.conf` so updates show up next to Klipper's in your
front end:

```ini
[update_manager cancel_guard]
type: git_repo
path: ~/klipper-cancel-guard
origin: https://github.com/KapJI/klipper-cancel-guard.git
primary_branch: main
managed_services: klipper
is_system_service: False
```

An update pulls the new `cancel_guard.py` through the link and restarts
Klipper. Don't update during a print.

## Guard your start macro

Wrap the slow part of `START_PRINT` in `CANCEL_GUARD_BEGIN` and
`CANCEL_GUARD_END`, and replace each wait with its cancellable version:

| Instead of | Use |
|---|---|
| `TEMPERATURE_WAIT SENSOR=... MINIMUM=... MAXIMUM=...` | `CANCEL_GUARD_WAIT_TEMPERATURE SENSOR=... MINIMUM=... MAXIMUM=...` |
| `M190 S60` | `M140 S60` then `CANCEL_GUARD_WAIT_HEATER HEATER=heater_bed` |
| `M109 S250` | `M104 S250` then `CANCEL_GUARD_WAIT_HEATER HEATER=extruder` |
| `G4 P600000` (heat soak) | `CANCEL_GUARD_DWELL SECONDS=600` |

`HEATER` must be the heater that the command before it set. The examples use
the first extruder; after `M104 T1 S250`, wait with `HEATER=extruder1`.

**Replace every `M109`, `M190` and `TEMPERATURE_WAIT` in the section**,
including those in macros that it calls. A cancel turns the heaters off, so a
plain wait may then never reach its temperature. Klipper stays stuck in it
until you use the emergency stop.

Add `CANCEL_GUARD_CHECK` between long steps that can't be interrupted, so a
cancel takes effect right after them. For example:

```ini
[gcode_macro START_PRINT]
gcode:
  {% set BED = params.BED_TEMP|default(60)|float %}
  {% set EXTRUDER = params.EXTRUDER_TEMP|default(210)|float %}
  CANCEL_GUARD_BEGIN
  M140 S{BED}
  CANCEL_GUARD_WAIT_TEMPERATURE SENSOR=heater_bed MINIMUM={BED}
  CANCEL_GUARD_DWELL SECONDS=300        # heat soak
  G28
  CANCEL_GUARD_CHECK
  QUAD_GANTRY_LEVEL
  CANCEL_GUARD_CHECK
  BED_MESH_CALIBRATE ADAPTIVE=1
  CANCEL_GUARD_CHECK
  M104 S{EXTRUDER}
  CANCEL_GUARD_WAIT_HEATER HEATER=extruder
  CANCEL_GUARD_END
```

Your slicer keeps calling `START_PRINT` as one line; nothing changes there.
Keep the whole section inside that macro. It doesn't work as separate lines in
your slicer's start G-code, because a section ends with the line of the print
file that started it.

### Check your `CANCEL_PRINT` macro

Without cancel-guard, `CANCEL_PRINT` runs after the start macro finishes. Now
it can run in the middle of it, so make sure that it:

- **Works before homing.** If it parks the toolhead, do that only when
  `"xyz" in printer.toolhead.homed_axes`.
- **Doesn't call `SDCARD_RESET_FILE`.** Klipper refuses that command while a
  line of the print file is running. `CANCEL_PRINT_BASE` already closes the
  file.
- **Doesn't wait for something to heat up**, including in macros that it calls.
  Unless you set `turn_off_heaters: False`, the heaters have just been turned
  off, so the wait may never end. Pressing Cancel again can't stop it, even if
  it is a `CANCEL_GUARD_` command. If you get stuck there, use the emergency
  stop.

If `CANCEL_PRINT` fails after a cancel in a guarded section, the print still
stops and the console shows the error, but the rest of the macro doesn't run.
The print may be marked as failed instead of cancelled. The heaters are turned
off again, unless you set `turn_off_heaters: False` or the macro has already
loaded another print. Klipper may then run your `on_error_gcode`, so make sure
that it doesn't turn a heater on.

### What happens when you cancel

1. Your front end sends the cancel to Moonraker, and Moonraker forwards it
   to Klipper.
2. cancel-guard turns off all heaters and prints `Cancel requested: heaters
   off, stopping at the next guarded step` to the console.
3. At the next guarded wait (within a second) or checkpoint, it runs your
   `CANCEL_PRINT` macro. The print is marked **cancelled**, as with a normal
   cancel. The heaters are turned off again just before, in case your start
   macro set a temperature after the cancel.
4. It then stops the rest of `START_PRINT` by raising the error
   `Print cancelled`, which you'll see in the console.

Klipper runs `[virtual_sdcard] on_error_gcode` after that error. The print is
already cancelled at that point, so if `on_error_gcode` sends a notification
or moves the toolhead, skip that when the print state is `cancelled`:

```ini
# In your existing [virtual_sdcard] section:
#   on_error_gcode: _PRINT_ERROR

[gcode_macro _PRINT_ERROR]
gcode:
  TURN_OFF_HEATERS
  {% if printer.print_stats.state != "cancelled" %}
    RESPOND MSG="Print failed"
  {% endif %}
```

If your `on_error_gcode` is `CANCEL_PRINT`, your cancel macro runs twice: once
from cancel-guard and once from the error. Make sure it is safe to run twice,
or use a separate error macro like the one above.

## Configuration

```ini
[cancel_guard]
#turn_off_heaters: True
#   Turn off all heaters as soon as a cancel is requested in a guarded
#   section, without waiting for the current step to finish, and again just
#   before your cancel macro runs. Also turn them off again the first time
#   the print file is reset or replaced before that macro has finished, and
#   if the macro fails before it has loaded another print.
#cancel_gcode: CANCEL_PRINT
#   G-code template run to cancel the print. It must end up calling
#   Klipper's own CANCEL_PRINT (CANCEL_PRINT_BASE in a macro that renames
#   it), which marks the print cancelled. It runs inside the print, so that
#   stops the file immediately. A cancel that is passed on after the section
#   ended runs CANCEL_PRINT instead.
```

## Command reference

| Command | What it does |
|---|---|
| `CANCEL_GUARD_BEGIN` | Starts a guarded section. Cancels the print if an earlier cancel is still pending. It must run from a print; from the console it reports that cancels are not guarded. |
| `CANCEL_GUARD_END` | Ends the section. Cancels the print if a cancel arrived during the last step. |
| `CANCEL_GUARD_CHECK` | Cancels the print here if a cancel was requested. |
| `CANCEL_GUARD_WAIT_TEMPERATURE SENSOR=<name> [MINIMUM=<t>] [MAXIMUM=<t>]` | Same as `TEMPERATURE_WAIT`. `SENSOR` is a heater or a sensor. Quote a name with a space: `SENSOR="temperature_sensor chamber"`. |
| `CANCEL_GUARD_WAIT_HEATER HEATER=<name>` | Waits for a heater to settle at its target, like the wait in `M109` and `M190`. Returns at once if the target is 0. For `[heater_generic chamber]`, use `HEATER=chamber`. |
| `CANCEL_GUARD_DWELL SECONDS=<s>` | Waits for current moves to finish, then dwells. Use it for heat soak. |

The waits and `CANCEL_GUARD_CHECK` also work outside a guarded section. There
they behave like the normal commands, and a cancel waits as usual.

Macros can read `printer.cancel_guard`:

| Field | Meaning |
|---|---|
| `active` | `True` while a guarded section is running in the current print |
| `cancel_requested` | `True` from when a cancel arrives in a guarded section until your cancel macro has finished, or until the print file is reset or replaced |

## Limitations

- **Homing, leveling and meshing run to completion.** A cancel during
  `G28`, `QUAD_GANTRY_LEVEL` or `BED_MESH_CALIBRATE` turns the heaters off at
  once, but the step finishes before the print stops at the next checkpoint.
- **Only cancels sent through Moonraker are sped up.** Typing `CANCEL_PRINT`
  in the console still waits for the start macro to finish.
- **Only prints from the virtual SD card are guarded.** Running `START_PRINT`
  by hand from the console is not guarded.
- **Repeated clicks for a cancel in a guarded section count once.** If you
  press Cancel during a guarded section, further clicks for that print are
  ignored until your cancel macro finishes. If that macro starts another print,
  a Cancel reaches the new print only once it is loaded. If the new print
  starts anyway, press Cancel again.
- **Pause is not sped up.** A pause waits for the start macro to finish. If
  you also cancel, your `PAUSE` macro can still run after the print is
  cancelled. Make sure that it only moves a homed printer and doesn't turn on a
  heater. cancel-guard then clears the pause.
- **A pause that comes just after the cancel can stay.** This can happen with a
  filament runout sensor, which waits before it pauses. The next print then
  ignores Pause and filament runout. The last print can still show as
  cancelled, so if you paused or ran out of filament around a cancel, run
  `CLEAR_PAUSE` before the next print. It does no harm if nothing is paused. If
  a print answers Pause with `Print already paused`, run `CLEAR_PAUSE`, then
  press Pause again.
- **A section ends with the print file line that opened it.** If `START_PRINT`
  ends without `CANCEL_GUARD_END`, a cancel still pending then stops the print
  at the next guarded command. Without one, it is passed to Klipper's normal
  cancel within about half a second, or after the line that is running then.
  A plain `TEMPERATURE_WAIT` in that line can hang, as in a section. A missing
  `CANCEL_GUARD_END` never stops cancels from working later in the print.
- **Sections don't nest.** The first `CANCEL_GUARD_END` ends the section, even
  if it is in a macro that `START_PRINT` calls.
- **It relies on Klipper internals:** how `virtual_sdcard` runs a file, and the
  cancel request and `CLEAR_PAUSE` in `pause_resume`. If one that it needs is
  missing at startup, Klipper stops with the configuration error
  `[cancel_guard] does not support this Klipper version`. Update cancel-guard,
  or remove `[cancel_guard]` and the commands from your config. It can't detect
  other changes, so repeat the check below after you update Klipper.

## Check that it works

Add a test macro to `printer.cfg` and restart Klipper. It only heats the bed to
40 °C and doesn't move anything:

```ini
[gcode_macro CANCEL_GUARD_TEST]
gcode:
  CANCEL_GUARD_BEGIN
  M140 S40
  CANCEL_GUARD_WAIT_TEMPERATURE SENSOR=heater_bed MINIMUM=40
  CANCEL_GUARD_DWELL SECONDS=300
  CANCEL_GUARD_END
  M140 S0
```

Then upload a file named `cancel_test.gcode` with these two lines, and print
it with the bed empty. The comment matters: Klipper skips the last line of a
file that doesn't end with a line break.

```gcode
CANCEL_GUARD_TEST
; end of test
```

During the dwell, press **Cancel**. The bed target should drop to 0 at once
(unless you set `turn_off_heaters: False`). Within about a second the console
should show `Cancel requested` and then `Print cancelled`, and the job should
be marked cancelled. Your `CANCEL_PRINT` macro runs too, so it may park the
toolhead if the printer is homed.

If that doesn't happen, the guard isn't working. The macro turns the bed off
at the end of the dwell, but only if no cancel stops it. To turn the bed off
sooner, use the emergency stop.

In every case, check that the bed target is 0 before you leave the printer.
With `turn_off_heaters: False`, a cancel can leave it at 40: run `M140 S0`
yourself. Then remove the test macro.

## Uninstall

```sh
cd ~/klipper-cancel-guard
./install.sh --uninstall
```

Remove `[cancel_guard]`, the `CANCEL_GUARD_*` commands and the
`[update_manager cancel_guard]` section, then restart Klipper.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to run the checks and send a
change.

## License

GNU GPLv3, the same as Klipper. See [LICENSE](LICENSE).

# klipper-fast-cancel

[![Tests](https://github.com/KapJI/klipper-fast-cancel/actions/workflows/ci.yml/badge.svg)](https://github.com/KapJI/klipper-fast-cancel/actions/workflows/ci.yml)

Cancel a print while its start macro is still running.

When you press **Cancel** during heating or heat soak, Klipper normally waits
until your whole start macro finishes (bed heating, chamber wait, homing,
leveling, meshing, nozzle heating) before it cancels. With fast-cancel:

- Your macros stop before their next command. You don't have to change them.
- Klipper's own waits for heat and `G4` stop within about a second.
- Steps that can't be interrupted, such as homing or leveling, finish first.
- The heaters turn off, and your normal `CANCEL_PRINT` runs once.

It works with Klipper and [Kalico](https://github.com/KalicoCrew/kalico), and
with any front end that cancels through Moonraker, including Fluidd, Mainsail
and KlipperScreen.

## Why Klipper waits

Klipper runs a whole G-code macro as one block. A cancel request is queued
behind it, and `TEMPERATURE_WAIT`, `M109` and `M190` only stop waiting when
the temperature is reached. No macro can break into that wait. Kalico has a
console command that can, `HEATER_INTERRUPT`, but it doesn't cancel the print.

fast-cancel takes over cancel requests from Moonraker while a print runs. It
checks for one before each command in a macro and during Klipper's own waits.

## Requirements

- Klipper v0.12.0 or newer, or Kalico. See [what was tested](#what-was-tested).
- `[virtual_sdcard]` and `[pause_resume]` in your config. Both are standard in
  Mainsail, Fluidd and KIAUH setups.
- Prints started from Klipper's virtual SD card, which is how Moonraker
  starts every print.
- Python 3.9 or newer in Klipper's environment. Check it with
  `~/klippy-env/bin/python --version`.

### What was tested

The cancel handling was tested in simulated prints, without printer hardware:
the real Klipper or Kalico host software ran the prints with simulated heater
temperatures, and a stand-in for steps such as homing. Cancel requests went
straight to Klipper's API, where Moonraker sends them. Moonraker and the front
ends were not part of the runs.

- **Klipper:** v0.12.0, v0.13.0, v0.14.0 and the December 2026 development
  version.
- **Kalico:** the December 2026 development version.

A cancel on a real printer has not been tested yet, so
[check that it works](#check-that-it-works) on yours.

## Install

On the printer's host, as the user that runs Klipper:

```sh
cd ~
git clone https://github.com/KapJI/klipper-fast-cancel.git
cd klipper-fast-cancel
./install.sh
```

The installer links `fast_cancel.py` into `~/klipper/klippy/extras/`, or into
`~/klipper/klippy/plugins/` if `~/klipper` is a Kalico checkout. It hides the
link from `git status`, so Klipper and Kalico updates keep working. If Klipper
or Kalico is somewhere else, pass `-k /path/to/klipper`.

If you switch that checkout between Klipper and Kalico, run `./install.sh`
again. It moves the link to the right folder.

Add this to `printer.cfg`:

```ini
[fast_cancel]
```

Then restart Klipper:

```sh
sudo systemctl restart klipper
```

If Klipper reports `[fast_cancel] requires [pause_resume]` or
`requires [virtual_sdcard]`, add that section to your config.

### Automatic updates with Moonraker

Add this to `moonraker.conf` so updates show up next to Klipper's in your
front end:

```ini
[update_manager fast_cancel]
type: git_repo
path: ~/klipper-fast-cancel
origin: https://github.com/KapJI/klipper-fast-cancel.git
primary_branch: main
managed_services: klipper
is_system_service: False
```

An update pulls the new `fast_cancel.py` through the link and restarts
Klipper. Don't update during a print.

## Before your first print

A cancel can now stop a macro halfway. Check two things.

### Protect macros that must not stop halfway

```ini
[fast_cancel]
finish_macros: LEVEL_WITH_PROBE, CHANGE_FILAMENT
```

A listed macro runs to its end first, with the macros it calls and its waits.
The heaters stay on until then, so don't list a macro with a long heat soak.

List a macro if stopping it halfway would leave something in a bad place:

- **It attaches a probe, levels and docks the probe again**, see below.
- **It loads, unloads or cuts filament, or changes a tool.** Macros named `T0`,
  `T1` and so on always finish, so you don't have to list them.
- **It sets a made-up position before homing**, for example with
  `SET_KINEMATIC_POSITION`. Until it has homed, the printer only looks homed.
- **Your `CANCEL_PRINT` relies on it**, see further below.

### Klicky and other dockable probes

Klicky's leveling and mesh macros attach the probe, do their step and dock the
probe again. List the ones that your config has, for example
`finish_macros: QUAD_GANTRY_LEVEL, BED_MESH_CALIBRATE`. Klipper doesn't start
if a listed macro doesn't exist.

- **Don't list only `Attach_Probe` and `Dock_Probe`.** A cancel between them
  leaves the probe attached.
- **If you attach the probe once for several steps** with `Attach_Probe_Lock`,
  put everything up to `Dock_Probe_Unlock` in one macro, and list that macro.
- **`G28` needs no listing**, because Klicky's homing always finishes.

The same advice applies to other dockable probes. It was tested with Klicky's
published macros in simulated prints, not on a real dock.

### Check your `CANCEL_PRINT` macro

It can now run in the middle of any macro, so make sure that it:

- **Works before homing and with a cold nozzle.** Park the toolhead only when
  `"xyz" in printer.toolhead.homed_axes`. Right before a retract, check
  `can_extrude` of the active extruder and set `M83`.
- **Lifts the nozzle before it moves sideways.**
- **Doesn't wait for something to heat up**, including in macros that it calls.
  The heaters have just been turned off, so the wait may never end. Pressing
  Cancel again can't stop it. If you get stuck there, use the emergency stop.
- **Resets what your macros change for a while**, such as `M83`, speed limits,
  motor current or offsets. The module runs `G90` for you. If you replace `G90`
  with a macro that can fail, `CANCEL_PRINT` must set absolute mode itself.
  Your `G90` must not reset or replace the print file, for example with
  `SDCARD_RESET_FILE`: `CANCEL_PRINT` is then skipped, and a heater that your
  `G90` turned on stays on.
- **Doesn't rely on a finished `PAUSE`.** If `PAUSE` is stopped halfway,
  Klipper can already count the print as paused, although the toolhead isn't
  parked. If your `CANCEL_PRINT` acts differently for a paused print, list
  `PAUSE`.

A `CANCEL_PRINT` that docks a probe must know whether the probe is attached,
and have a safe height to move at. Listing the outer macro is simpler.

### What happens when you cancel

1. The console shows `Cancel requested`. During one of Klipper's own waits
   (`M109`, `M190`, `TEMPERATURE_WAIT` or `G4`), the heaters turn off now.
2. A command that is running finishes, with any script that it runs. So do a
   listed macro and a wait that an add-on provides. Moves that are already
   queued still run. If a step gets stuck, use the emergency stop.
3. The macros stop, the heaters turn off and `G90` runs. The console shows
   `Print cancelled` if this interrupted a macro or a wait.
4. Your `CANCEL_PRINT` macro runs once, and the print is marked **cancelled**.
   If the print had already failed and Klipper was handling that error, it can
   stay marked **error**. Further clicks for that print are ignored until the
   macro has finished.

By default, a cancel request during a running print turns the heaters off and
runs `G90` before it starts `CANCEL_PRINT`. A `CANCEL_PRINT` that reads heater
targets therefore sees 0. `turn_off_heaters: False` keeps the targets. If the
print is already paused, `CANCEL_PRINT` runs at once and decides about them.
A `CANCEL_PRINT` that you type controls the heaters itself.

If `CANCEL_PRINT` fails, the print still stops, the heaters are turned off
again and the console shows the error. The rest of the macro doesn't run.

## Configuration

```ini
[fast_cancel]
#finish_macros:
#   Macros that run to their end before a cancel, separated by commas.
#turn_off_heaters: True
#   Turn off all heaters when a running print is cancelled. Set it to False
#   if only your CANCEL_PRINT macro should decide, even when it fails.
```

Macros can read `printer.fast_cancel.cancel_requested`. It is `True` from the
cancel request during a print until your cancel macro has finished.

### Updating from the first version

Change your config before you restart Klipper, because it doesn't start while
`cancel_gcode` is set. A print that still uses an old command stops with an
error that names the replacement.

| Old | Use instead |
|---|---|
| `FAST_CANCEL_BEGIN`, `_END`, `_CHECK` | Delete the line. |
| `FAST_CANCEL_WAIT_TEMPERATURE SENSOR=chamber MINIMUM=50` | `TEMPERATURE_WAIT SENSOR="heater_generic chamber" MINIMUM=50`. It needs the full config section name, in quotes if it has a space. |
| `M104 T1 S250`, then `FAST_CANCEL_WAIT_HEATER HEATER=extruder1` | `M109 T1 S250` instead of both. In the same way, `M140 S60` and its wait become `M190 S60`. Keep the target and any `T`: without it, `M109` heats the active extruder. For other heaters, keep the command that sets the target and wait with `TEMPERATURE_WAIT`. |
| `FAST_CANCEL_DWELL SECONDS=600` | `G4 P600000` |
| `cancel_gcode` | If it is just `CANCEL_PRINT`, delete the option. Otherwise first move its other commands to your `CANCEL_PRINT` macro. Keep that macro's call to the renamed original, such as `CANCEL_PRINT_BASE`, and don't add a `CANCEL_PRINT` line: the macro would call itself. |
| `printer.fast_cancel.active` | Delete the check, because this field no longer exists. `cancel_requested` is not a replacement: it means that a cancel is waiting or running. |

## Limitations

- **Homing, leveling and meshing run to completion**, and the heaters stay on
  until then.
- **Only cancels sent through Moonraker are sped up.** Typing `CANCEL_PRINT`
  in the console still waits for the running macro. One exception: during a
  manual probe on Kalico it runs at once. Then answer the probe with `ABORT`,
  so that the macro doesn't go on.
- **Only prints from the virtual SD card are covered**, not macros that you
  start from the console.
- **A running print always ends after a cancel**, even if your `CANCEL_PRINT`
  macro only asks a question. A paused print then stays paused, as in Klipper.
- **Klipper v0.14.0 and later can shut down** if a cancel arrives in the
  instant when the file ends, with or without fast-cancel.
- **On Kalico, a manual probe finishes first.** Answer it with `ACCEPT` or
  `ABORT`.
- **On Kalico, `CANCEL_PRINT` must not start a manual probe or an axis twist
  calibration.** If you press Cancel during a print, such a macro stops at that
  command: your front end gets an error, and the rest of your cleanup doesn't
  run. The print still ends, and by default the heaters turn off.
- **On Kalico, a Python macro stops at its next G-code command.** Other Python
  statements still run, but commands in a `finally` block don't. List such a
  macro if it has to clean up.
- **Pause is not sped up.** A pause waits for the start macro to finish. If
  you also cancel, your `PAUSE` macro can still run after the print is
  cancelled. Make sure that it only moves a homed printer and doesn't turn on a
  heater. fast-cancel then clears the pause.
- **A pause that comes just after the cancel can stay.** This can happen with a
  filament runout sensor, which waits before it pauses. The next print then
  ignores Pause and filament runout. The last print can still show as
  cancelled, so if you paused or ran out of filament around a cancel, run
  `CLEAR_PAUSE` before the next print. It does no harm if nothing is paused. If
  a print answers Pause with `Print already paused`, run `CLEAR_PAUSE`, then
  press Pause again.
- **It relies on Klipper internals:** how Klipper runs macros, print files and
  temperature waits, and the cancel request and pause state in
  `pause_resume`. If one that it needs is missing at startup, Klipper stops
  with the configuration error
  `[fast_cancel] does not support this Klipper version`. Update fast-cancel,
  or remove `[fast_cancel]` from your config. It can't detect
  other changes, so repeat the check below after you update Klipper or Kalico.

## Check that it works

Add a test macro to `printer.cfg` and restart Klipper. It only heats the bed to
40 °C and doesn't move anything:

```ini
[gcode_macro FAST_CANCEL_TEST]
gcode:
  M190 S40
  G4 P300000
  M140 S0
```

Then upload a file named `cancel_test.gcode` with these two lines, and print
it with the bed empty. The comment matters: Klipper skips the last line of a
file that doesn't end with a line break.

```gcode
FAST_CANCEL_TEST
; end of test
```

During the `G4` dwell, press **Cancel**. The bed target should drop to 0 at once
(unless you set `turn_off_heaters: False`). Within about a second the console
should show `Cancel requested` and then `Print cancelled`, and the job should
be marked cancelled. Your `CANCEL_PRINT` macro runs too, so it may park the
toolhead if the printer is homed.

If that doesn't happen, fast-cancel isn't working. The macro turns the bed off
at the end of the dwell, but only if no cancel stops it. To turn the bed off
sooner, use the emergency stop.

In every case, check that the bed target is 0 before you leave the printer.
With `turn_off_heaters: False`, a cancel can leave it at 40: run `M140 S0`
yourself. Then remove the test macro.

## Uninstall

```sh
cd ~/klipper-fast-cancel
./install.sh --uninstall
```

Remove the `[fast_cancel]` and
`[update_manager fast_cancel]` sections, then restart Klipper.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to run the checks and send a
change.

## License

GNU GPLv3, the same as Klipper. See [LICENSE](LICENSE).

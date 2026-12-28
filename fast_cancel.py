# Make the slow steps of a print's start sequence cancellable
#
# Copyright (C) 2026  Ruslan Sayfutdinov
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Klipper runs a whole G-code macro as one script. A cancel from Fluidd,
# Mainsail or KlipperScreen queues CANCEL_PRINT behind it, so a long
# START_PRINT (heating, heat soak, homing, leveling, meshing) has to finish
# before the cancel takes effect. This module intercepts the cancel request
# while a guarded section is running, turns the heaters off at once, and makes
# the guarded waits and checkpoints in that section stop the print within
# about a second.
import logging

# Klipper ships no type hints. These describe only the parts used here, for
# the type checker: Python skips the block and imports nothing from it. Hints
# that use these names or "|" are in quotes: Python 3.9 evaluates the hints on
# functions and class attributes when it loads the module, and would fail.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager
    from typing import Literal, Protocol, overload

    CancelHandler = Callable[[object], object]

    class Reactor(Protocol):
        NOW: float
        NEVER: float

        def monotonic(self) -> float: ...
        def pause(self, waketime: float) -> float: ...
        def register_timer(
            self, callback: Callable[[float], float], waketime: float
        ) -> object: ...
        def unregister_timer(self, timer_handler: object) -> None: ...
        def register_callback(
            self, callback: Callable[[float], None]
        ) -> object: ...

    class GCodeCommand(Protocol):
        error: type[Exception]

        def get(self, name: str) -> str: ...
        def get_float(
            self,
            name: str,
            default: float = ...,
            minval: "float | None" = ...,
            *,
            above: "float | None" = ...,
        ) -> float: ...
        def respond_info(self, msg: str) -> None: ...

    class GCode(Protocol):
        def register_command(
            self,
            cmd: str,
            func: Callable[[GCodeCommand], None],
            *,
            desc: str,
        ) -> object: ...
        def run_script_from_command(self, script: str) -> None: ...
        def get_mutex(self) -> AbstractContextManager[object, None]: ...
        def respond_info(self, msg: str) -> None: ...

    class Template(Protocol):
        def render(self) -> str: ...

    class GCodeMacro(Protocol):
        def load_template(
            self, config: "Config", option: str, default: str
        ) -> Template: ...

    class Heater(Protocol):
        def get_temp(self, eventtime: float) -> tuple[float, float]: ...
        def check_busy(self, eventtime: float) -> bool: ...

    class Heaters(Protocol):
        def lookup_heater(self, heater_name: str) -> Heater: ...
        def turn_off_all_heaters(self) -> None: ...

    class Toolhead(Protocol):
        def get_last_move_time(self) -> float: ...
        def wait_moves(self) -> None: ...

    class VirtualSD(Protocol):
        current_file: "object | None"
        file_position: int
        cmd_from_sd: bool

        def do_cancel(self) -> None: ...

    class Printer(Protocol):
        config_error: type[Exception]

        def get_reactor(self) -> Reactor: ...
        def get_start_args(self) -> dict[str, object]: ...
        def is_shutdown(self) -> bool: ...
        def register_event_handler(
            self, event: str, callback: Callable[[], None]
        ) -> None: ...
        def set_rollover_info(self, name: str, info: str) -> None: ...
        @overload
        def load_object(
            self, config: "Config", section: Literal["gcode_macro"]
        ) -> GCodeMacro: ...
        @overload
        def load_object(
            self, config: "Config", section: Literal["heaters"]
        ) -> Heaters: ...
        @overload
        def lookup_object(self, name: Literal["gcode"]) -> GCode: ...
        @overload
        def lookup_object(self, name: Literal["toolhead"]) -> Toolhead: ...
        @overload
        def lookup_object(self, name: Literal["webhooks"]) -> object: ...
        @overload
        def lookup_object(
            self, name: Literal["virtual_sdcard"], default: None
        ) -> "VirtualSD | None": ...
        @overload
        def lookup_object(
            self, name: str, default: None
        ) -> "object | None": ...

    class Config(Protocol):
        def get_printer(self) -> Printer: ...
        def getboolean(self, option: str, default: bool) -> bool: ...


# When git checks this file out, it writes the ID of its content here, see
# .gitattributes. Local edits do not change it, even once they are committed.
VERSION = "$Id$"

CANCEL_ENDPOINT = "pause_resume/cancel"
# Klipper's own temperature waits poll once a second
POLL_INTERVAL = 1.0
FALLBACK_INTERVAL = 0.5

# virtual_sdcard internals this module relies on; checked at startup so a
# Klipper change fails loudly instead of silently disabling this module
VSD_ATTRS = ("current_file", "file_position", "cmd_from_sd", "do_cancel")


class FastCancel:
    # Set when Klipper connects, before any command or cancel can arrive
    toolhead: "Toolhead"
    v_sd: "VirtualSD"
    orig_cancel: "CancelHandler"
    clear_pause: "Callable[[None], object]"

    def __init__(self, config: "Config") -> None:
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        gcode_macro = self.printer.load_object(config, "gcode_macro")
        self.cancel_template = gcode_macro.load_template(
            config, "cancel_gcode", "CANCEL_PRINT"
        )
        self.turn_off_heaters = config.getboolean("turn_off_heaters", True)
        self.heaters = self.printer.load_object(config, "heaters")
        # The SD file and position of the line that ran FAST_CANCEL_BEGIN.
        # The section is active only while that same line is still running.
        self.section: "tuple[object, int] | None" = None
        self.cancel_requested = False
        self.in_cancel_gcode = False
        self.fallback_timer: "object | None" = None
        # Klipper repeats this line in each new klippy.log
        self.printer.set_rollover_info(
            "fast_cancel", "fast_cancel: module version %s" % (VERSION,)
        )
        self.printer.register_event_handler(
            "klippy:connect", self._handle_connect
        )
        self.printer.register_event_handler(
            "virtual_sdcard:reset_file", self._handle_reset_file
        )
        for cmd in (
            "BEGIN",
            "END",
            "CHECK",
            "WAIT_TEMPERATURE",
            "WAIT_HEATER",
            "DWELL",
        ):
            name = "FAST_CANCEL_" + cmd
            self.gcode.register_command(
                name,
                getattr(self, "cmd_" + name),
                desc=getattr(self, "cmd_%s_help" % (name,)),
            )

    def _handle_connect(self) -> None:
        self.toolhead = self.printer.lookup_object("toolhead")
        v_sd = self.printer.lookup_object("virtual_sdcard", None)
        if v_sd is None:
            raise self.printer.config_error(
                "[fast_cancel] requires [virtual_sdcard]"
            )
        pause_resume = self.printer.lookup_object("pause_resume", None)
        if pause_resume is None:
            raise self.printer.config_error(
                "[fast_cancel] requires [pause_resume]"
            )
        clear_pause: "Callable[[None], object] | None" = getattr(
            pause_resume, "cmd_CLEAR_PAUSE", None
        )
        missing = [a for a in VSD_ATTRS if not hasattr(v_sd, a)]
        webhooks = self.printer.lookup_object("webhooks")
        endpoints: "dict[str, CancelHandler] | None" = getattr(
            webhooks, "_endpoints", None
        )
        if (
            missing
            or clear_pause is None
            or not isinstance(endpoints, dict)
            or CANCEL_ENDPOINT not in endpoints
        ):
            raise self.printer.config_error(
                "[fast_cancel] does not support this Klipper version"
                " (virtual_sdcard, pause_resume or webhooks internals"
                " changed). Update klipper-fast-cancel, or remove"
                " [fast_cancel]."
            )
        self.v_sd = v_sd
        self.clear_pause = clear_pause
        self.orig_cancel = endpoints[CANCEL_ENDPOINT]
        endpoints[CANCEL_ENDPOINT] = self._handle_cancel_request

    # Guarded section tracking
    def _current_line(self) -> "tuple[object, int] | None":
        v_sd = self.v_sd
        if not v_sd.cmd_from_sd or v_sd.current_file is None:
            return None
        return (v_sd.current_file, v_sd.file_position)

    def _section_active(self) -> bool:
        if self.section is None:
            return False
        line = self._current_line()
        return (
            line is not None
            and line[0] is self.section[0]
            and line[1] == self.section[1]
        )

    # Cancel requests from Moonraker (Fluidd, Mainsail, KlipperScreen, ...)
    def _handle_cancel_request(self, web_request: object) -> object:
        if self.cancel_requested or (
            self.in_cancel_gcode and self.v_sd.current_file is None
        ):
            # Already being handled; CANCEL_PRINT must not run twice. If the
            # cancel macro has started another print, the click is for that.
            return
        if not self._section_active():
            return self.orig_cancel(web_request)
        self.cancel_requested = True
        logging.info("fast_cancel: cancel requested in a guarded section")
        if self.turn_off_heaters:
            self.heaters.turn_off_all_heaters()
            self.gcode.respond_info(
                "Cancel requested: heaters off, stopping at the next"
                " guarded step"
            )
        else:
            self.gcode.respond_info(
                "Cancel requested: stopping at the next guarded step"
            )
        self.fallback_timer = self.reactor.register_timer(
            self._check_fallback, self.reactor.NOW
        )

    def _check_fallback(self, eventtime: float) -> float:
        # The section ended (no FAST_CANCEL_END, or the macro failed) before
        # anything consumed the request: hand it to Klipper's normal cancel.
        if self._section_active():
            return eventtime + FALLBACK_INTERVAL
        self._stop_fallback()
        logging.info("fast_cancel: section ended, passing cancel to Klipper")
        self.reactor.register_callback(self._run_klipper_cancel)
        return self.reactor.NEVER

    def _run_klipper_cancel(self, eventtime: float) -> None:
        # Same as Klipper's handler, which also waits for the running line.
        # The web request was already answered, so there is nobody to report an
        # error to. Klipper shuts down if one escapes a reactor callback.
        try:
            with self.gcode.get_mutex():
                # That line may have cancelled the print or loaded another file
                if self.cancel_requested:
                    self._cancel_print_or_stop()
        except Exception:
            logging.exception("fast_cancel: Klipper's cancel failed")

    def _cancel_print_or_stop(self) -> None:
        this_file = self.v_sd.current_file
        try:
            self._run_cancel(lambda: "CANCEL_PRINT")
        except Exception:
            # The macro failed before CANCEL_PRINT_BASE: stop the file as that
            # does, also if it is paused, but never another one
            if self.v_sd.current_file is this_file:
                self.v_sd.do_cancel()
            raise

    def _run_cancel(
        self, render: "Callable[[], str]", ended_file: "object | None" = None
    ) -> None:
        this_file = self.v_sd.current_file
        try:
            if self.turn_off_heaters:
                # The macro may have set new targets since the cancel arrived
                self.heaters.turn_off_all_heaters()
            self.in_cancel_gcode = True
            self.gcode.run_script_from_command(render())
        except Exception:
            # The macro may have turned one on before it failed
            if self.turn_off_heaters and self.v_sd.current_file in (
                None,
                this_file,
            ):
                self.heaters.turn_off_all_heaters()
            raise
        finally:
            self.cancel_requested = self.in_cancel_gcode = False
            self.reactor.register_callback(
                lambda eventtime: self._clear_late_pause(ended_file)
            )

    def _clear_late_pause(self, ended_file: "object | None") -> None:
        # The mutex is first come, first served, so each PAUSE that waited for
        # the cancel has run by now. It left Klipper paused without a print,
        # and Klipper would ignore pauses in the next one.
        try:
            with self.gcode.get_mutex():
                if self.v_sd.current_file in (None, ended_file):
                    # Klipper's own command, not a macro that replaces it
                    self.clear_pause(None)
        except Exception:
            logging.exception("fast_cancel: clearing the pause failed")

    def _handle_reset_file(self) -> None:
        # The print is gone, so its cancel must not reach the next one
        if self.cancel_requested and self.turn_off_heaters:
            self.heaters.turn_off_all_heaters()
        self.section = None
        self.cancel_requested = False
        self._stop_fallback()

    def _stop_fallback(self) -> None:
        if self.fallback_timer is not None:
            self.reactor.unregister_timer(self.fallback_timer)
            self.fallback_timer = None

    def _check(self, gcmd: "GCodeCommand") -> None:
        # A cancel left over from an earlier line's section counts too: that
        # print is still running, and its heaters are off
        if (
            not self.cancel_requested
            or self.in_cancel_gcode
            or self._current_line() is None
        ):
            return
        self.section = None
        self._stop_fallback()
        logging.info("fast_cancel: cancelling the print")
        # Inside the SD line, so CANCEL_PRINT_BASE stops the file at once. If
        # cancel_gcode fails, the file stays loaded, but this line ends it.
        self._run_cancel(self.cancel_template.render, self.v_sd.current_file)
        # Abort the rest of the macro that opened the section
        raise gcmd.error("Print cancelled")

    def _wait(
        self,
        gcmd: "GCodeCommand",
        is_done: "Callable[[float], bool]",
        deadline: "float | None" = None,
    ) -> None:
        if self.printer.get_start_args().get("debugoutput") is not None:
            return
        eventtime = self.reactor.monotonic()
        while not self.printer.is_shutdown():
            self._check(gcmd)
            if is_done(eventtime):
                return
            # Same as Klipper's waits: keep the toolhead's clock current
            self.toolhead.get_last_move_time()
            waketime = eventtime + POLL_INTERVAL
            if deadline is not None:
                waketime = min(waketime, deadline)
            eventtime = self.reactor.pause(waketime)

    def _lookup_heater(self, gcmd: "GCodeCommand", name: str) -> "Heater":
        try:
            return self.heaters.lookup_heater(name)
        except self.printer.config_error:
            raise gcmd.error("Unknown heater '%s'" % (name,)) from None

    # G-Code commands
    cmd_FAST_CANCEL_BEGIN_help = (
        "Start a section of a print macro that a cancel can interrupt"
    )

    def cmd_FAST_CANCEL_BEGIN(self, gcmd: "GCodeCommand") -> None:
        line = self._current_line()
        if line is None:
            gcmd.respond_info(
                "FAST_CANCEL_BEGIN: not running from a virtual_sdcard"
                " print, cancels are not guarded"
            )
            return
        self.section = line
        # A cancel from an earlier section may still be pending
        self._check(gcmd)

    cmd_FAST_CANCEL_END_help = "End the guarded section"

    def cmd_FAST_CANCEL_END(self, gcmd: "GCodeCommand") -> None:
        self._check(gcmd)
        self.section = None

    cmd_FAST_CANCEL_CHECK_help = (
        "Stop here if a cancel was requested in the guarded section"
    )

    def cmd_FAST_CANCEL_CHECK(self, gcmd: "GCodeCommand") -> None:
        self._check(gcmd)

    cmd_FAST_CANCEL_WAIT_TEMPERATURE_help = "Cancellable TEMPERATURE_WAIT"

    def cmd_FAST_CANCEL_WAIT_TEMPERATURE(self, gcmd: "GCodeCommand") -> None:
        sensor_name = gcmd.get("SENSOR")
        min_temp = gcmd.get_float("MINIMUM", float("-inf"))
        max_temp = gcmd.get_float("MAXIMUM", float("inf"), above=min_temp)
        if min_temp == float("-inf") and max_temp == float("inf"):
            raise gcmd.error(
                "Error on 'FAST_CANCEL_WAIT_TEMPERATURE':"
                " missing MINIMUM or MAXIMUM."
            )
        try:
            sensor = self.heaters.lookup_heater(sensor_name)
        except self.printer.config_error:
            sensor = self.printer.lookup_object(sensor_name, None)
        get_temp: "Callable[[float], tuple[float, float]] | None" = getattr(
            sensor, "get_temp", None
        )
        if get_temp is None:
            raise gcmd.error("Unknown sensor '%s'" % (sensor_name,))

        def is_done(eventtime: float) -> bool:
            temp = get_temp(eventtime)[0]
            return min_temp <= temp <= max_temp

        self._wait(gcmd, is_done)

    cmd_FAST_CANCEL_WAIT_HEATER_help = (
        "Cancellable wait for a heater to settle at its target, like the"
        " wait in M109/M190"
    )

    def cmd_FAST_CANCEL_WAIT_HEATER(self, gcmd: "GCodeCommand") -> None:
        heater = self._lookup_heater(gcmd, gcmd.get("HEATER"))

        def is_done(eventtime: float) -> bool:
            # M109/M190 skip a target of 0; waiting for it would never end
            target = heater.get_temp(eventtime)[1]
            return target == 0.0 or not heater.check_busy(eventtime)

        self._wait(gcmd, is_done)

    cmd_FAST_CANCEL_DWELL_help = "Cancellable dwell (G4) in seconds"

    def cmd_FAST_CANCEL_DWELL(self, gcmd: "GCodeCommand") -> None:
        seconds = gcmd.get_float("SECONDS", minval=0.0)
        self.toolhead.wait_moves()
        end = self.reactor.monotonic() + seconds
        self._wait(gcmd, lambda eventtime: eventtime >= end, deadline=end)

    def get_status(self, eventtime: float) -> dict[str, bool]:
        return {
            "active": self._section_active(),
            "cancel_requested": self.cancel_requested,
        }


def load_config(config: "Config") -> FastCancel:
    return FastCancel(config)

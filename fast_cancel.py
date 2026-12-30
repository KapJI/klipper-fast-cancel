# Let a cancel stop a print inside its macros and waits
#
# Copyright (C) 2026  Ruslan Sayfutdinov
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Klipper runs a whole G-code macro as one script. A cancel from Fluidd,
# Mainsail or KlipperScreen queues CANCEL_PRINT behind it, so a long
# START_PRINT (heating, heat soak, homing, leveling, meshing) has to finish
# before the cancel takes effect. This module takes over the cancel request
# while a print runs. It stops macros before their next command, and Klipper's
# own waits at their next check. A built-in command always finishes, with the
# scripts that it runs: homing turns the motors off if one of them fails. Then
# the reader of the print file waits until CANCEL_PRINT ends the print.
#
# It wraps private functions of Klipper:
# pyright: reportPrivateUsage=false
import contextlib
import logging

# Klipper ships no type hints. These describe only the parts used here, for
# the type checker: Python skips the block and imports nothing from it. Hints
# that use these names or "|" are in quotes: Python 3.9 evaluates the hints on
# functions and class attributes when it loads the module, and would fail.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from contextlib import AbstractContextManager
    from typing import Any, Literal, Protocol, overload

    Process = Callable[..., None]

    class Reactor(Protocol):
        NOW: float
        NEVER: float

        def monotonic(self) -> float: ...
        def pause(self, waketime: float) -> float: ...
        def register_callback(
            self, callback: Callable[[float], None]
        ) -> object: ...

    class GCodeCommand(Protocol):
        error: type[Exception]

        def get_command(self) -> str: ...
        def get_float(
            self, name: str, default: float, minval: float
        ) -> float: ...

    class GCode(Protocol):
        def register_command(
            self,
            cmd: str,
            func: "Callable[[GCodeCommand], None] | None",
        ) -> "Callable[[GCodeCommand], None] | None": ...

        _process_commands: Process

        def run_script(self, script: str) -> None: ...
        def run_script_from_command(self, script: str) -> None: ...
        def get_mutex(self) -> AbstractContextManager[object, None]: ...
        def respond_info(self, msg: str) -> None: ...

    class Heaters(Protocol):
        _get_temp: Callable[[float], str]

        def turn_off_all_heaters(self) -> None: ...

    class Toolhead(Protocol):
        def dwell(self, delay: float) -> None: ...

    class VirtualSD(Protocol):
        current_file: "object | None"
        gcode: object
        cmd_from_sd: bool
        must_pause_work: bool

        def do_cancel(self) -> None: ...
        def is_active(self) -> bool: ...

    class PauseResume(Protocol):
        sd_paused: bool

        def cmd_CLEAR_PAUSE(self, gcmd: None) -> object: ...

    class Macro(Protocol):
        cmd: Any
        template: Any
        in_script: bool

    class Context(Protocol):  # Kalico only: which script a command belongs to
        def get_root(self) -> "Context": ...
        def owns_mutex(self) -> bool: ...
        def acquire_mutex(self) -> None: ...
        def manage(self) -> AbstractContextManager[object, None]: ...

    class Printer(Protocol):
        config_error: type[Exception]
        command_error: type[Exception]

        def get_reactor(self) -> Reactor: ...
        def get_start_args(self) -> dict[str, object]: ...
        def is_shutdown(self) -> bool: ...
        def register_event_handler(
            self, event: str, callback: Callable[[], None]
        ) -> None: ...
        def set_rollover_info(self, name: str, info: str) -> None: ...
        def load_object(
            self, config: "Config", section: Literal["heaters"]
        ) -> Heaters: ...
        def lookup_objects(self) -> list[tuple[str, Any]]: ...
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
            self, name: Literal["pause_resume"], default: None
        ) -> "PauseResume | None": ...

    class Config(Protocol):
        def get_printer(self) -> Printer: ...
        def getboolean(self, option: str, default: bool) -> bool: ...
        def getlist(
            self, option: str, default: tuple[str, ...]
        ) -> "tuple[str, ...]": ...


# When git checks this file out, it writes the ID of its content here, see
# .gitattributes. Local edits do not change it, even once they are committed.
VERSION = "$Id$"

WAITS = ("M109", "M190", "TEMPERATURE_WAIT", "G4")
REPLACED = {
    "BEGIN": "nothing: delete this line",
    "END": "nothing: delete this line",
    "CHECK": "nothing: delete this line",
    "WAIT_TEMPERATURE": "TEMPERATURE_WAIT, with the full config section name"
    ' in quotes: SENSOR="heater_generic chamber"',
    "WAIT_HEATER": "M109 instead of the M104 before it, or M190 instead of"
    " M140, with the same S and T. For other heaters: TEMPERATURE_WAIT",
    "DWELL": "G4 P<milliseconds>",
}


# A script from the print file reader, and its lines. Klipper splits a script
# once it has the lock, so the lines still show whose they are after that wait
class FileLines(list[str]):
    pass


class FileScript(str):
    def split(self, *args: "Any", **kw: "Any") -> FileLines:
        return FileLines(super().split(*args, **kw))


# What the reader uses as Klipper's G-code object: only its scripts come here
class ReaderGCode:
    def __init__(self, gcode: "GCode", run_script: "Process") -> None:
        self.gcode = gcode
        self.run_script = run_script

    def __getattr__(self, name: str) -> object:
        return getattr(self.gcode, name)


class FastCancel:
    # Set when Klipper connects, before any command or cancel can arrive
    toolhead: "Toolhead"
    v_sd: "VirtualSD"
    pause_resume: "PauseResume"

    def __init__(self, config: "Config") -> None:
        self.printer = p = config.get_printer()
        self.reactor = p.get_reactor()
        self.gcode = p.lookup_object("gcode")
        self.heaters = p.load_object(config, "heaters")
        self.error = p.command_error
        self.Stop = type("PrintStopped", (self.error,), {})
        self.finish = [n.upper() for n in config.getlist("finish_macros", ())]
        self.turn_off_heaters = config.getboolean("turn_off_heaters", True)
        # The print file line that is running. On Kalico, its script context
        self.line: "Context | bool | None" = None
        # The script that started the running command can stop, and so can the
        # script that starts next
        self.script_ok = self.body_ok = False
        self.in_wait = False
        # A cancel is waiting or running, for the file that was open then
        self.pending = False
        self.file: "object | None" = None
        # Klipper repeats this line in each new klippy.log
        p.set_rollover_info(
            "fast_cancel", "fast_cancel: module version %s" % (VERSION,)
        )
        for name in REPLACED:
            self.gcode.register_command("FAST_CANCEL_" + name, self._replaced)
        p.register_event_handler("klippy:mcu_identify", self._take_commands)
        p.register_event_handler("klippy:connect", self._connect)
        p.register_event_handler(
            "virtual_sdcard:reset_file", self._handle_reset_file
        )

    def _replaced(self, gcmd: "GCodeCommand") -> None:
        name = gcmd.get_command()
        raise gcmd.error(
            "%s was removed from fast_cancel. Use instead: %s"
            % (name, REPLACED[name[len("FAST_CANCEL_") :]])
        )

    # Every [gcode_macro NAME]. Klipper also loads one that has a tab or more
    # spaces in its header, but lookup_objects("gcode_macro") leaves it out
    def _macros(self) -> "list[tuple[str, Macro]]":
        # A macro and its wrapper can both be START_PRINT here, if one section
        # has the name in lower case. So never look one up by its name
        macros: "list[tuple[str, Macro]]" = []
        for section, obj in self.printer.lookup_objects():
            words = section.split()
            if len(words) == 2 and words[0] == "gcode_macro":
                macros.append((words[1].upper(), obj))
        return macros

    # After all sections have loaded, before macros rename these commands
    def _take_commands(self) -> None:
        # Without a heated bed, M190 can be a macro. It is not a wait then
        macros = [getattr(m, "cmd", None) for _, m in self._macros()]
        for name in WAITS:
            prev = self.gcode.register_command(name, None)
            if prev is not None:
                # Not a partial: Kalico would show its docstring in HELP
                self.gcode.register_command(
                    name,
                    prev
                    if prev in macros
                    else lambda gcmd, prev=prev, name=name: self._wait(
                        prev, name, gcmd
                    ),
                )

    def _connect(self) -> None:
        self.toolhead = self.printer.lookup_object("toolhead")
        v_sd = self.printer.lookup_object("virtual_sdcard", None)
        pr = self.printer.lookup_object("pause_resume", None)
        if v_sd is None or pr is None:
            missing = "virtual_sdcard" if v_sd is None else "pause_resume"
            raise self.printer.config_error(
                "[fast_cancel] requires [%s]" % (missing,)
            )
        self.v_sd, self.pause_resume = v_sd, pr
        macros = self._macros()
        ep = getattr(self.printer.lookup_object("webhooks"), "_endpoints", {})
        if "pause_resume/cancel" not in ep or not all(
            hasattr(obj, name)
            for obj, names in (
                (self.heaters, ("_get_temp",)),
                (self.gcode, ("_process_commands",)),
                (pr, ("cmd_CLEAR_PAUSE", "sd_paused")),
                (
                    v_sd,
                    (
                        "current_file",
                        "cmd_from_sd",
                        "do_cancel",
                        "gcode",
                        "is_active",
                        "must_pause_work",
                    ),
                ),
                *((m, ("cmd", "in_script", "template")) for _, m in macros),
            )
            for name in names
        ):
            raise self._unsupported()
        self.orig_cancel = ep["pause_resume/cancel"]
        ep["pause_resume/cancel"] = self._handle_cancel
        self.orig_process = self.gcode._process_commands
        self.gcode._process_commands = self._process_commands
        v_sd.gcode = ReaderGCode(self.gcode, self._run_file_script)
        self.orig_get_temp = self.heaters._get_temp
        self.heaters._get_temp = self._get_temp
        for name in self.finish:
            if name not in dict(macros):
                raise self.printer.config_error(
                    "[fast_cancel]: there is no macro %s" % (name,)
                )
        self.cancel_macros = [m for n, m in macros if n == "CANCEL_PRINT"]
        for name, macro in macros:
            tool_change = name[:1] == "T" and name[1:].isdigit()
            finishes = tool_change or name in (*self.finish, "CANCEL_PRINT")
            self._hook_macro(macro, finishes)

    def _unsupported(self) -> Exception:
        return self.printer.config_error(
            "[fast_cancel] does not support this Klipper version (gcode,"
            " gcode_macro, heaters, virtual_sdcard, pause_resume or webhooks"
            " internals changed). Update klipper-fast-cancel, or remove"
            " [fast_cancel]."
        )

    # Before a macro runs its script, note whether that script can stop
    def _hook_macro(self, macro: "Macro", finishes: bool) -> None:
        template = macro.template
        body: object = getattr(template, "function", template)
        # Kalico's templates have both functions, but its macros call the first
        calls = getattr(getattr(macro.cmd, "__code__", None), "co_names", ())
        for name in ("run_gcode", "run_gcode_from_command"):
            if name in calls and callable(getattr(type(body), name, None)):
                break
        else:
            raise self._unsupported()

        def run(*args: "Any", **kw: "Any") -> None:
            # Kalico can replace the function when it reloads a macro
            body: object = getattr(template, "function", template)
            context = getattr(args[0], "_context", None) if args else None
            if self._ours(context):
                self.body_ok = self.script_ok and not finishes
            getattr(type(body), name)(body, *args, **kw)

        setattr(template, name, run)

    # Whether a script belongs to the print file line that is running
    def _ours(self, context: "Context | None") -> bool:
        if self.line is None or context is None:
            return self.line is not None  # Klipper: the lock keeps others out
        return context.get_root() is self.line

    def _process_commands(
        self, commands: "Iterable[str]", *args: "Any", **kw: "Any"
    ) -> None:
        context = kw.get("context", args[1] if len(args) > 1 else None)
        first = isinstance(commands, FileLines)
        if not first and not self._ours(context):
            return self.orig_process(commands, *args, **kw)
        saved = self.body_ok

        def run() -> None:
            lines = self._lines(commands, first or self.body_ok)
            self.orig_process(lines, *args, **kw)

        try:
            self._run_line(context, run) if first else run()
        finally:  # a Python macro on Kalico can run another script
            self.body_ok = saved

    def _lines(self, commands: "Iterable[str]", ok: bool) -> "Iterator[str]":
        for line in commands:
            if ok:
                self._check()
            self.script_ok, self.body_ok = ok, False
            yield line

    # After a click, the reader of the print file waits here for its cancel.
    # Until CANCEL_PRINT stops it, it looks as if it waited for the lock
    # between two lines, and it cannot reach the end of the file
    def _run_file_script(self, script: str) -> None:
        self.gcode.run_script(FileScript(script))
        if self._cancelled():
            # Or CANCEL_PRINT does not wait for the reader
            self.v_sd.cmd_from_sd = False
            while self._cancelled() and not self.v_sd.must_pause_work:
                self.reactor.pause(self.reactor.monotonic() + 0.01)

    # A line of the print file, or on_error_gcode
    def _run_line(
        self, context: "Context | None", run: "Callable[[], None]"
    ) -> None:
        self.line = True if context is None else context.get_root()
        try:
            with (
                contextlib.nullcontext()
                if context is None
                else context.manage()
            ):
                if context is not None:
                    # Kalico: or it is free again before the heaters go off
                    context.acquire_mutex()
                try:
                    run()
                except self.error:  # the console has shown it
                    if not self._cancelled():
                        raise
                if self._cancelled():
                    self.body_ok = False
                    # Before anything else that waits for the lock
                    self._heaters_off()
                    self._absolute_mode()
        finally:
            self.line = None

    # A cancel waits for the file that is open, or that has just closed
    def _cancelled(self) -> bool:
        return (
            self.pending
            and self.v_sd.current_file in (None, self.file)
            and not self.printer.is_shutdown()
        )

    def _check(self) -> None:
        if self._cancelled():
            raise self.Stop("Print cancelled")

    # Waits
    def _wait(
        self,
        prev: "Callable[[GCodeCommand], None]",
        name: str,
        gcmd: "GCodeCommand",
    ) -> None:
        if not self.script_ok or not self._ours(
            getattr(gcmd, "_context", None)
        ):
            return prev(gcmd)
        self.in_wait = True
        try:
            self._dwell(gcmd) if name == "G4" else prev(gcmd)
        finally:
            self.in_wait = False

    def _dwell(self, gcmd: "GCodeCommand") -> None:
        left = gcmd.get_float("P", 0.0, minval=0.0) / 1000.0
        while True:
            self.toolhead.dwell(min(left, 1.0))
            left -= 1.0
            if left <= 0.0:
                return
            self._check()

    # Klipper calls this on each poll of every temperature wait
    def _get_temp(self, eventtime: float) -> str:
        if self.in_wait:
            self._check()
        return self.orig_get_temp(eventtime)

    def _heaters_off(self) -> None:
        if self.turn_off_heaters:
            self.heaters.turn_off_all_heaters()

    def _absolute_mode(self) -> None:
        try:  # the stop may have come between G91 and G90
            self.gcode.run_script_from_command("G90")
        except self.error:
            logging.exception("fast_cancel: G90 failed")

    def _handle_reset_file(self) -> None:  # SDCARD_RESET_FILE or a new file
        if self.pending:
            self.pause_resume.sd_paused = False  # see _handle_cancel

    def _handle_cancel(self, web_request: object) -> object:
        if self._cancelled():
            return None  # a repeated click for the same print
        this_file = self.v_sd.current_file
        if not self.v_sd.is_active():  # paused, or nothing is printing
            return self.orig_cancel(web_request)
        self.file, self.pending = this_file, True
        if self.in_wait:  # otherwise when the running line ends
            self._heaters_off()
        self.gcode.respond_info(
            "Cancel requested: the print stops after the current step"
        )
        try:
            # CANCEL_PRINT closes the file, even after M25
            self.pause_resume.sd_paused = True
            # Again if a running step has released the lock (Kalico)
            while not self._end_print(this_file):
                self.reactor.pause(self.reactor.monotonic() + 0.05)
        finally:  # an error goes to the front end
            # Not if a click for a new print is waiting
            if self.file is this_file:
                self.pending = False
            self.reactor.register_callback(self._clear_late_pause)
        return None

    def _end_print(self, this_file: "object | None") -> bool:
        v_sd = self.v_sd
        # Wait for the line, like Klipper's own cancel
        with self.gcode.get_mutex():
            if self.line is not None or any(
                m.in_script for m in self.cancel_macros
            ):
                return False
            if this_file is None or v_sd.current_file is not this_file:
                return True  # it has ended, or another print has started
            # The user's own G90 can turn a heater on, or reset the file. After
            # a reset, CANCEL_PRINT does not run: turn the heaters off before
            self._heaters_off()
            self._absolute_mode()
            if v_sd.current_file is not this_file:
                return True
            self._heaters_off()  # the last step before CANCEL_PRINT
            try:
                self.gcode.run_script_from_command("CANCEL_PRINT")
            except Exception:
                if v_sd.current_file in (None, this_file):
                    self._heaters_off()
                raise
            finally:  # the print ends, even without CANCEL_PRINT_BASE
                if (
                    v_sd.current_file is this_file
                    and not self.printer.is_shutdown()
                ):
                    v_sd.do_cancel()
            return True

    def _clear_late_pause(self, eventtime: float) -> None:
        try:  # Klipper shuts down if a callback raises
            with self.gcode.get_mutex():
                if self.v_sd.current_file is None:
                    self.pause_resume.cmd_CLEAR_PAUSE(None)
                    self.pause_resume.sd_paused = False
        except Exception:
            logging.exception("fast_cancel: clearing the pause failed")

    def get_status(self, eventtime: float) -> dict[str, bool]:
        return {"cancel_requested": self.pending}


def load_config(config: "Config") -> FastCancel:
    return FastCancel(config)

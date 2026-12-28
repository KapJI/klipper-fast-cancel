"""Tests for fast_cancel against small fakes of the Klipper objects it uses.

The fake reactor runs on simulated time: pause() jumps the clock to the
requested wake time, running any events scheduled before it. That lets a test
deliver a cancel request in the middle of a wait and see when the wait ends.

This file may be distributed under the terms of the GNU GPLv3 license.
"""

import functools
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)
sys.path.insert(0, REPO)

import fast_cancel  # noqa: E402

# The path Klipper registers and Moonraker calls
ENDPOINT = "pause_resume/cancel"


class ConfigError(Exception):
    pass


class GCodeError(Exception):
    pass


class FakeTimer:
    def __init__(self, callback, waketime):
        self.callback = callback
        self.waketime = waketime


class FakeReactor:
    NOW = 0.0
    NEVER = 9999999999999999.0

    def __init__(self):
        self.now = 0.0
        self.events = []  # (time, fn) run by pause() when time passes
        self.timers = []
        self.callbacks = []

    def monotonic(self):
        return self.now

    def at(self, when, fn):
        self.events.append((when, fn))
        self.events.sort(key=lambda e: e[0])

    # A wait still running after this much simulated time never ends
    LIMIT = 3600.0

    def pause(self, waketime):
        if waketime > self.LIMIT:
            raise AssertionError("wait still running at t=%s" % (waketime,))
        while self.events and self.events[0][0] <= waketime:
            when, fn = self.events.pop(0)
            self.now = max(self.now, when)
            fn()
        self.now = max(self.now, waketime)
        return self.now

    def register_timer(self, callback, waketime):
        timer = FakeTimer(callback, waketime)
        self.timers.append(timer)
        return timer

    def unregister_timer(self, timer):
        self.timers.remove(timer)

    def run_timers(self):
        for timer in list(self.timers):
            if timer.waketime <= self.now:
                timer.waketime = timer.callback(self.now)
                if timer.waketime == self.NEVER and timer in self.timers:
                    self.timers.remove(timer)

    def register_callback(self, callback):
        self.callbacks.append(callback)

    def run_callbacks(self):
        callbacks, self.callbacks = self.callbacks, []
        for cb in callbacks:
            cb(self.now)


class FakeGCodeCommand:
    error = GCodeError
    _missing = object()

    def __init__(self, params=None):
        self.params = params or {}
        self.responses = []

    def get(self, name, default=_missing):
        if name in self.params:
            return self.params[name]
        if default is self._missing:
            raise self.error("Error on '%s': missing %s" % ("CMD", name))
        return default

    def get_float(self, name, default=_missing, minval=None, above=None):
        value = float(self.get(name, default))
        if minval is not None and value < minval:
            raise self.error("%s must have minimum of %s" % (name, minval))
        if above is not None and value <= above:
            raise self.error("%s must be above %s" % (name, above))
        return value

    def respond_info(self, msg):
        self.responses.append(msg)


class FakeMutex:
    """Held by the print file line that is running; waiting lets it finish."""

    def __init__(self):
        self.rest_of_line = lambda: None

    def __enter__(self):
        self.rest_of_line()

    def __exit__(self, exc_type, exc, tb):
        pass


class FakeGCode:
    error = GCodeError

    def __init__(self):
        self.handlers = {}
        self.help = {}
        self.scripts = []
        self.on_script = lambda script: None
        self.mutex = FakeMutex()
        self.responses = []

    def register_command(self, cmd, func, desc=None):
        self.handlers[cmd] = func
        self.help[cmd] = desc

    def run_script_from_command(self, script):
        self.scripts.append(script)
        self.on_script(script)

    def get_mutex(self):
        return self.mutex

    def respond_info(self, msg):
        self.responses.append(msg)

    def run(self, cmd, **params):
        gcmd = FakeGCodeCommand({k: str(v) for k, v in params.items()})
        self.handlers[cmd](gcmd)
        return gcmd


class FakeTemplate:
    def __init__(self, text):
        self.text = text

    def render(self):
        return self.text


class FakeGCodeMacro:
    def load_template(self, config, option, default):
        return FakeTemplate(config.values.get(option, default))


class FakeSensor:
    """Temperature follows temp_at(time); target is fixed."""

    def __init__(self, temp_at, target=0.0):
        self.temp_at = temp_at
        self.target = target

    def get_temp(self, eventtime):
        return self.temp_at(eventtime), self.target


class FakeHeater(FakeSensor):
    def __init__(self, temp_at, target, settled_at):
        FakeSensor.__init__(self, temp_at, target)
        self.settled_at = settled_at

    def check_busy(self, eventtime):
        return eventtime < self.settled_at


class FakeHeaters:
    def __init__(self, reactor, config_error):
        self.reactor = reactor
        self.config_error = config_error
        self.heaters = {}
        self.turned_off_at = []

    def lookup_heater(self, name):
        if name not in self.heaters:
            raise self.config_error("Unknown heater '%s'" % (name,))
        return self.heaters[name]

    def turn_off_all_heaters(self, print_time=0.0):
        self.turned_off_at.append(self.reactor.now)
        for heater in self.heaters.values():
            heater.target = 0.0


class FakeToolhead:
    def __init__(self):
        self.waited_moves = 0

    def get_last_move_time(self):
        return 0.0

    def wait_moves(self):
        self.waited_moves += 1


class FakeVirtualSD:
    def __init__(self):
        self.current_file = object()
        self.file_position = 1234
        self.cmd_from_sd = True
        self.active = True
        self.cancelled = []

    def is_active(self):
        return self.active

    def do_cancel(self):
        self.cancelled.append(self.current_file)
        self.current_file = None
        self.active = False


class FakeWebhooks:
    def __init__(self):
        self.original_calls = []
        self._endpoints = {ENDPOINT: self.original_calls.append}


class FakePauseResume:
    def __init__(self):
        self.calls = []

    def cmd_CLEAR_PAUSE(self, gcmd):
        self.calls.append("clear")


class FakePrinter:
    config_error = ConfigError

    def __init__(self):
        self.reactor = FakeReactor()
        self.gcode = FakeGCode()
        self.heaters = FakeHeaters(self.reactor, ConfigError)
        self.toolhead = FakeToolhead()
        self.vsd = FakeVirtualSD()
        self.webhooks = FakeWebhooks()
        self.pause_resume = FakePauseResume()
        self.objects = {
            "gcode": self.gcode,
            "heaters": self.heaters,
            "toolhead": self.toolhead,
            "virtual_sdcard": self.vsd,
            "webhooks": self.webhooks,
            "pause_resume": self.pause_resume,
        }
        self.handlers = {}
        self.start_args = {}
        self.log = []
        self.shutdown = False

    def get_reactor(self):
        return self.reactor

    def lookup_object(self, name, default=ConfigError):
        if name in self.objects:
            return self.objects[name]
        if default is ConfigError:
            raise ConfigError("Unknown config object '%s'" % (name,))
        return default

    def load_object(self, config, name):
        if name == "heaters":
            return self.heaters
        assert name == "gcode_macro"
        return FakeGCodeMacro()

    def register_event_handler(self, event, callback):
        self.handlers.setdefault(event, []).append(callback)

    def send_event(self, event):
        for cb in self.handlers.get(event, []):
            cb()

    def get_start_args(self):
        return self.start_args

    def is_shutdown(self):
        return self.shutdown

    def set_rollover_info(self, name, info):
        self.log.append(info)


class FakeConfig:
    def __init__(self, printer, **values):
        self.printer = printer
        self.values = values

    def get_printer(self):
        return self.printer

    def getboolean(self, option, default):
        return self.values.get(option, default)


def make_guard(**config_values):
    printer = FakePrinter()
    guard = fast_cancel.load_config(FakeConfig(printer, **config_values))
    printer.send_event("klippy:connect")
    return printer, guard


def run_fallback(printer):
    printer.reactor.run_timers()
    printer.reactor.run_callbacks()


def request_cancel(printer, web_request="web_request"):
    printer.webhooks._endpoints[ENDPOINT](web_request)


def reset_file(printer, next_file=None):
    # Klipper closes the old file and sends reset_file before it loads another
    printer.vsd.current_file = None
    printer.send_event("virtual_sdcard:reset_file")
    printer.vsd.current_file = next_file


class LoadTest(unittest.TestCase):
    def test_loads_without_importing_the_type_hints(self):
        # In a new process, because this one has already loaded the module and
        # everything unittest needs. CI runs this on Python 3.9 too.
        script = (
            "import __future__, logging, sys; before = set(sys.modules);"
            " import fast_cancel; print(*set(sys.modules) - before)"
        )
        loaded = subprocess.run(
            [sys.executable, "-S", "-c", script],
            cwd=REPO,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout.split()
        self.assertEqual(loaded, ["fast_cancel"])


class StartupTest(unittest.TestCase):
    def test_logs_which_committed_module_git_checked_out(self):
        # A git hook or `git rebase --exec` points GIT_* at the real repository
        env = {k: v for k, v in os.environ.items() if k[:4] != "GIT_"}
        with tempfile.TemporaryDirectory() as checkout:

            def git(*args):
                return subprocess.run(
                    ("git",) + args,
                    cwd=checkout,
                    env=env,
                    check=True,
                    stdout=subprocess.PIPE,
                    text=True,
                ).stdout.strip()

            for name in ("fast_cancel.py", ".gitattributes"):
                shutil.copy(os.path.join(REPO, name), checkout)
            module = os.path.join(checkout, "fast_cancel.py")
            git("init", "-q")
            git("add", ".")
            os.remove(module)
            git("checkout", "--", "fast_cancel.py")
            printer = FakePrinter()
            runpy.run_path(module)["load_config"](FakeConfig(printer))
            blob = git("rev-parse", ":fast_cancel.py")
        self.assertEqual(
            printer.log, ["fast_cancel: module version $Id: %s $" % (blob,)]
        )

    def test_reports_status_before_klipper_connects(self):
        guard = fast_cancel.load_config(FakeConfig(FakePrinter()))
        self.assertEqual(
            guard.get_status(0.0), {"active": False, "cancel_requested": False}
        )

    def test_wraps_klippers_cancel_endpoint(self):
        printer, guard = make_guard()
        self.assertEqual(
            printer.webhooks._endpoints[ENDPOINT], guard._handle_cancel_request
        )

    def test_refuses_to_start_without_pause_resume(self):
        printer = FakePrinter()
        del printer.objects["pause_resume"]
        fast_cancel.load_config(FakeConfig(printer))
        with self.assertRaisesRegex(ConfigError, r"requires \[pause_resume\]"):
            printer.send_event("klippy:connect")

    def test_refuses_to_start_when_klipper_internals_changed(self):
        for owner, attr in (
            ("vsd", "current_file"),
            ("vsd", "file_position"),
            ("vsd", "cmd_from_sd"),
            ("vsd", "do_cancel"),
            ("pause_resume", "cmd_CLEAR_PAUSE"),
            ("webhooks", "_endpoints"),
            ("webhooks", "the cancel endpoint"),
        ):
            with self.subTest(missing=attr):
                printer = FakePrinter()
                full = getattr(printer, owner)
                setattr(
                    printer,
                    owner,
                    SimpleNamespace(
                        **{
                            name: getattr(full, name)
                            for name in dir(full)
                            if name != attr and not name.startswith("__")
                        }
                    ),
                )
                printer.objects.update(
                    virtual_sdcard=printer.vsd,
                    webhooks=printer.webhooks,
                    pause_resume=printer.pause_resume,
                )
                if attr == "the cancel endpoint":
                    printer.webhooks._endpoints.clear()
                fast_cancel.load_config(FakeConfig(printer))
                with self.assertRaisesRegex(
                    ConfigError, "does not support this"
                ):
                    printer.send_event("klippy:connect")

    def test_refuses_to_start_without_virtual_sdcard(self):
        printer = FakePrinter()
        del printer.objects["virtual_sdcard"]
        fast_cancel.load_config(FakeConfig(printer))
        with self.assertRaisesRegex(
            ConfigError, r"requires \[virtual_sdcard\]"
        ):
            printer.send_event("klippy:connect")


class CancelRoutingTest(unittest.TestCase):
    def test_cancel_outside_a_section_uses_klippers_cancel(self):
        printer, guard = make_guard()
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])
        self.assertEqual(printer.heaters.turned_off_at, [])
        self.assertFalse(guard.cancel_requested)

    def test_cancel_in_a_section_turns_heaters_off_without_queueing(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        printer.reactor.now = 7.0
        request_cancel(printer)
        self.assertEqual(printer.heaters.turned_off_at, [7.0])
        self.assertEqual(printer.webhooks.original_calls, [])
        self.assertTrue(guard.get_status(7.0)["cancel_requested"])

    def test_turn_off_heaters_false_leaves_heaters_alone(self):
        printer, guard = make_guard(turn_off_heaters=False)
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        self.assertEqual(printer.heaters.turned_off_at, [])
        self.assertTrue(guard.cancel_requested)

    def test_begin_outside_an_sd_print_leaves_cancels_unguarded(self):
        printer, guard = make_guard()
        printer.vsd.cmd_from_sd = False  # e.g. START_PRINT from the console
        gcmd = printer.gcode.run("FAST_CANCEL_BEGIN")
        self.assertIn(
            "not running from a virtual_sdcard print", gcmd.responses[0]
        )
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_section_ends_when_the_sd_print_moves_to_the_next_line(self):
        # A START_PRINT without FAST_CANCEL_END must not keep swallowing
        # cancels for the rest of the print.
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        self.assertTrue(guard.get_status(0.0)["active"])
        printer.vsd.file_position += 30
        self.assertFalse(guard.get_status(0.0)["active"])
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_section_does_not_carry_over_to_a_new_file(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        printer.vsd.current_file = object()  # same position, new print
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_unconsumed_cancel_is_passed_on_once_the_section_ends(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        run_fallback(printer)  # still in the section
        self.assertEqual(printer.gcode.scripts, [])
        printer.vsd.file_position += 30  # macro ended without END
        printer.reactor.now = 0.5
        run_fallback(printer)
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])
        self.assertFalse(guard.cancel_requested)

    def test_guarded_command_on_a_later_line_consumes_the_cancel(self):
        # The heaters are off, so a wait there would never end on its own
        for command, params in (
            ("END", {}),
            ("CHECK", {}),
            ("DWELL", {"SECONDS": 600}),
            ("WAIT_TEMPERATURE", {"SENSOR": "bed", "MINIMUM": 60}),
        ):
            with self.subTest(command):
                printer, guard = make_guard()
                printer.heaters.heaters["bed"] = FakeSensor(lambda t: 25.0)
                printer.gcode.run("FAST_CANCEL_BEGIN")
                request_cancel(printer)
                printer.vsd.file_position += 30
                with self.assertRaisesRegex(GCodeError, "Print cancelled"):
                    printer.gcode.run("FAST_CANCEL_" + command, **params)
                run_fallback(printer)
                self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_failing_cancel_macro_still_stops_its_print(self):
        # For example CANCEL_PRINT parks the toolhead before homing. An error
        # that escapes a reactor callback would shut Klipper down.
        def load_another(printer):
            reset_file(printer, next_file=object())

        def pause(printer):  # ran while the cancel waited
            printer.vsd.active = False

        for when, macro, config, stopped, target in (
            ("before CANCEL_PRINT_BASE", lambda printer: None, {}, 1, 0.0),
            (
                "turn_off_heaters is off",
                lambda printer: None,
                {"turn_off_heaters": False},
                1,
                150.0,
            ),
            ("the print is paused", pause, {}, 1, 0.0),
            (
                "after CANCEL_PRINT_BASE",
                lambda printer: printer.vsd.do_cancel(),
                {},
                1,
                0.0,
            ),
            ("after starting another file", load_another, {}, 0, 150.0),
        ):
            with self.subTest(when):
                printer, guard = make_guard(**config)
                this_file = printer.vsd.current_file
                heater = printer.heaters.heaters["extruder"] = FakeSensor(
                    lambda t: 25.0
                )

                def fail(script, printer=printer, macro=macro, heater=heater):
                    macro(printer)
                    heater.target = 150.0
                    raise GCodeError("Must home axis first")

                printer.gcode.on_script = fail
                printer.gcode.run("FAST_CANCEL_BEGIN")
                request_cancel(printer)
                printer.vsd.file_position += 30
                with self.assertLogs(level="ERROR") as logs:
                    run_fallback(printer)
                self.assertIn("Must home axis first", logs.output[0])
                self.assertEqual(printer.vsd.cancelled, [this_file] * stopped)
                self.assertEqual(heater.target, target)
                request_cancel(printer)  # a later cancel still works
                self.assertEqual(
                    printer.webhooks.original_calls, ["web_request"]
                )

    def test_second_click_before_the_fallback_cancels_once(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        printer.vsd.file_position += 30  # section over, fallback not run
        request_cancel(printer)
        run_fallback(printer)
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])
        self.assertEqual(printer.webhooks.original_calls, [])

    def test_fallback_turns_heaters_off_before_cancel_print(self):
        for turn_off, expected in ((True, 0.0), (False, 250.0)):
            with self.subTest(turn_off_heaters=turn_off):
                printer, guard = make_guard(turn_off_heaters=turn_off)
                heater = printer.heaters.heaters["extruder"] = FakeSensor(
                    lambda t: 25.0
                )
                printer.gcode.run("FAST_CANCEL_BEGIN")
                request_cancel(printer)
                printer.vsd.file_position += 30

                def rest_of_line(heater=heater):
                    heater.target = 250.0  # M104 S250 in the running line

                printer.gcode.mutex.rest_of_line = rest_of_line
                seen = []
                printer.gcode.on_script = (
                    lambda script, heater=heater, seen=seen: seen.append(
                        heater.target
                    )
                )
                run_fallback(printer)
                self.assertEqual(seen, [expected])

    def test_section_opened_while_the_fallback_waits_cancels_once(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        printer.vsd.file_position += 30

        def rest_of_line():
            with self.assertRaisesRegex(GCodeError, "Print cancelled"):
                printer.gcode.run("FAST_CANCEL_BEGIN")

        printer.gcode.mutex.rest_of_line = rest_of_line
        run_fallback(printer)
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_pending_cancel_does_not_reach_the_next_print(self):
        for when in ("before the fallback", "while the fallback waits"):
            with self.subTest(when):
                printer, guard = make_guard()
                heater = printer.heaters.heaters["extruder"] = FakeSensor(
                    lambda t: 25.0
                )
                printer.gcode.run("FAST_CANCEL_BEGIN")
                request_cancel(printer)
                heater.target = 250.0  # left over from the old print
                printer.vsd.file_position += 30
                if when == "before the fallback":
                    reset_file(printer, next_file=object())
                    self.assertEqual(printer.reactor.timers, [])
                    printer.gcode.run("FAST_CANCEL_BEGIN")
                else:
                    printer.gcode.mutex.rest_of_line = functools.partial(
                        reset_file, printer, object()
                    )
                run_fallback(printer)
                self.assertEqual(printer.gcode.scripts, [])
                self.assertEqual(heater.target, 0.0)

    def test_next_print_leaves_other_heater_targets_alone(self):
        for cancel, turn_off in ((False, True), (True, False)):
            with self.subTest(cancel=cancel, turn_off_heaters=turn_off):
                printer, guard = make_guard(turn_off_heaters=turn_off)
                bed = printer.heaters.heaters["bed"] = FakeSensor(
                    lambda t: 60.0, target=60.0
                )
                printer.gcode.run("FAST_CANCEL_BEGIN")
                if cancel:
                    request_cancel(printer)
                printer.send_event("virtual_sdcard:reset_file")
                self.assertEqual(bed.target, 60.0)

    def test_repeated_cancel_clicks_are_handled_once(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        request_cancel(printer)
        self.assertEqual(len(printer.heaters.turned_off_at), 1)
        self.assertEqual(len(printer.reactor.timers), 1)


class CheckpointTest(unittest.TestCase):
    def test_check_runs_cancel_gcode_then_aborts_the_macro(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            printer.gcode.run("FAST_CANCEL_CHECK")
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])
        self.assertEqual(printer.reactor.timers, [])
        self.assertFalse(guard.cancel_requested)

    def test_click_while_cancel_gcode_runs_is_ignored(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)

        def macro(script):
            self.assertTrue(guard.get_status(0.0)["cancel_requested"])
            request_cancel(printer)

        printer.gcode.on_script = macro
        with self.assertRaises(GCodeError):
            printer.gcode.run("FAST_CANCEL_CHECK")
        self.assertEqual(printer.webhooks.original_calls, [])
        request_cancel(printer)  # a later cancel works again
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_click_on_a_print_that_the_cancel_macro_started_is_kept(self):
        for fails in (False, True):
            with self.subTest(fails=fails):
                printer, guard = make_guard()

                def macro(script, printer=printer, fails=fails):
                    printer.vsd.do_cancel()
                    request_cancel(printer)  # no file: repeated clicks
                    reset_file(printer)
                    request_cancel(printer)
                    reset_file(printer, next_file=object())
                    request_cancel(printer, "for the new print")
                    if fails:
                        raise GCodeError("Must home axis first")

                printer.gcode.on_script = macro
                printer.gcode.run("FAST_CANCEL_BEGIN")
                request_cancel(printer)
                printer.vsd.file_position += 30
                with self.assertLogs(level="INFO"):
                    run_fallback(printer)
                # Klipper's handler runs CANCEL_PRINT again after this macro.
                # Checked here because the fallback logs errors in the macro.
                self.assertEqual(
                    printer.webhooks.original_calls, ["for the new print"]
                )

    def test_guarded_command_in_the_cancel_macro_does_not_cancel_again(self):
        # A passed-on cancel can run between a failed line and its error
        # G-code, when Klipper still reports a running print file line
        for passed_on in (False, True):
            with self.subTest(passed_on=passed_on):
                printer, guard = make_guard()
                finished = []

                def macro(script, printer=printer, finished=finished):
                    printer.gcode.run("FAST_CANCEL_CHECK")
                    finished.append(script)

                printer.gcode.on_script = macro
                for cancels in (1, 2):  # the second print works too
                    printer.gcode.run("FAST_CANCEL_BEGIN")
                    request_cancel(printer)
                    if passed_on:
                        printer.vsd.file_position += 30
                        run_fallback(printer)
                    else:
                        with self.assertRaisesRegex(GCodeError, "cancelled"):
                            printer.gcode.run("FAST_CANCEL_CHECK")
                    self.assertEqual(finished, ["CANCEL_PRINT"] * cancels)

    def test_failing_cancel_gcode_still_aborts_the_macro(self):
        printer, guard = make_guard()
        heater = printer.heaters.heaters["extruder"] = FakeSensor(
            lambda t: 25.0
        )
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)

        def fail(script):
            heater.target = 150.0
            raise GCodeError("Must home axis first")

        printer.gcode.on_script = fail
        with self.assertRaisesRegex(GCodeError, "Must home axis first"):
            printer.gcode.run("FAST_CANCEL_CHECK")
        self.assertFalse(guard.cancel_requested)
        self.assertEqual(heater.target, 0.0)

    def test_check_from_the_console_leaves_the_cancel_to_the_fallback(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        printer.vsd.cmd_from_sd = False  # the print file line has ended
        printer.gcode.run("FAST_CANCEL_CHECK")
        self.assertEqual(printer.gcode.scripts, [])
        run_fallback(printer)
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_check_without_a_request_continues(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        printer.gcode.run("FAST_CANCEL_CHECK")
        self.assertEqual(printer.gcode.scripts, [])

    def test_end_consumes_a_request_made_during_the_last_step(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            printer.gcode.run("FAST_CANCEL_END")
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_begin_consumes_a_cancel_still_pending(self):
        # A nested BEGIN runs in the same line. A second guarded macro can
        # start before the fallback has passed on the first one's cancel.
        for name, moved in (("nested", 0), ("next line", 30)):
            with self.subTest(name):
                printer, guard = make_guard()
                printer.gcode.run("FAST_CANCEL_BEGIN")
                request_cancel(printer)
                printer.vsd.file_position += moved
                with self.assertRaisesRegex(GCodeError, "Print cancelled"):
                    printer.gcode.run("FAST_CANCEL_BEGIN")
                self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_heater_set_after_the_cancel_is_turned_off_again(self):
        # Klipper's own CANCEL_PRINT does not turn heaters off
        for turn_off, expected in ((True, 0.0), (False, 250.0)):
            with self.subTest(turn_off_heaters=turn_off):
                printer, guard = make_guard(turn_off_heaters=turn_off)
                heater = printer.heaters.heaters["extruder"] = FakeSensor(
                    lambda t: 25.0
                )
                printer.gcode.run("FAST_CANCEL_BEGIN")
                request_cancel(printer)
                heater.target = 250.0  # M104 S250 after a long step
                seen = []  # by the user's cancel macro

                def cancel_macro(script, heater=heater, seen=seen):
                    seen.append(heater.target)
                    heater.target = 45.0  # kept: the user's own choice

                printer.gcode.on_script = cancel_macro
                with self.assertRaises(GCodeError):
                    printer.gcode.run("FAST_CANCEL_CHECK")
                self.assertEqual(seen, [expected])
                self.assertEqual(heater.target, 45.0)

    def test_end_closes_the_section(self):
        printer, guard = make_guard()
        printer.gcode.run("FAST_CANCEL_BEGIN")
        printer.gcode.run("FAST_CANCEL_END")
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_custom_cancel_gcode_is_used(self):
        printer, guard = make_guard(cancel_gcode="MY_CANCEL REASON=guard")
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        with self.assertRaises(GCodeError):
            printer.gcode.run("FAST_CANCEL_CHECK")
        self.assertEqual(printer.gcode.scripts, ["MY_CANCEL REASON=guard"])


class LatePauseTest(unittest.TestCase):
    """A PAUSE that waited for the cancelled line runs right after it."""

    def cancel_then_pause(
        self, macro=FakeVirtualSD.do_cancel, passed_on=False, next_file=None
    ):
        printer, guard = make_guard()
        printer.gcode.on_script = lambda script: macro(printer.vsd)
        printer.gcode.run("FAST_CANCEL_BEGIN")
        request_cancel(printer)
        if passed_on:
            printer.vsd.file_position += 30
            run_fallback(printer)
        else:
            with self.assertRaises(GCodeError):
                printer.gcode.run("FAST_CANCEL_CHECK")

        def waiting_pause():
            printer.pause_resume.calls.append("PAUSE")
            if next_file is not None:
                printer.vsd.current_file = next_file

        printer.gcode.mutex.rest_of_line = waiting_pause
        return printer, guard

    def test_is_cleared_without_running_a_macro(self):
        def fail(vsd):
            raise GCodeError("Must home axis first")

        for case in ({}, {"macro": fail}, {"passed_on": True}):
            with self.subTest(**case):
                printer, guard = self.cancel_then_pause(**case)
                printer.reactor.run_callbacks()
                self.assertEqual(
                    printer.pause_resume.calls, ["PAUSE", "clear"]
                )
                self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_pause_of_a_print_that_can_go_on_is_kept(self):
        # Another file, or a CANCEL_PRINT macro that only pauses to ask first
        for case in (
            {"next_file": object()},
            {"passed_on": True, "macro": lambda vsd: None},
        ):
            with self.subTest(**case):
                printer, guard = self.cancel_then_pause(**case)
                printer.reactor.run_callbacks()
                self.assertEqual(printer.pause_resume.calls, ["PAUSE"])

    def test_failure_to_clear_does_not_shut_klipper_down(self):
        printer, guard = self.cancel_then_pause()
        guard.clear_pause = None  # calling it raises
        with self.assertLogs(level="ERROR") as logs:
            printer.reactor.run_callbacks()
        self.assertIn("clearing the pause failed", logs.output[0])


class WaitTemperatureTest(unittest.TestCase):
    def setUp(self):
        self.printer, self.guard = make_guard()
        # Bed warms 10 C per second from 20 C: reaches 60 C at t=4
        self.printer.heaters.heaters["heater_bed"] = FakeSensor(
            lambda t: 20.0 + 10.0 * t, target=60.0
        )
        self.printer.gcode.run("FAST_CANCEL_BEGIN")

    def test_returns_once_temperature_is_in_range(self):
        self.printer.gcode.run(
            "FAST_CANCEL_WAIT_TEMPERATURE",
            SENSOR="heater_bed",
            MINIMUM=60,
            MAXIMUM=61,
        )
        self.assertEqual(self.printer.reactor.now, 4.0)

    def test_cancel_during_the_wait_stops_within_one_poll(self):
        self.printer.reactor.at(2.5, lambda: request_cancel(self.printer))
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            self.printer.gcode.run(
                "FAST_CANCEL_WAIT_TEMPERATURE", SENSOR="heater_bed", MINIMUM=60
            )
        self.assertEqual(self.printer.heaters.turned_off_at[0], 2.5)
        self.assertEqual(self.printer.reactor.now, 3.0)
        self.assertEqual(self.printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_waits_on_a_temperature_sensor_object(self):
        # Chamber 25 C rising 1 C/s; MINIMUM=30 is first met at t=5
        self.printer.objects["temperature_sensor chamber"] = FakeSensor(
            lambda t: 25.0 + t
        )
        self.printer.gcode.run(
            "FAST_CANCEL_WAIT_TEMPERATURE",
            SENSOR="temperature_sensor chamber",
            MINIMUM=30,
        )
        self.assertEqual(self.printer.reactor.now, 5.0)

    def test_maximum_only_waits_for_cooling(self):
        # 100 C falling 10 C/s: first at or below 75 C at t=3 (70 C)
        self.printer.heaters.heaters["extruder"] = FakeSensor(
            lambda t: 100.0 - 10.0 * t
        )
        self.printer.gcode.run(
            "FAST_CANCEL_WAIT_TEMPERATURE", SENSOR="extruder", MAXIMUM=75
        )
        self.assertEqual(self.printer.reactor.now, 3.0)

    def test_requires_minimum_or_maximum(self):
        with self.assertRaisesRegex(GCodeError, "missing MINIMUM or MAXIMUM"):
            self.printer.gcode.run(
                "FAST_CANCEL_WAIT_TEMPERATURE", SENSOR="heater_bed"
            )

    def test_unknown_sensor_is_a_gcode_error(self):
        with self.assertRaisesRegex(GCodeError, "Unknown sensor 'nope'"):
            self.printer.gcode.run(
                "FAST_CANCEL_WAIT_TEMPERATURE", SENSOR="nope", MINIMUM=1
            )

    def test_shutdown_ends_the_wait(self):
        def shut_down():
            self.printer.shutdown = True

        self.printer.reactor.at(1.5, shut_down)
        self.printer.gcode.run(
            "FAST_CANCEL_WAIT_TEMPERATURE", SENSOR="heater_bed", MINIMUM=60
        )
        self.assertEqual(self.printer.reactor.now, 2.0)

    def test_outside_a_section_a_cancel_does_not_interrupt(self):
        # Used outside a section it is a plain wait; Klipper's own cancel
        # is queued as before.
        self.printer.gcode.run("FAST_CANCEL_END")
        self.printer.reactor.at(1.0, lambda: request_cancel(self.printer))
        self.printer.gcode.run(
            "FAST_CANCEL_WAIT_TEMPERATURE", SENSOR="heater_bed", MINIMUM=60
        )
        self.assertEqual(self.printer.reactor.now, 4.0)
        self.assertEqual(self.printer.webhooks.original_calls, ["web_request"])


class WaitHeaterTest(unittest.TestCase):
    def setUp(self):
        self.printer, self.guard = make_guard()
        self.printer.gcode.run("FAST_CANCEL_BEGIN")

    def test_waits_until_the_heater_settles(self):
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 250.0, target=250.0, settled_at=6.0
        )
        self.printer.gcode.run("FAST_CANCEL_WAIT_HEATER", HEATER="extruder")
        self.assertEqual(self.printer.reactor.now, 6.0)

    def test_target_zero_returns_at_once(self):
        # check_busy would stay true for ever; M109 S0 does not wait either
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 25.0, target=0.0, settled_at=1e9
        )
        self.printer.gcode.run("FAST_CANCEL_WAIT_HEATER", HEATER="extruder")
        self.assertEqual(self.printer.reactor.now, 0.0)

    def test_cancel_during_the_wait(self):
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 100.0, target=250.0, settled_at=60.0
        )
        self.printer.reactor.at(10.2, lambda: request_cancel(self.printer))
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            self.printer.gcode.run(
                "FAST_CANCEL_WAIT_HEATER", HEATER="extruder"
            )
        self.assertEqual(self.printer.reactor.now, 11.0)

    def test_cancel_before_the_wait_is_not_skipped(self):
        # The cancel set the target to 0, which on its own ends the wait
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 100.0, target=250.0, settled_at=60.0
        )
        request_cancel(self.printer)
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            self.printer.gcode.run(
                "FAST_CANCEL_WAIT_HEATER", HEATER="extruder"
            )

    def test_batch_mode_does_not_wait(self):
        # Like Klipper's waits, which have no temperatures in batch mode
        self.printer.start_args["debugoutput"] = "out.serial"
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 25.0, target=250.0, settled_at=60.0
        )
        self.printer.gcode.run("FAST_CANCEL_WAIT_HEATER", HEATER="extruder")
        self.assertEqual(self.printer.reactor.now, 0.0)

    def test_unknown_heater_is_a_gcode_error(self):
        with self.assertRaisesRegex(GCodeError, "Unknown heater 'nope'"):
            self.printer.gcode.run("FAST_CANCEL_WAIT_HEATER", HEATER="nope")


class DwellTest(unittest.TestCase):
    def setUp(self):
        self.printer, self.guard = make_guard()
        self.printer.gcode.run("FAST_CANCEL_BEGIN")

    def test_dwells_exactly_the_requested_time_after_moves_finish(self):
        self.printer.gcode.run("FAST_CANCEL_DWELL", SECONDS=2.5)
        self.assertEqual(self.printer.toolhead.waited_moves, 1)
        self.assertEqual(self.printer.reactor.now, 2.5)

    def test_cancel_during_a_heat_soak(self):
        self.printer.reactor.at(120.4, lambda: request_cancel(self.printer))
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            self.printer.gcode.run("FAST_CANCEL_DWELL", SECONDS=600)
        self.assertEqual(self.printer.reactor.now, 121.0)

    def test_negative_seconds_is_refused(self):
        with self.assertRaisesRegex(GCodeError, "minimum"):
            self.printer.gcode.run("FAST_CANCEL_DWELL", SECONDS=-1)


if __name__ == "__main__":
    unittest.main()

"""Tests for cancel_guard against small fakes of the Klipper objects it uses.

The fake reactor runs on simulated time: pause() jumps the clock to the
requested wake time, running any events scheduled before it. That lets a test
deliver a cancel request in the middle of a wait and see when the wait ends.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))

import cancel_guard  # noqa: E402

ENDPOINT = cancel_guard.CANCEL_ENDPOINT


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
        self.events = []      # (time, fn) run by pause() when time passes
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


class FakeGCode:
    error = GCodeError

    def __init__(self):
        self.handlers = {}
        self.help = {}
        self.scripts = []
        self.responses = []
        self.on_script = None

    def register_command(self, cmd, func, desc=None):
        self.handlers[cmd] = func
        self.help[cmd] = desc

    def run_script_from_command(self, script):
        self.scripts.append(script)
        if self.on_script is not None:
            self.on_script(script)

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


class FakeWebhooks:
    def __init__(self):
        self.original_calls = []
        self._endpoints = {ENDPOINT: self.original_calls.append}


class FakePrinter:
    config_error = ConfigError

    def __init__(self):
        self.reactor = FakeReactor()
        self.gcode = FakeGCode()
        self.heaters = FakeHeaters(self.reactor, ConfigError)
        self.toolhead = FakeToolhead()
        self.vsd = FakeVirtualSD()
        self.webhooks = FakeWebhooks()
        self.objects = {
            "gcode": self.gcode, "heaters": self.heaters,
            "toolhead": self.toolhead, "virtual_sdcard": self.vsd,
            "webhooks": self.webhooks,
        }
        self.handlers = {}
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
        return {}

    def is_shutdown(self):
        return self.shutdown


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
    guard = cancel_guard.load_config(FakeConfig(printer, **config_values))
    printer.send_event("klippy:connect")
    return printer, guard


def request_cancel(printer):
    printer.webhooks._endpoints[ENDPOINT]("web_request")


class StartupTest(unittest.TestCase):
    def test_wraps_klippers_cancel_endpoint(self):
        printer, guard = make_guard()
        self.assertEqual(
            printer.webhooks._endpoints[ENDPOINT],
            guard._handle_cancel_request)

    def test_refuses_to_start_without_pause_resume(self):
        printer = FakePrinter()
        del printer.webhooks._endpoints[ENDPOINT]
        cancel_guard.load_config(FakeConfig(printer))
        with self.assertRaisesRegex(ConfigError, r"requires \[pause_resume\]"):
            printer.send_event("klippy:connect")

    def test_refuses_to_start_when_klipper_internals_changed(self):
        printer = FakePrinter()
        del printer.vsd.cmd_from_sd
        cancel_guard.load_config(FakeConfig(printer))
        with self.assertRaisesRegex(ConfigError, "does not support this"):
            printer.send_event("klippy:connect")

    def test_refuses_to_start_without_virtual_sdcard(self):
        printer = FakePrinter()
        del printer.objects["virtual_sdcard"]
        cancel_guard.load_config(FakeConfig(printer))
        with self.assertRaisesRegex(ConfigError,
                                    r"requires \[virtual_sdcard\]"):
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
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        printer.reactor.now = 7.0
        request_cancel(printer)
        self.assertEqual(printer.heaters.turned_off_at, [7.0])
        self.assertEqual(printer.webhooks.original_calls, [])
        self.assertTrue(guard.get_status(7.0)["cancel_requested"])

    def test_turn_off_heaters_false_leaves_heaters_alone(self):
        printer, guard = make_guard(turn_off_heaters=False)
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        request_cancel(printer)
        self.assertEqual(printer.heaters.turned_off_at, [])
        self.assertTrue(guard.cancel_requested)

    def test_begin_outside_an_sd_print_leaves_cancels_unguarded(self):
        printer, guard = make_guard()
        printer.vsd.cmd_from_sd = False   # e.g. START_PRINT from the console
        gcmd = printer.gcode.run("CANCEL_GUARD_BEGIN")
        self.assertIn("not running from a virtual_sdcard print",
                      gcmd.responses[0])
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_section_ends_when_the_sd_print_moves_to_the_next_line(self):
        # A START_PRINT without CANCEL_GUARD_END must not keep swallowing
        # cancels for the rest of the print.
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        printer.vsd.file_position += 30
        self.assertFalse(guard.get_status(0.0)["active"])
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_section_does_not_carry_over_to_a_new_file(self):
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        printer.vsd.current_file = object()   # same position, new print
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_unconsumed_cancel_is_passed_on_once_the_section_ends(self):
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        request_cancel(printer)
        printer.reactor.run_timers()          # still in the section
        printer.reactor.run_callbacks()
        self.assertEqual(printer.webhooks.original_calls, [])
        printer.vsd.file_position += 30       # macro ended without END
        printer.reactor.now = 0.5
        printer.reactor.run_timers()
        printer.reactor.run_callbacks()
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])
        self.assertFalse(guard.cancel_requested)

    def test_repeated_cancel_clicks_are_handled_once(self):
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        request_cancel(printer)
        request_cancel(printer)
        self.assertEqual(len(printer.heaters.turned_off_at), 1)
        self.assertEqual(len(printer.reactor.timers), 1)


class CheckpointTest(unittest.TestCase):
    def test_check_runs_cancel_gcode_then_aborts_the_macro(self):
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        request_cancel(printer)
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            printer.gcode.run("CANCEL_GUARD_CHECK")
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])
        self.assertEqual(printer.reactor.timers, [])
        self.assertFalse(guard.cancel_requested)

    def test_check_without_a_request_continues(self):
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        printer.gcode.run("CANCEL_GUARD_CHECK")
        self.assertEqual(printer.gcode.scripts, [])

    def test_end_consumes_a_request_made_during_the_last_step(self):
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        request_cancel(printer)
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            printer.gcode.run("CANCEL_GUARD_END")
        self.assertEqual(printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_end_closes_the_section(self):
        printer, guard = make_guard()
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        printer.gcode.run("CANCEL_GUARD_END")
        request_cancel(printer)
        self.assertEqual(printer.webhooks.original_calls, ["web_request"])

    def test_custom_cancel_gcode_is_used(self):
        printer, guard = make_guard(cancel_gcode="MY_CANCEL REASON=guard")
        printer.gcode.run("CANCEL_GUARD_BEGIN")
        request_cancel(printer)
        with self.assertRaises(GCodeError):
            printer.gcode.run("CANCEL_GUARD_CHECK")
        self.assertEqual(printer.gcode.scripts, ["MY_CANCEL REASON=guard"])


class WaitTemperatureTest(unittest.TestCase):
    def setUp(self):
        self.printer, self.guard = make_guard()
        # Bed warms 10 C per second from 20 C: reaches 60 C at t=4
        self.printer.heaters.heaters["heater_bed"] = FakeSensor(
            lambda t: 20.0 + 10.0 * t, target=60.0)
        self.printer.gcode.run("CANCEL_GUARD_BEGIN")

    def test_returns_once_temperature_is_in_range(self):
        self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                               SENSOR="heater_bed", MINIMUM=60, MAXIMUM=61)
        self.assertEqual(self.printer.reactor.now, 4.0)

    def test_cancel_during_the_wait_stops_within_one_poll(self):
        self.printer.reactor.at(2.5, lambda: request_cancel(self.printer))
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                                   SENSOR="heater_bed", MINIMUM=60)
        self.assertEqual(self.printer.heaters.turned_off_at, [2.5])
        self.assertEqual(self.printer.reactor.now, 3.0)
        self.assertEqual(self.printer.gcode.scripts, ["CANCEL_PRINT"])

    def test_waits_on_a_temperature_sensor_object(self):
        # Chamber 25 C rising 1 C/s; MINIMUM=30 is first met at t=5
        self.printer.objects["temperature_sensor chamber"] = FakeSensor(
            lambda t: 25.0 + t)
        self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                               SENSOR="temperature_sensor chamber",
                               MINIMUM=30)
        self.assertEqual(self.printer.reactor.now, 5.0)

    def test_maximum_only_waits_for_cooling(self):
        # 100 C falling 10 C/s: first at or below 75 C at t=3 (70 C)
        self.printer.heaters.heaters["extruder"] = FakeSensor(
            lambda t: 100.0 - 10.0 * t)
        self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                               SENSOR="extruder", MAXIMUM=75)
        self.assertEqual(self.printer.reactor.now, 3.0)

    def test_requires_minimum_or_maximum(self):
        with self.assertRaisesRegex(GCodeError, "missing MINIMUM or MAXIMUM"):
            self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                                   SENSOR="heater_bed")

    def test_unknown_sensor_is_a_gcode_error(self):
        with self.assertRaisesRegex(GCodeError, "Unknown sensor 'nope'"):
            self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                                   SENSOR="nope", MINIMUM=1)

    def test_shutdown_ends_the_wait(self):
        def shut_down():
            self.printer.shutdown = True
        self.printer.reactor.at(1.5, shut_down)
        self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                               SENSOR="heater_bed", MINIMUM=60)
        self.assertEqual(self.printer.reactor.now, 2.0)

    def test_outside_a_section_a_cancel_does_not_interrupt(self):
        # Used outside a section it is a plain wait; Klipper's own cancel
        # is queued as before.
        self.printer.gcode.run("CANCEL_GUARD_END")
        self.printer.reactor.at(1.0, lambda: request_cancel(self.printer))
        self.printer.gcode.run("CANCEL_GUARD_WAIT_TEMPERATURE",
                               SENSOR="heater_bed", MINIMUM=60)
        self.assertEqual(self.printer.reactor.now, 4.0)
        self.assertEqual(self.printer.webhooks.original_calls,
                         ["web_request"])


class WaitHeaterTest(unittest.TestCase):
    def setUp(self):
        self.printer, self.guard = make_guard()
        self.printer.gcode.run("CANCEL_GUARD_BEGIN")

    def test_waits_until_the_heater_settles(self):
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 250.0, target=250.0, settled_at=6.0)
        self.printer.gcode.run("CANCEL_GUARD_WAIT_HEATER", HEATER="extruder")
        self.assertEqual(self.printer.reactor.now, 6.0)

    def test_target_zero_returns_at_once(self):
        # check_busy would stay true for ever; M109 S0 does not wait either
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 25.0, target=0.0, settled_at=1e9)
        self.printer.gcode.run("CANCEL_GUARD_WAIT_HEATER", HEATER="extruder")
        self.assertEqual(self.printer.reactor.now, 0.0)

    def test_cancel_during_the_wait(self):
        self.printer.heaters.heaters["extruder"] = FakeHeater(
            lambda t: 100.0, target=250.0, settled_at=60.0)
        self.printer.reactor.at(10.2, lambda: request_cancel(self.printer))
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            self.printer.gcode.run("CANCEL_GUARD_WAIT_HEATER",
                                   HEATER="extruder")
        self.assertEqual(self.printer.reactor.now, 11.0)

    def test_unknown_heater_is_a_gcode_error(self):
        with self.assertRaisesRegex(GCodeError, "Unknown heater 'nope'"):
            self.printer.gcode.run("CANCEL_GUARD_WAIT_HEATER", HEATER="nope")


class DwellTest(unittest.TestCase):
    def setUp(self):
        self.printer, self.guard = make_guard()
        self.printer.gcode.run("CANCEL_GUARD_BEGIN")

    def test_dwells_exactly_the_requested_time_after_moves_finish(self):
        self.printer.gcode.run("CANCEL_GUARD_DWELL", SECONDS=2.5)
        self.assertEqual(self.printer.toolhead.waited_moves, 1)
        self.assertEqual(self.printer.reactor.now, 2.5)

    def test_cancel_during_a_heat_soak(self):
        self.printer.reactor.at(120.4, lambda: request_cancel(self.printer))
        with self.assertRaisesRegex(GCodeError, "Print cancelled"):
            self.printer.gcode.run("CANCEL_GUARD_DWELL", SECONDS=600)
        self.assertEqual(self.printer.reactor.now, 121.0)

    def test_negative_seconds_is_refused(self):
        with self.assertRaisesRegex(GCodeError, "minimum"):
            self.printer.gcode.run("CANCEL_GUARD_DWELL", SECONDS=-1)


if __name__ == "__main__":
    unittest.main()

"""Tests for fast_cancel against small fakes of the Klipper objects it uses.

The fakes copy what a cancel depends on: the reader of the print file, the
G-code lock, macros and the pause state. The fake reactor runs on simulated
time, with each task in its own thread and only one running: pause() lets the
next task run. That lets a test click Cancel in the middle of a wait and see
when the wait ends.

This file may be distributed under the terms of the GNU GPLv3 license.
"""

import contextlib
import functools
import heapq
import itertools
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)
sys.path.insert(0, REPO)

import fast_cancel  # noqa: E402

# The path Klipper registers and Moonraker calls
ENDPOINT = "pause_resume/cancel"


class ConfigError(Exception):
    pass


class GCodeError(Exception):
    pass


class FakeReactor:
    NOW = 0.0
    NEVER = 9999999999999999.0

    def __init__(self):
        self.now = 0.0
        self.task = None  # the one that is running
        self.queue = []  # (time, order, task) for tasks that wait for a time
        self.order = itertools.count()
        self.switch = threading.Semaphore(0)
        self.errors = []

    def monotonic(self):
        return self.now

    def at(self, when, fn):
        def run():
            task.acquire()
            try:
                fn()
            except BaseException as e:  # noqa: BLE001 - run() raises it
                self.errors.append(e)
            self.switch.release()

        task = threading.Semaphore(0)
        threading.Thread(target=run, daemon=True).start()
        self.wake(task, when)

    def wake(self, task, when):
        when = max(self.now, when)
        heapq.heappush(self.queue, (when, next(self.order), task))

    # A wait still running after this much simulated time never ends
    LIMIT = 200.0

    def pause(self, waketime):
        task = self.task
        if waketime != self.NEVER:
            self.wake(task, waketime)
        self.switch.release()
        task.acquire()
        return self.now

    def run(self):
        while self.queue:
            self.now, _, self.task = heapq.heappop(self.queue)
            assert self.now <= self.LIMIT, "a wait is still running"
            self.task.release()
            self.switch.acquire()
            if self.errors:  # it would shut Klipper down
                raise self.errors[0]

    def register_callback(self, callback):
        self.at(self.now, lambda: callback(self.now))


class FakeGCodeCommand:
    error = GCodeError
    _missing = object()

    def __init__(self, line, context):
        self.command, *words = line.split()
        self.params = {w[0]: w[1:] for w in words}
        self._context = context

    def get_command(self):
        return self.command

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


class FakeMutex:
    """Tasks get the lock in the order in which they asked for it."""

    def __init__(self, reactor):
        self.reactor = reactor
        self.locked = False
        self.waiting = []

    def __enter__(self):
        if self.locked:
            self.waiting.append(self.reactor.task)
            self.reactor.pause(self.reactor.NEVER)
        self.locked = True

    def __exit__(self, exc_type=None, exc=None, tb=None):
        self.locked = bool(self.waiting)
        if self.waiting:
            self.reactor.wake(self.waiting.pop(0), self.reactor.NOW)


class FakeGCode:
    error = GCodeError

    def __init__(self, reactor):
        self.handlers = {}
        self.ran = []  # commands without a handler: steps that take no time
        self.mutex = FakeMutex(reactor)
        self.responses = []

    def register_command(self, cmd, func, desc=None):
        if func is None:
            return self.handlers.pop(cmd, None)
        self.handlers[cmd] = func

    def dispatch(self, line, context=None):
        gcmd = FakeGCodeCommand(line, context)
        try:
            self.handlers.get(gcmd.command, self.step)(gcmd)
        except self.error as e:
            self.responses.append(str(e))
            raise

    def step(self, gcmd):
        self.ran.append(gcmd.command)

    def _process_commands(self, commands, need_ack=True):
        for line in commands:
            self.dispatch(line)

    def run_script_from_command(self, script, gcmd=None):
        self._process_commands(script.split("\n"), need_ack=False)

    def run_script(self, script):
        with self.mutex:
            self.run_script_from_command(script)

    def get_mutex(self):
        return self.mutex

    def respond_info(self, msg):
        self.responses.append(msg)


class FakeKalicoContext:
    """On Kalico a script owns the lock, and its commands can release it."""

    def __init__(self, mutex, owner=False):
        self.mutex = mutex
        self.owner = owner

    def get_root(self):
        return self

    def acquire_mutex(self):
        if not self.owner:
            self.mutex.__enter__()
        self.owner = True

    def release_mutex(self):
        self.owner = False
        self.mutex.__exit__()

    @contextlib.contextmanager
    def manage(self):
        release_on_exit = not self.owner
        try:
            yield
        finally:
            if release_on_exit and self.owner:
                self.release_mutex()


class FakeKalicoGCode(FakeGCode):
    def _process_commands(self, commands, ack_callback, context):
        with context.manage():
            for line in commands:
                context.acquire_mutex()
                self.dispatch(line, context)

    # A command can pass itself on, so that its script belongs to the line
    def run_script_from_command(self, script, gcmd=None):
        context = gcmd and gcmd._context or FakeKalicoContext(self.mutex, True)
        self._process_commands(script.split("\n"), None, context)

    def run_script(self, script):
        context = FakeKalicoContext(self.mutex)
        self._process_commands(script.split("\n"), None, context)


class FakeTemplate:
    def __init__(self, gcode, text):
        self.gcode = gcode
        self.text = text

    def run_gcode_from_command(self, context=None):
        self.gcode.run_script_from_command(self.text)


class FakeKalicoScript(FakeTemplate):
    def run_gcode(self, gcmd):
        for part in self.text.split("\n\n"):  # a Python macro runs several
            commands = part.split("\n")
            self.gcode._process_commands(commands, None, gcmd._context)


class FakeKalicoTemplate:
    def __init__(self, gcode, text):
        self.gcode = gcode
        self.reload(text)

    def reload(self, text):
        self.function = FakeKalicoScript(self.gcode, text)

    def __getattr__(self, name):
        return getattr(self.function, name)


class FakeGCodeMacro:
    template_class = FakeTemplate

    def __init__(self, gcode, section, text):
        name = section.split()[-1]
        self.section = "gcode_macro " + name if name == section else section
        self.gcode, self.name = gcode, name.upper()
        self.in_script = False
        self.template = self.template_class(gcode, text)
        self.replaces = self.name in gcode.handlers
        if not self.replaces:
            gcode.register_command(self.name, self.cmd)

    def connect(self):  # with rename_existing
        if self.replaces:
            replaced = self.gcode.register_command(self.name, None)
            self.gcode.register_command(self.name, self.cmd)
            self.gcode.register_command(self.name + "_BASE", replaced)

    @contextlib.contextmanager
    def running(self, gcmd):
        if self.in_script:
            raise gcmd.error("Macro %s called recursively" % (self.name,))
        self.in_script = True
        try:
            yield
        finally:
            self.in_script = False

    def cmd(self, gcmd):
        with self.running(gcmd):
            self.template.run_gcode_from_command()


class FakeKalicoMacro(FakeGCodeMacro):
    template_class = FakeKalicoTemplate

    def cmd(self, gcmd):
        with self.running(gcmd):
            self.template.run_gcode(gcmd)


class FakeHeaters:
    def __init__(self, reactor):
        self.reactor = reactor
        self.nozzle = 0.0  # the target
        self.turned_off_at = []

    def set(self, target):
        self.nozzle = target

    def _get_temp(self, eventtime):
        return "T:20"

    def turn_off_all_heaters(self, print_time=0.0):
        self.turned_off_at.append(self.reactor.now)
        self.nozzle = 0.0


class FakeVirtualSD:
    def __init__(self, printer):
        self.printer = printer
        self.reactor = printer.reactor
        self.gcode = printer.gcode
        self.current_file = None
        self.cmd_from_sd = self.must_pause_work = self.working = False

    def is_active(self):
        return self.working

    def work(self):
        self.state = "printing"
        while self.lines and not self.must_pause_work:
            if self.gcode.get_mutex().locked:
                self.reactor.pause(self.reactor.now + 0.05)
                continue
            self.cmd_from_sd = True
            try:
                self.gcode.run_script(self.lines.pop(0))
            except GCodeError:
                with contextlib.suppress(GCodeError):
                    self.gcode.run_script("ON_ERROR")
                self.finish("error")
                break
            self.cmd_from_sd = False
        else:
            if not self.must_pause_work:
                self.current_file = None
                self.finish("complete")
        self.working = self.cmd_from_sd = False

    def finish(self, state):  # a later one does not replace it
        if self.state == "printing":
            self.state = state

    def do_pause(self):
        self.must_pause_work = self.must_pause_work or self.working
        while self.working and not self.cmd_from_sd:
            self.reactor.pause(self.reactor.now + 0.001)

    def do_resume(self):
        if self.working:
            raise GCodeError("SD busy")
        self.must_pause_work, self.working = False, True
        self.reactor.at(self.reactor.now, self.work)

    def do_cancel(self):
        if self.current_file is not None:
            self.do_pause()
            self.current_file = None
            self.finish("cancelled")

    def reset_file(self):
        if self.cmd_from_sd:
            raise GCodeError("SDCARD_RESET_FILE cannot be run from the sdcard")
        self.do_cancel()
        self.state = "standby"
        self.printer.send_event("virtual_sdcard:reset_file")

    def print_file(self, lines):
        if self.working:
            raise GCodeError("SD busy")
        self.reset_file()
        self.current_file, self.lines = object(), list(lines)
        self.do_resume()


class FakePauseResume:
    def __init__(self, printer):
        self.printer = printer
        self.is_paused = self.sd_paused = False

    def cancel_request(self, web_request):
        self.printer.gcode.run_script("CANCEL_PRINT")

    def cmd_PAUSE(self, gcmd):
        self.sd_paused = self.printer.vsd.working
        self.printer.vsd.do_pause()
        self.is_paused = True

    def cmd_RESUME(self, gcmd):
        self.printer.vsd.do_resume()
        self.is_paused = self.sd_paused = False

    def cmd_CLEAR_PAUSE(self, gcmd):
        self.is_paused = False

    def cmd_CANCEL_PRINT(self, gcmd):
        if self.printer.vsd.working or self.sd_paused:
            self.printer.vsd.do_cancel()
        self.cmd_CLEAR_PAUSE(gcmd)


class FakePrinter:
    config_error = ConfigError
    command_error = GCodeError

    def __init__(self, kalico=False):
        self.reactor = FakeReactor()
        self.gcode = (FakeKalicoGCode if kalico else FakeGCode)(self.reactor)
        self.heaters = FakeHeaters(self.reactor)
        self.toolhead = SimpleNamespace(dwell=self.dwell)
        self.vsd = FakeVirtualSD(self)
        self.pause_resume = FakePauseResume(self)
        cancel = self.pause_resume.cancel_request
        self.webhooks = SimpleNamespace(_endpoints={ENDPOINT: cancel})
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
        self.macros = []
        self.guard = None
        self.absolute = True
        self.dwells = []
        self.answers = []  # to the front end, for each click
        for cmd, func in {
            "G4": lambda gcmd: self.dwell(gcmd.get_float("P") / 1000),
            "G90": lambda gcmd: setattr(self, "absolute", True),
            "G91": lambda gcmd: setattr(self, "absolute", False),
            "M104": lambda gcmd: self.heaters.set(gcmd.get_float("S")),
            "M109": self.wait_for_heat,
            "M190": self.wait_for_heat,
            "TEMPERATURE_WAIT": self.wait_for_heat,
            "HOME": self.home,
            "MANUAL_PROBE": self.manual_probe,
            "BED_TILT": self.manual_probe,
            "FAIL": self.fail,
            "RELOAD": lambda gcmd: self.macros[0].template.reload("HOME\nb"),
            "LOOK": self.look,
            "M24": lambda gcmd: self.vsd.do_resume(),
            "M25": lambda gcmd: self.vsd.do_pause(),
            "PAUSE": self.pause_resume.cmd_PAUSE,
            "RESUME": self.pause_resume.cmd_RESUME,
            "CANCEL_PRINT": self.pause_resume.cmd_CANCEL_PRINT,
            "SDCARD_RESET_FILE": lambda gcmd: self.vsd.reset_file(),
            "SDCARD_PRINT_FILE": lambda gcmd: self.vsd.print_file(self.next),
        }.items():
            self.gcode.register_command(cmd, func)

    def dwell(self, delay):
        self.dwells.append(delay)
        self.reactor.pause(self.reactor.now + delay)

    # Heating takes a minute, with a poll each second
    def wait_for_heat(self, gcmd):
        for _ in range(60):
            if not self.shutdown:
                self.heaters._get_temp(self.reactor.now)
                self.reactor.pause(self.reactor.now + 1)

    # A built-in command that runs a script, like homing with a probe
    def home(self, gcmd):
        self.reactor.pause(self.reactor.now + 10)
        self.gcode.run_script_from_command("PROBE_DOWN", gcmd)
        self.gcode.ran.append("homed")

    # On Kalico they release the lock while they wait for the user
    def manual_probe(self, gcmd):
        gcmd._context.release_mutex()
        self.reactor.pause(self.reactor.now + 10)
        gcmd._context.acquire_mutex()
        if gcmd.get_command() == "BED_TILT":
            self.home(gcmd)

    def fail(self, gcmd):
        raise GCodeError("step failed")

    # An emergency stop does not wait for the lock
    def shut_down(self):
        self.shutdown = self.vsd.must_pause_work = True
        handlers = self.gcode.handlers
        handlers.update(dict.fromkeys(handlers, self.fail))
        self.gcode.step = self.fail

    # What a macro sees
    def look(self, gcmd):
        status = self.guard.get_status(0) if self.guard else {}
        flags = {
            "absolute": self.absolute,
            "paused": self.pause_resume.is_paused,
            "requested": status.get("cancel_requested"),
        }
        seen = [
            "nozzle=%d" % (self.heaters.nozzle,),
            *filter(flags.get, flags),
        ]
        self.gcode.ran.append(" ".join(seen))

    def end(self):
        return self.gcode.ran, self.vsd.state, self.heaters.nozzle

    def click(self):
        try:
            self.webhooks._endpoints[ENDPOINT]("web_request")
            self.answers.append("ok")
        except GCodeError as e:
            self.answers.append(str(e))

    def type(self, script):
        if script == "M112":
            return self.shut_down()
        with contextlib.suppress(GCodeError):  # the console shows it
            self.gcode.run_script(script)

    def get_reactor(self):
        return self.reactor

    def lookup_object(self, name, default=ConfigError):
        if name in self.objects:
            return self.objects[name]
        if default is ConfigError:
            raise ConfigError("Unknown config object '%s'" % (name,))
        return default

    def lookup_objects(self, module=None):
        others = ("gcode_macro", "gcode_macro ", "heater_generic chamber")
        found = [
            *self.objects.items(),
            *((name, object()) for name in others),
            *((m.section, m) for m in self.macros),
        ]
        if module is None:
            return found
        return [
            (name, obj)
            for name, obj in found
            if name == module or name.startswith(module + " ")
        ]

    def load_object(self, config, name):
        assert name == "heaters"
        return self.heaters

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

    getlist = getboolean


# Print the lines of a file, with clicks on Cancel and typed console scripts at
# the given times. Without a config, this is Klipper without the module
def run_print(
    file,
    config=None,
    clicks=(),
    typed=(),
    kalico=False,
    next="NEW",
    missing=None,
    **macros,
):
    printer = FakePrinter(kalico)
    printer.gcode.register_command(missing, None)
    if config is not None:
        printer.guard = fast_cancel.load_config(FakeConfig(printer, **config))
    macros.setdefault("CANCEL_PRINT", "LOOK\nCANCEL_PRINT_BASE")
    macro = FakeKalicoMacro if kalico else FakeGCodeMacro
    for section, text in macros.items():
        printer.macros.append(macro(printer.gcode, section, text))
    printer.send_event("klippy:mcu_identify")
    for macro in printer.macros:
        macro.connect()
    printer.send_event("klippy:connect")
    printer.next = next.split()
    printer.vsd.print_file(file)
    for when in clicks:
        printer.reactor.at(when, printer.click)
    for when, script in typed:
        printer.reactor.at(when, functools.partial(printer.type, script))
    printer.reactor.run()
    return printer


class LoadTest(unittest.TestCase):
    def test_loads_without_importing_the_type_hints(self):
        # In a new process, because this one has already loaded the module and
        # everything unittest needs. CI runs this on Python 3.9 too.
        script = (
            "import contextlib, logging, sys; before = set(sys.modules);"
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
        self.assertEqual(guard.get_status(0.0), {"cancel_requested": False})

    def test_refuses_to_start_without_pause_resume(self):
        printer = FakePrinter()
        del printer.objects["pause_resume"]
        fast_cancel.load_config(FakeConfig(printer))
        with self.assertRaisesRegex(ConfigError, r"requires \[pause_resume\]"):
            printer.send_event("klippy:connect")

    def test_refuses_to_start_when_klipper_internals_changed(self):
        for owner, attr in (
            ("vsd", "current_file"),
            ("vsd", "cmd_from_sd"),
            ("vsd", "do_cancel"),
            ("vsd", "gcode"),
            ("vsd", "is_active"),
            ("vsd", "must_pause_work"),
            ("pause_resume", "cmd_CLEAR_PAUSE"),
            ("pause_resume", "sd_paused"),
            ("gcode", "_process_commands"),
            ("heaters", "_get_temp"),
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
                    gcode=printer.gcode,
                    heaters=printer.heaters,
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

    def test_refuses_to_start_when_it_cannot_hook_a_macro(self):
        # Otherwise a cancel would not stop that macro, and nothing says so.
        # Kalico's templates also have Klipper's function, which nothing calls
        for kind in (FakeGCodeMacro, FakeKalicoMacro):
            for missing in ("cmd", "in_script", "template", "function"):
                with self.subTest(kind=kind.__name__, missing=missing):
                    printer = FakePrinter(kind is FakeKalicoMacro)
                    macro = kind(printer.gcode, "START", "a")
                    parts = {
                        "section": macro.section,
                        "cmd": macro.cmd,
                        "in_script": False,
                        "template": macro.template,
                    }
                    if missing in parts:
                        del parts[missing]
                    elif kind is FakeKalicoMacro:
                        macro.template.function = FakeTemplate(
                            printer.gcode, "a"
                        )
                    else:
                        parts["template"] = object()
                    printer.macros.append(SimpleNamespace(**parts))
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

    def test_refuses_an_unknown_name_in_finish_macros(self):
        with self.assertRaisesRegex(ConfigError, "no macro PARK"):
            run_print([], {"finish_macros": ("park",)}, DOCK="a")

    def test_old_commands_name_their_replacement(self):
        for command, replacement in (
            ("BEGIN", "delete this line"),
            ("END", "delete this line"),
            ("CHECK", "delete this line"),
            ("WAIT_TEMPERATURE", 'SENSOR="heater_generic chamber"'),
            ("WAIT_HEATER", "M109 instead of the M104"),
            ("DWELL", "G4 P"),
        ):
            printer = run_print(["FAST_CANCEL_" + command, "b"], {})
            self.assertIn(replacement, str(printer.gcode.responses))
            self.assertEqual(printer.vsd.state, "error")


# What CANCEL_PRINT has to see: heaters off, absolute mode, cancel_requested
SAFE = "nozzle=0 absolute requested"
HOMED = ["PROBE_DOWN", "homed"]  # what the built-in HOME does in 10 s
HOT = "M104 S60\nG91"
SHORT_LINES = [HOT] + ["G4 P100"] * 40


class PrintTest(unittest.TestCase):
    kalico = False

    # HOME takes 10 s, so by default the click comes while it runs
    def print(self, *file, config=None, clicks=(2,), **kw):
        return run_print(file, config or {}, clicks, kalico=self.kalico, **kw)

    def assert_cancelled(self, ran, *file, **kw):
        with self.subTest(file=file, **kw):
            printer = self.print(*file, **kw)
            self.assertEqual(printer.gcode.ran, [*ran, SAFE])
            self.assertEqual(printer.vsd.state, "cancelled")
            self.assertEqual(printer.answers[0], "ok")
            self.assertFalse(printer.pause_resume.is_paused)
            self.assertFalse(printer.pause_resume.sd_paused)
            self.assertFalse(printer.guard.pending)
        return printer


class FakesTest(unittest.TestCase):
    """The fakes behave like Klipper without the module."""

    def test_cancel_waits_for_the_whole_macro(self):
        printer = run_print(
            ["START", "b"], clicks=[1], START=HOT + "\nHOME\na"
        )
        ran = [*HOMED, "a", "nozzle=60"]
        self.assertEqual(printer.end(), (ran, "cancelled", 60))


class StopTest(PrintTest):
    """What stops after a click, and what finishes first."""

    def test_macros_stop_before_their_next_command(self):
        START, INNER = HOT + "\nINNER\nc", "a\nHOME\nb"
        printer = self.assert_cancelled(
            ["a", *HOMED], "START", "d", START=START, INNER=INNER
        )
        # When the line ends, not at the click: a script may wait for heat
        self.assertEqual(printer.heaters.turned_off_at[0], 10)

    def test_macro_and_its_wrappers_stop(self):
        # Klipper calls [gcode_macro start] and [gcode_macro START] the same
        macros = {"start": "a\nHOME\nb", "START": "START_BASE\nc"}
        self.assert_cancelled(["a", *HOMED], "START", "d", **macros)
        waits = {"start": "M190 S60\nb", "START": "START_BASE\nc"}
        self.assert_cancelled([], "START", "d", **waits)
        # finish_macros and the names of tool changes mean all of them
        config = {"finish_macros": ("start",)}
        ran = ["a", *HOMED, "b", "c"]
        self.assert_cancelled(ran, "START", "d", config=config, **macros)
        macros = {"t0": macros["start"], "T0": "T0_BASE\nc"}
        self.assert_cancelled(ran, "T0", "d", **macros)

    def test_macros_with_other_spaces_in_the_section_name_stop(self):
        for section in (
            "gcode_macro\tSTART",
            " gcode_macro START",
            "gcode_macro  start",
        ):
            for text in ("HOME\nb", "M190 S60\nb"):
                ran = [*HOMED] if "HOME" in text else []
                self.assert_cancelled(ran, "START", "d", **{section: text})
            config = {"finish_macros": ("START",)}
            self.assert_cancelled(
                [*HOMED, "b"], "START", config=config, **{section: "HOME\nb"}
            )

    def test_macro_that_owns_a_wait_command_is_no_wait(self):
        # Klipper has no M190 without a heated bed, so a macro can be M190
        for own, wait in (("M190", "M109"), ("M109", "M190")):
            text = wait + " S60\na"
            for macros in (
                {own: text},
                {own: "DOCK\nb", "DOCK": text},
                {own.lower(): text},
            ):
                ran = ["a", "b"] if "DOCK" in macros else ["a"]
                printer = self.assert_cancelled(
                    ran,
                    own,
                    "d",
                    config={"finish_macros": (own,)},
                    missing=own,
                    **macros,
                )
                self.assertEqual(printer.heaters.turned_off_at[0], 60)
            self.assert_cancelled([], own, "d", missing=own, **{own: text})
            # A macro around the real wait: only finish_macros protects it
            wrapper = {own: own + "_BASE S60\na"}
            self.assert_cancelled([], own, "d", **wrapper)
            config = {"finish_macros": (own,)}
            printer = self.assert_cancelled(
                ["a"], own, "d", config=config, **wrapper
            )
            self.assertEqual(printer.heaters.turned_off_at[0], 60)

    def test_macro_that_replaces_a_command_stops(self):
        for name in ("HOME", "PAUSE", "T", "TOOL1"):  # not tool changes
            self.assert_cancelled([], name, **{name: "G4 P3000\nb"})

    def test_waits_stop_at_their_next_check(self):
        for wait in ("M109 S60", "M190 S60", "TEMPERATURE_WAIT", "G4 P60000"):
            for line in (wait, "START"):
                printer = self.assert_cancelled(
                    [], line, clicks=[10.5], START=wait + "\nb"
                )
                self.assertEqual(printer.heaters.turned_off_at[:2], [10.5, 11])

    def test_waits_without_a_click_take_as_long_as_before(self):
        for wait, end in (("M190 S60", 60), ("G4 P2500", 2.5)):
            printer = self.print(wait, clicks=())
            self.assertEqual(
                (printer.vsd.state, printer.reactor.now), ("complete", end)
            )
        self.assertEqual(printer.dwells, [1, 1, 0.5])

    def test_negative_dwell_is_refused(self):
        printer = self.print("G4 P-1", clicks=())
        self.assertIn("minimum", str(printer.gcode.responses))

    def test_built_in_commands_finish_with_their_scripts(self):
        printer = self.assert_cancelled(
            ["a", "homed"], "G4 P1000", "HOME", "b", PROBE_DOWN="M109 S60\na"
        )
        self.assertEqual(printer.heaters.turned_off_at[0], 71)

    def test_listed_macros_and_tool_changes_finish(self):
        for name in ("DOCK", "T0", "T12"):
            macros = {"DOCK": "", "START": name + "\nb", "INNER": "M190 S60"}
            macros[name] = "G4 P5000\nINNER\na"
            config = {"finish_macros": ("dock",)}
            printer = self.assert_cancelled(
                ["a"], "START", config=config, **macros
            )
            self.assertEqual(printer.heaters.turned_off_at[0], 65)

    def test_macro_from_the_console_finishes(self):
        typed = [(0.55, "TYPED")]
        self.assert_cancelled(
            [*HOMED, "a"], *SHORT_LINES, typed=typed, TYPED="HOME\na"
        )

    def test_every_line_ends_the_same_way(self):
        # Also the last line of the file, and one that has failed or paused
        macros = {
            "LISTED": "HOME",
            "FAILS": "HOME\nFAIL",
            "PAUSES": "M25\nHOME",
        }
        config = {"finish_macros": tuple(macros)}
        for line in ("HOME", *macros):
            for rest in ((), ("b",)):
                self.assert_cancelled(
                    HOMED, HOT, line, *rest, config=config, **macros
                )

    def test_error_without_a_click_is_klippers_own(self):
        printer = self.print("START", "c", clicks=(), START="a\nFAIL\nb")
        self.assertEqual(printer.end(), (["a", "ON_ERROR"], "error", 0))
        self.assertEqual(printer.heaters.turned_off_at, [])


class CancelTest(PrintTest):
    """How a click ends the print, whatever else is going on."""

    def test_repeated_clicks_cancel_once(self):
        # The last two come while CANCEL_PRINT runs, before and after it has
        # closed the file
        macro = "M109 S60\nCANCEL_PRINT_BASE\nM109 S60\nLOOK"
        printer = self.assert_cancelled(
            HOMED, "HOME", clicks=[1, 2, 15, 75], CANCEL_PRINT=macro
        )
        self.assertEqual(printer.answers, ["ok"] * 4)
        self.assertEqual(len(printer.gcode.responses), 1)

    def test_print_without_a_click_is_klippers_own(self):
        cancel = "M104 S60\nG91\nCANCEL_PRINT"
        for typed, ran, *expected in (
            ([(1, "c")], ["c", "b"], "complete", 0),
            ([(1, "SDCARD_PRINT_FILE")], ["b"], "complete", 0),  # SD busy
            ([(1, "PAUSE"), (30, "c\nRESUME")], ["c", "b"], "complete", 0),
            ([(1, "M104 S60\nSDCARD_RESET_FILE")], [], "standby", 60),
            ([(1, cancel)], ["nozzle=60"], "cancelled", 60),
        ):
            kw = {"typed": typed, "START": "HOME\na", "kalico": self.kalico}
            for config in (None, {}):  # None: without the module
                with self.subTest(typed=typed, config=config):
                    printer = run_print(["START", "b"], config, **kw)
                    ran_all = [*HOMED, "a", *ran]
                    self.assertEqual(printer.end(), (ran_all, *expected))

    def test_console_macros_finish_around_a_failed_line(self):
        # The line fails at 10 s. Its error G-code waits behind A, and B waits
        # behind that. Neither A nor B is a line of the file
        macros = {
            "A": "G4 P3000\na",
            "B": "G4 P3000\nb",
            "FAILS": "HOME\nFAIL",
        }
        macros["ON_ERROR"] = "error\nG4 P3000\nhandled"
        for clicks, ran, nozzle in (
            ((), ["a", "error", "handled", "b"], 60),
            ((12,), ["a", "b", SAFE], 0),
            ((14,), ["a", "error", "b", SAFE], 0),
            # The file is no longer running, so this is Klipper's own cancel
            ((17,), ["a", "error", "handled", "b", "nozzle=60"], 60),
        ):
            with self.subTest(clicks=clicks):
                typed = [(1, "A"), (11, "B")]
                printer = self.print(
                    HOT, "FAILS", "c", clicks=clicks, typed=typed, **macros
                )
                self.assertEqual(printer.end(), (HOMED + ran, "error", nozzle))
                self.assertEqual(printer.vsd.current_file is None, nozzle == 0)

    def test_click_without_a_running_print_is_klippers_own(self):
        for file, typed, *expected in (
            ([HOT], (), ["nozzle=60"], "complete", 60),
            ([HOT + "\nPAUSE"], (), ["nozzle=60 paused"], "cancelled", 60),
            ([], [(1, "TYPED")], [*HOMED, "a", "nozzle=60"], "complete", 60),
        ):
            printer = self.print(
                *file, clicks=[5], typed=typed, TYPED=HOT + "\nHOME\na"
            )
            self.assertEqual(printer.end(), tuple(expected))
            self.assertEqual(printer.heaters.turned_off_at, [])

    def test_queued_commands_cannot_undo_the_safe_state(self):
        # They run after the line, which already ends safely, with the lock
        kw = {
            "typed": [(1, "LOOK\nM104 S99\nG91")],
            "START": HOT + "\nHOME\nb",
        }
        self.assert_cancelled(
            [*HOMED, SAFE], "START", G90="G4 P100\nG90_BASE", **kw
        )
        printer = self.print("START", config={"turn_off_heaters": False}, **kw)
        seen = ["nozzle=60 absolute requested", "nozzle=99 absolute requested"]
        self.assertEqual(printer.gcode.ran, HOMED + seen)

    def test_target_set_by_the_cancel_macro_is_kept(self):
        macro = "LOOK\nCANCEL_PRINT_BASE\nM104 S45"
        printer = self.assert_cancelled(HOMED, "HOME", CANCEL_PRINT=macro)
        self.assertEqual(printer.heaters.nozzle, 45)

    def test_replaced_g90_cannot_undo_the_safe_state(self):
        # The typed command makes the click come between two lines of the file
        typed = [(0.55, "G4 P1000")]
        reset = "SDCARD_RESET_FILE"
        new = reset + "\nSDCARD_PRINT_FILE"
        # The target is 60 at the click. CANCEL_PRINT, which would add what it
        # sees, does not run once the file is gone
        for command, turn_off, *expected in (
            ("M104 S150", True, [SAFE], "cancelled", 0),
            (reset, True, [], "standby", 0),
            (new, True, ["NEW"], "complete", 0),
            (reset, False, [], "standby", 60),
            (new, False, ["NEW"], "complete", 60),
        ):
            with self.subTest(command=command, turn_off=turn_off):
                printer = self.print(
                    *SHORT_LINES,
                    clicks=[1],
                    typed=typed,
                    config={"turn_off_heaters": turn_off},
                    G90="G90_BASE\n" + command,
                )
                self.assertEqual(printer.end(), tuple(expected))

    def test_failing_g90_does_not_stop_the_cancel(self):
        with self.assertLogs(level="ERROR") as logs:
            self.assert_cancelled(HOMED, "HOME", G90="FAIL")
        self.assertIn("G90 failed", logs.output[0])

    def test_print_ends_even_if_the_cancel_macro_does_not_end_it(self):
        self.assert_cancelled(HOMED, "HOME", "b", CANCEL_PRINT="LOOK")

    def test_failing_cancel_macro_still_ends_the_print(self):
        # For example CANCEL_PRINT parks the toolhead before homing
        new = "CANCEL_PRINT_BASE\nSDCARD_PRINT_FILE\n"
        for typed, macro, turn_off, *expected in (
            ("", "", True, HOMED, "cancelled", 0),
            ("", "", False, HOMED, "cancelled", 99),
            ("PAUSE", "", True, HOMED, "cancelled", 0),
            ("", "CANCEL_PRINT_BASE\n", True, HOMED, "cancelled", 0),
            # The new print keeps its target
            ("", new, True, [*HOMED, "NEW"], "complete", 99),
        ):
            config = {"turn_off_heaters": turn_off}
            cancel = macro + "M104 S99\nFAIL"
            printer = self.print(
                "HOME",
                "b",
                typed=[(1, typed)] if typed else (),
                config=config,
                CANCEL_PRINT=cancel,
            )
            self.assertEqual(printer.end(), tuple(expected))
            self.assertEqual(printer.answers, ["step failed"])
            self.assertFalse(printer.guard.pending)

    def test_cancel_works_again_after_a_failed_one(self):
        printer = self.print(
            "HOME",
            clicks=[2, 32],
            typed=[(30, "SDCARD_PRINT_FILE")],
            next="HOME b",
            CANCEL_PRINT="LOOK\nFAIL",
        )
        self.assertEqual(printer.end(), ([*HOMED, SAFE] * 2, "cancelled", 0))

    def test_cancel_macro_can_use_the_macro_that_was_stopped(self):
        cancel = "PARK\nLOOK\nCANCEL_PRINT_BASE"
        self.assert_cancelled(
            ["parked"], "PARK", PARK="M109 S60\nparked", CANCEL_PRINT=cancel
        )

    def test_file_that_replaces_the_print_is_not_touched(self):
        new = "SDCARD_RESET_FILE\nSDCARD_PRINT_FILE"
        for typed, turn_off, ran, state, nozzle in (
            ([(1, "SDCARD_RESET_FILE")], True, [], "standby", 0),
            (
                [(1, "SDCARD_RESET_FILE"), (3, "SDCARD_PRINT_FILE")],
                True,
                ["nozzle=0 absolute"],
                "complete",
                0,
            ),
            ([(1, new)], False, ["nozzle=60 absolute"], "complete", 60),
            ([(1, HOT + "\n" + new)], True, ["nozzle=60"], "complete", 60),
        ):
            with self.subTest(typed=typed):
                printer = self.print(
                    "M104 S60",
                    "HOME",
                    "b",
                    typed=typed,
                    next="LOOK",
                    config={"turn_off_heaters": turn_off},
                )
                self.assertEqual(printer.end(), (HOMED + ran, state, nozzle))
                self.assertFalse(printer.pause_resume.sd_paused)

    def test_click_on_the_next_print_is_kept(self):
        # The first click still waits, or its CANCEL_PRINT is running. That
        # macro starts a print each time: nobody cancels the third one
        start = "SDCARD_PRINT_FILE\nG4 P5000"
        cancel = "LOOK\nCANCEL_PRINT_BASE\n"
        three = [*HOMED, SAFE, SAFE, *HOMED, "b"]
        for typed, macro, ran, answer in (
            (
                [(1, "SDCARD_RESET_FILE\n" + start)],
                cancel + "a",
                [*HOMED, SAFE, "a"],
                "ok",
            ),
            ([], cancel + start, three, "ok"),
            ([], cancel + start + "\nFAIL", three, "step failed"),
        ):
            printer = self.print(
                "HOME",
                clicks=[2, 12],
                typed=typed,
                next="HOME b",
                CANCEL_PRINT=macro,
            )
            self.assertEqual(printer.gcode.ran, ran)
            self.assertEqual(printer.answers, [answer] * 2)

    def test_typed_cancel_decides_about_the_heaters(self):
        # It closes the file, even after M25, so it runs once. If it fails, the
        # click runs it again
        for end, ran in (("CANCEL_PRINT_BASE", []), ("FAIL", [SAFE, *HOMED])):
            printer = self.print(
                *SHORT_LINES,
                typed=[(0.55, "CANCEL_PRINT")],
                CANCEL_PRINT="LOOK\nHOME\nM25\n" + end,
            )
            ran = ["nozzle=60", *HOMED, *ran]
            self.assertEqual(printer.end()[:2], (ran, "cancelled"))

    def test_click_after_a_typed_cancel_has_closed_the_file(self):
        macro = "LOOK\nCANCEL_PRINT_BASE\nG4 P5000"
        printer = self.print(
            *SHORT_LINES, typed=[(0.55, "CANCEL_PRINT")], CANCEL_PRINT=macro
        )
        self.assertEqual(printer.end(), (["nozzle=60"] * 2, "cancelled", 60))

    def test_print_cannot_go_on_after_a_click(self):
        for typed in ("M24", "PAUSE\nRESUME", "M25\nM24", "SDCARD_PRINT_FILE"):
            self.assert_cancelled(HOMED, "HOME", "b", typed=[(1, typed)])

    def test_cancel_macro_sees_that_the_print_is_paused(self):
        printer = self.print("HOME", "b", typed=[(1, "PAUSE")])
        self.assertEqual(
            printer.gcode.ran, [*HOMED, "nozzle=0 absolute paused requested"]
        )

    def test_print_that_cancels_itself_is_not_cancelled_again(self):
        # Click while CANCEL_PRINT runs, or after it has closed the file
        for when, ran in ((1, HOMED), (12, HOMED * 2)):
            printer = self.print(
                "START",
                clicks=[when],
                START="CANCEL_PRINT\nHOME\nb",
                CANCEL_PRINT="HOME\nCANCEL_PRINT_BASE",
            )
            self.assertEqual(printer.end(), (ran, "cancelled", 0))

    def test_shutdown_keeps_klippers_own_error(self):
        # In a wait, in another step, and while the reader waits for the cancel
        for step, clicks, typed, ran, state in (
            ("M190 S60", (), [(3, "M112")], [], "error"),
            ("M190 S60", [2.2], [(2.5, "M112")], [], "error"),
            ("HOME", [2], [(3, "M112")], [], "error"),
            ("HOME", [2], [(1, "G4 P9000"), (12, "M112")], HOMED, "printing"),
        ):
            with (
                self.subTest(step=step, typed=typed),
                mock.patch("logging.exception"),
            ):
                printer = self.print(
                    "START",
                    "c",
                    clicks=clicks,
                    typed=typed,
                    START=step + "\nb",
                )
                self.assertEqual(printer.end()[:2], (ran, state))
                self.assertEqual(
                    printer.answers, ["step failed"] * len(clicks)
                )
                self.assertFalse(printer.vsd.working)
                self.assertIsNotNone(printer.vsd.current_file)
                self.assertLess(printer.reactor.now, 20)

    def test_pause_that_comes_after_the_cancel_is_cleared(self):
        # But not a pause of the next print
        for typed, macro, paused in (
            ("PAUSE", "CANCEL_PRINT_BASE", False),
            ("PAUSE", "FAIL", False),
            ("SDCARD_PRINT_FILE\nPAUSE", "CANCEL_PRINT_BASE", True),
        ):
            printer = self.print(
                "HOME", typed=[(3, typed)], CANCEL_PRINT=macro
            )
            self.assertEqual(printer.pause_resume.is_paused, paused)

    def test_failure_to_clear_the_pause_does_not_shut_klipper_down(self):
        clear = mock.patch.object(
            FakePauseResume, "cmd_CLEAR_PAUSE", side_effect=ValueError
        )
        with clear, self.assertLogs(level="ERROR") as logs:
            self.print("HOME", CANCEL_PRINT="LOOK")
        self.assertIn("clearing the pause failed", logs.output[0])


class KalicoStopTest(StopTest):
    kalico = True

    def test_python_macro_stops_at_its_next_command(self):
        self.assert_cancelled(["a", *HOMED], "START", START="a\n\nHOME\n\nb")

    def test_reloaded_macro_stops(self):
        self.assert_cancelled(HOMED, "RELOAD", "START", START="a")


class KalicoCancelTest(CancelTest):
    kalico = True

    def test_command_that_releases_the_lock_finishes(self):
        # The console can use the printer meanwhile
        typed = [(3, "a"), (4, "M25")]
        self.assert_cancelled(["a", *HOMED], "BED_TILT", typed=typed)
        # A console macro that has started before the line finishes too
        self.assert_cancelled(
            ["a", *HOMED],
            "G4 P1000",
            "BED_TILT",
            typed=[(0.5, "TYPED")],
            TYPED="MANUAL_PROBE\nM190 S60\nINNER",
            INNER="a",
        )

        # And one that has started in the line before
        typed = [(1, "MANUAL_PROBE\na")]
        self.assert_cancelled(
            ["a"], "MANUAL_PROBE", "M190 S60", clicks=[30], typed=typed
        )

    def test_typed_cancel_that_releases_the_lock_runs_once(self):
        macro = "LOOK\nMANUAL_PROBE\nCANCEL_PRINT_BASE"
        printer = self.print(
            *SHORT_LINES, typed=[(0.55, "CANCEL_PRINT")], CANCEL_PRINT=macro
        )
        self.assertEqual(printer.gcode.ran, ["nozzle=60"])
        self.assertEqual(printer.answers, ["ok"])
        # Also if it is the inner one of two, typed with its new name
        macros = {
            "cancel_print": "a\nMANUAL_PROBE\nb",
            "CANCEL_PRINT": "LOOK\nCANCEL_PRINT_BASE",
        }
        typed = [(0.55, "CANCEL_PRINT_BASE")]
        ran = ["a", "b", SAFE, "a", "b"]
        printer = self.print(*SHORT_LINES, typed=typed, **macros)
        self.assertEqual(printer.end()[:2], (ran, "cancelled"))
        self.assertEqual(printer.answers, ["ok"])


if __name__ == "__main__":
    unittest.main()

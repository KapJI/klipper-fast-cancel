"""Tests for install.sh against a throwaway Klipper checkout.

This file may be distributed under the terms of the GNU GPLv3 license.
"""

import os
import pathlib
import subprocess
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
ENTRY = "klippy/extras/fast_cancel.py"
PLUGIN_ENTRY = "klippy/plugins/fast_cancel.py"
OLD_ENTRY = "klippy/extras/cancel_guard.py"


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # The space checks quoting; "klipper" is the default folder in HOME
        self.home = pathlib.Path(tmp.name, "a home")
        self.klipper = self.home / "klipper"
        (self.klipper / "klippy" / "extras").mkdir(parents=True)
        self.git("init", "-q")
        self.link = self.klipper / ENTRY
        self.exclude = self.klipper / ".git" / "info" / "exclude"
        self.exclude.parent.mkdir(exist_ok=True)
        self.exclude.write_text("*.orig\n")

    def git(self, *args):
        return subprocess.run(
            ("git",) + args,
            cwd=self.klipper,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def install(self, *args):
        return subprocess.run(
            (str(REPO / "install.sh"),) + args,
            env=dict(os.environ, HOME=str(self.home)),
            capture_output=True,
            text=True,
        )

    def test_installs_a_link_hidden_from_klippers_git_status(self):
        for run in ("first", "repeated"):
            with self.subTest(run):
                self.assertEqual(self.install().returncode, 0)
                self.assertEqual(self.link.resolve(), REPO / "fast_cancel.py")
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(
                    self.exclude.read_text(), "*.orig\n" + ENTRY + "\n"
                )

    def test_uninstall_restores_the_checkout(self):
        self.install()
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(self.exclude.read_text(), "*.orig\n")

    def test_keeps_an_exclude_line_without_a_final_newline(self):
        self.exclude.write_text("*.orig")
        self.install()
        self.assertEqual(self.exclude.read_text(), "*.orig\n" + ENTRY + "\n")

    def test_uninstall_can_leave_the_exclude_file_empty(self):
        self.exclude.write_text(ENTRY + "\n")
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertEqual(self.exclude.read_text(), "")

    def test_uninstall_ignores_a_leftover_temporary_file(self):
        self.install()
        leftover = self.exclude.with_name("exclude.tmp")
        leftover.write_text("stale\n")
        leftover.chmod(0o400)
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertEqual(self.exclude.read_text(), "*.orig\n")

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_failed_uninstall_keeps_the_exclude_file(self):
        self.install()
        before = self.exclude.read_text()
        self.exclude.parent.chmod(0o500)  # no new file can be made here
        self.addCleanup(self.exclude.parent.chmod, 0o700)
        self.assertNotEqual(self.install("--uninstall").returncode, 0)
        self.assertEqual(self.exclude.read_text(), before)

    def test_leaves_a_file_that_is_not_a_link_alone(self):
        self.link.write_text("mine")
        self.assertEqual(self.install().returncode, 1)
        self.install("--uninstall")
        self.assertEqual(self.link.read_text(), "mine")

    def make_kalico(self):
        plugins = self.klipper / "klippy" / "plugins"
        plugins.mkdir()
        (plugins / "__init__.py").touch()
        return self.klipper / PLUGIN_ENTRY

    def test_kalico_gets_the_link_in_plugins_only(self):
        # By default it refuses to start if the module is in extras too
        for before in ("nothing", "a link in extras"):
            with self.subTest(before):
                self.setUp()
                if before != "nothing":
                    self.install()
                plugin = self.make_kalico()
                self.assertEqual(self.install().returncode, 0)
                self.assertEqual(plugin.resolve(), REPO / "fast_cancel.py")
                self.assertFalse(os.path.lexists(self.link))
                self.assertEqual(
                    self.exclude.read_text(), "*.orig\n" + PLUGIN_ENTRY + "\n"
                )
                self.assertEqual(self.install("--uninstall").returncode, 0)
                self.assertFalse(os.path.lexists(plugin))
                self.assertEqual(self.exclude.read_text(), "*.orig\n")

    def test_kalico_switched_back_to_klipper_gets_the_link_in_extras(self):
        plugin = self.make_kalico()
        self.install()
        # git removes only its own file, so the folder stays
        plugin.with_name("__init__.py").unlink()
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.link.resolve(), REPO / "fast_cancel.py")
        self.assertFalse(os.path.lexists(plugin))

    def test_uninstall_finds_the_link_in_either_folder(self):
        self.install()
        self.make_kalico()
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(self.exclude.read_text(), "*.orig\n")

    def test_kalico_with_a_copy_in_extras_is_refused(self):
        plugin = self.make_kalico()
        self.link.write_text("mine")
        old = self.klipper / OLD_ENTRY
        old.symlink_to("/gone/klipper-cancel-guard/cancel_guard.py")
        result = self.install()
        self.assertEqual(result.returncode, 1)
        self.assertIn(ENTRY + " exists and is not a link", result.stderr)
        self.assertFalse(os.path.lexists(plugin))
        self.assertEqual(self.link.read_text(), "mine")
        self.assertTrue(old.is_symlink())

    def test_removes_the_link_made_under_the_old_name(self):
        old = self.klipper / OLD_ENTRY
        for args in ((), ("--uninstall",)):
            with self.subTest(args):
                # Its project folder was renamed or removed since
                old.symlink_to("/gone/klipper-cancel-guard/cancel_guard.py")
                self.exclude.write_text(OLD_ENTRY + "\n*.orig\n")
                self.assertEqual(self.install(*args).returncode, 0)
                self.assertFalse(os.path.lexists(old))
                self.assertNotIn(OLD_ENTRY, self.exclude.read_text())

    def test_leaves_other_files_with_the_old_name_alone(self):
        old = self.klipper / OLD_ENTRY
        old.write_text("mine")
        self.install()
        self.assertEqual(old.read_text(), "mine")
        old.unlink()
        # The old installer made only absolute links to cancel_guard.py
        for target in ("/custom/other.py", "../custom/cancel_guard.py"):
            for args in ((), ("--uninstall",)):
                with self.subTest(target=target, args=args):
                    old.symlink_to(target)
                    self.assertEqual(self.install(*args).returncode, 0)
                    self.assertTrue(old.is_symlink())
                    old.unlink()

    def test_klipper_dir_option_selects_the_checkout(self):
        moved = self.klipper.rename(self.home / "other")
        self.assertEqual(self.install().returncode, 1)
        self.assertEqual(self.install("-k", str(moved)).returncode, 0)
        self.assertTrue((moved / ENTRY).is_symlink())


if __name__ == "__main__":
    unittest.main()

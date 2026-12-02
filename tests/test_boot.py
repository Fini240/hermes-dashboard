"""Boot into Linux / Windows: the job's phases and the remote commands (no PC needed)."""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("dashboard", Path(__file__).resolve().parents[1] / "hermes-dashboard-server.py")
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)


class FakePC:
    """Plays the PC: a list of OSes that answer on successive polls (None = unreachable)."""
    def __init__(self, seq):
        self.seq, self.calls = list(seq), []

    def seen(self):
        return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]


def run_job(seq, target, reboot=(True, "restarting"), wake=(True, "sent")):
    pc = FakePC(seq)
    with patch.object(dashboard, "_seen_os", pc.seen), \
         patch.object(dashboard, "wake", lambda: wake) as _, \
         patch.object(dashboard, "reboot_into", lambda t: (pc.calls.append(t), reboot)[1]), \
         patch.object(dashboard.time, "sleep", lambda s: None), \
         patch.object(dashboard, "mark_view", lambda: None):
        dashboard._boot.update(target=target, phase="waking", message="", at=0)
        dashboard._boot_job(target)
    return dashboard.boot_status(), pc.calls


class BootJobTests(unittest.TestCase):
    def test_running_os_already_right(self):
        st, calls = run_job(["linux"], "linux")
        self.assertEqual(st["phase"], "done")
        self.assertEqual(calls, [])

    def test_running_restarts_into_other(self):
        st, calls = run_job(["linux", "linux", None, None, "windows"], "windows")
        self.assertEqual(calls, ["windows"])
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["message"], "Windows is running")

    def test_asleep_wakes_then_switches(self):
        st, calls = run_job([None, None, "linux", "linux", None, "windows"], "windows")
        self.assertEqual(calls, ["windows"])
        self.assertEqual(st["phase"], "done")

    def test_asleep_wakes_into_wanted_os_no_restart(self):
        st, calls = run_job([None, None, "windows"], "windows")
        self.assertEqual(calls, [])
        self.assertEqual(st["phase"], "done")

    def test_wake_failure(self):
        st, calls = run_job([None], "linux", wake=(False, "relay down"))
        self.assertEqual(st["phase"], "failed")
        self.assertIn("relay down", st["message"])

    def test_reboot_failure(self):
        st, calls = run_job(["linux"], "windows", reboot=(False, "efibootmgr could not set BootNext"))
        self.assertEqual(st["phase"], "failed")
        self.assertIn("BootNext", st["message"])

    def test_never_comes_back(self):
        with patch.object(dashboard, "BOOT_SWITCH_S", 0.01):
            st, _ = run_job(["linux", None], "windows")
        self.assertEqual(st["phase"], "failed")


class BootActionTests(unittest.TestCase):
    def setUp(self):
        dashboard._boot.update(target=None, phase="idle", message="", at=None)

    def test_rejects_unknown_os(self):
        self.assertFalse(dashboard.boot_action("macos")[0])

    def test_already_running(self):
        with patch.object(dashboard, "_seen_os", lambda: "linux"):
            ok, msg = dashboard.boot_action("linux")
        self.assertTrue(ok)
        self.assertIn("already", msg)

    def test_one_job_at_a_time(self):
        dashboard._boot.update(target="windows", phase="restarting")
        with patch.object(dashboard, "_seen_os", lambda: "linux"):
            ok, msg = dashboard.boot_action("linux")
        self.assertFalse(ok)
        self.assertIn("already switching", msg)


class RemoteCommandTests(unittest.TestCase):
    def test_linux_targets_windows_entry(self):
        sent = {}
        with patch.object(dashboard, "pc_os", lambda: "linux"), \
             patch.object(dashboard, "_ssh_action", lambda t, r, *a: (sent.update(t=t, r=r), (True, ""))[1]):
            dashboard.reboot_into("windows")
        self.assertTrue(sent["t"].startswith("root@"))
        self.assertIn("want='Windows Boot Manager'", sent["r"])
        self.assertIn("efibootmgr -q -n", sent["r"])

    def test_windows_targets_linux_by_label(self):
        sent = {}
        with patch.object(dashboard, "pc_os", lambda: "windows"), \
             patch.object(dashboard, "_win_cmd", lambda ps: ps), \
             patch.object(dashboard, "_ssh_action", lambda t, r, *a: (sent.update(r=r), (True, ""))[1]):
            dashboard.reboot_into("linux")
            self.assertIn("$want = 'CachyOS'", sent["r"])
            dashboard.reboot_into("windows")
            self.assertIn("$want = '{bootmgr}'", sent["r"])

    def test_unreachable(self):
        with patch.object(dashboard, "pc_os", lambda: None):
            self.assertFalse(dashboard.reboot_into("windows")[0])


if __name__ == "__main__":
    unittest.main()

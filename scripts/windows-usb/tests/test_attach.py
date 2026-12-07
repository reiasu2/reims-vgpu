"""Check how short physical USB sessions report the enumeration result."""
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from attach import SessionState, bridge, forward, main
from driver_pipe import Driver, SessionCancelled, driver_session, powershell, worker_arguments
from usb_hub import Connection


class ImmediateExporter:
    def __init__(self, target):
        self.target = target

    def start(self):
        self.target()

    def is_alive(self):
        return False

    def join(self):
        pass


class ShortSessionTest(unittest.TestCase):
    def bridge_with_short_session(self, read_descriptor):
        device = SimpleNamespace(descriptor_read=False)
        guest = SimpleNamespace(monitor=lambda: nullcontext(Mock()))

        def export_then_disconnect(_listener, _guest, device, _done, _present):
            device.descriptor_read = read_descriptor

        with patch("attach.Thread", ImmediateExporter), \
                patch("attach.export_device", side_effect=export_then_disconnect), \
                patch("attach.remove_guest_device") as cleanup:
            try:
                return bridge(guest, device, lambda: True)
            finally:
                cleanup.assert_called_once()

    def test_read_before_mode_change_remains_successful(self):
        self.assertTrue(self.bridge_with_short_session(read_descriptor=True))

    def test_no_read_or_attachment_reports_timeout(self):
        with self.assertRaises(TimeoutError):
            self.bridge_with_short_session(read_descriptor=False)


class RunningExporter(ImmediateExporter):
    def start(self):
        pass

    def is_alive(self):
        return True


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.state = SessionState(self.folder)

    def read_state(self):
        return json.loads((self.folder / "state.json").read_text(encoding="utf-8"))

    def test_state_updates_are_atomic_and_descriptor_read_is_sticky(self):
        self.state.report("starting", "Preparing")
        replace = Path.replace
        snapshots = []

        def flaky_replace(temp, destination):
            snapshots.append(self.read_state())
            if len(snapshots) == 1:
                raise PermissionError("fixture reader holds the status file")
            return replace(temp, destination)

        with patch.object(Path, "replace", flaky_replace):
            self.state.report("attaching", "Attaching")
        self.assertEqual([row["phase"] for row in snapshots], ["starting", "starting"])
        self.state.descriptor_read()
        self.state.report("released", "Released")
        self.assertEqual(self.read_state(), {"phase": "released", "message": "Released", "pid": os.getpid(),
                                            "descriptor_read": True})
        self.assertEqual(sorted(x.name for x in self.folder.iterdir()), ["state.json"])

    def test_managed_bridge_outlives_cli_deadline_until_cancelled(self):
        device = SimpleNamespace(descriptor_read=True)
        guest = SimpleNamespace(monitor=lambda: nullcontext(Mock()))
        times = [0]

        def clock_sleep(_seconds):
            times[0] += 1000
            if times[0] == 2000:
                (self.folder / "cancel.request").touch()

        with patch("attach.Thread", RunningExporter), patch("attach.monotonic", lambda: times[0]), \
                patch("attach.sleep", clock_sleep), patch("attach.remove_guest_device") as cleanup, \
                self.assertRaises(SessionCancelled), redirect_stdout(StringIO()):
            bridge(guest, device, lambda: True, self.state)
        self.assertEqual(times[0], 2000)
        self.assertTrue(self.read_state()["descriptor_read"])
        cleanup.assert_called_once()

    def test_cancel_during_replug_sends_release_and_reports_unplug(self):
        driver = Driver.__new__(Driver)
        driver.stream, driver.api, driver.process = Mock(), Mock(), 123
        driver.connect = Mock()
        driver.api.WaitForSingleObject.return_value = 0
        driver.buffer = bytearray(b'{"state":"unplug"}\n{"state":"restored"}\n')
        self.state.report("replug", "Reconnect")
        (self.folder / "cancel.request").touch()
        with patch("driver_pipe.Driver", return_value=driver) as create, self.assertRaises(SessionCancelled), \
                redirect_stdout(StringIO()):
            with driver_session(self.folder, "VALID-ASCII-SELECTOR", managed=True, report=self.state.report) as active:
                active.expect("probe", cancelled=self.state.cancelled)
        self.assertEqual([call.args for call in driver.stream.write.call_args_list], [(b"VALID-ASCII-SELECTOR\n",), (b"R",)])
        self.assertEqual(self.read_state()["phase"], "unplug")
        create.assert_called_once_with(self.folder, managed=True)
        driver.api.CloseHandle.assert_called_once_with(driver.process)

    def test_managed_worker_flag_is_opt_in(self):
        self.assertIn("-ManagedSession", worker_arguments(self.folder, "token", True))
        self.assertNotIn("-ManagedSession", worker_arguments(self.folder, "token", False))

    def test_bundled_powershell_does_not_depend_on_path(self):
        helper = self.folder / "helper" / "driver_pipe.py"
        bundled = self.folder / "deps" / "powershell" / "pwsh.exe"
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        with patch("driver_pipe.__file__", str(helper)), patch("driver_pipe.shutil.which") as search:
            self.assertEqual(powershell(), str(bundled))
            search.assert_not_called()

    def test_release_preserves_a_pending_recovery_error(self):
        driver = Driver.__new__(Driver)
        driver.stream, driver.api, driver.process = Mock(), Mock(), 123
        driver.api.WaitForSingleObject.return_value = 0
        driver.message = Mock(side_effect=[{"state": "unplug"}, {"state": "error", "message": "Recovery is pending."},
                                           OSError("driver worker closed its connection")])
        with self.assertRaisesRegex(OSError, "Recovery is pending"), redirect_stdout(StringIO()):
            driver.release(self.state.report)
        self.assertEqual(self.read_state()["phase"], "unplug")
        driver.stream.write.assert_called_once_with(b"R")
        driver.stream.close.assert_called_once()

    def test_pre_cancelled_session_releases_without_enumeration_or_capture(self):
        (self.folder / "cancel.request").touch()
        with patch("attach.list_devices") as listing:
            self.assertEqual(main(["--vm-dir", str(self.folder), "--driver-dir", str(self.folder),
                                   "--session-dir", str(self.folder)]), 0)
        self.assertEqual(self.read_state()["phase"], "released")
        self.assertFalse(self.read_state()["descriptor_read"])
        listing.assert_not_called()



def hub_at(*addresses):
    """A hub reporting the captured model at each address in turn; None for an empty port."""
    descriptor = bytearray(18)
    descriptor[8:14] = bytes.fromhex("ac05ab121107")
    descriptor[17] = 5
    hub = Mock()
    hub.connection.side_effect = [None if address is None else Connection(bytes(descriptor), 1, 3, address)
                                  for address in addresses]
    return hub


class ReattachTest(unittest.TestCase):
    """Forwarding after an Apple mode change: one reattachment, and no error lost."""
    identity = (0x05AC, 0x12AB, 0x0711)

    def forward(self, hub, bridges, reappears=True):
        capture = SimpleNamespace(identity=self.identity, address=4)
        later = SimpleNamespace(identity=self.identity, address=9)
        opened = []
        guest = SimpleNamespace(pid=1, current_pid=lambda: 1)
        state = Mock()

        def open_device(info, _configurations):
            opened.append(info.address)
            return Mock()

        with patch("attach.bridge", side_effect=bridges),                 patch("attach.superspeed_for_session", return_value=False),                 patch("attach.MeasuredUsbDevice"),                 patch("attach.wait_for_reappear", return_value=(later, {1}) if reappears else None) as wait:
            try:
                return forward(guest, hub, self.identity, capture, {1}, open_device, state, lambda: False)
            finally:
                self.opened, self.waited, self.reported = opened, wait.call_count, state.report.call_args_list

    def test_a_session_ending_at_the_same_address_ends_the_forwarding(self):
        self.assertTrue(self.forward(hub_at(4), [True]))
        self.assertEqual((self.opened, self.waited), ([4], 0))

    def test_an_error_without_re_enumeration_is_reported(self):
        with self.assertRaisesRegex(OSError, "transfer failed"):
            self.forward(hub_at(4), [OSError("transfer failed")])
        self.assertEqual((self.opened, self.waited), ([4], 0))

    def test_a_mode_change_reattaches_once_at_the_new_address(self):
        self.assertTrue(self.forward(hub_at(9, 12), [OSError("device went away"), True]))
        self.assertEqual((self.opened, self.waited), ([4, 9], 1))
        self.assertEqual(self.reported[0].args[0], "attaching")

    def test_the_descriptor_read_before_the_mode_change_still_counts(self):
        self.assertTrue(self.forward(hub_at(None), [True, False]))
        self.assertEqual(self.opened, [4, 9])

    def test_an_error_after_reattaching_is_reported(self):
        with self.assertRaisesRegex(OSError, "second"):
            self.forward(hub_at(9), [OSError("first"), OSError("second")])

    def test_an_error_is_reported_when_the_device_does_not_return(self):
        with self.assertRaisesRegex(OSError, "first"):
            self.forward(hub_at(None), [OSError("first")], reappears=False)
        self.assertEqual((self.opened, self.waited), ([4], 1))

    def test_a_clean_end_without_the_device_returning_keeps_the_proof(self):
        self.assertTrue(self.forward(hub_at(None), [True], reappears=False))


if __name__ == "__main__":
    unittest.main()

"""Cover device selection and admission without changing Windows USB state."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from attach import choose_device, confirm_selection, device_key, main, read_configuration
from usb_device import UsbDevice, filtered_device
from usb_hub import Connection, forwardable_configurations


def connection(identity, active, count):
    descriptor = bytearray.fromhex("12 01 00 02 00 00 00 40 00 00 00 00 00 00 00 00 00 00")
    struct.pack_into("<HHH", descriptor, 8, *identity)
    descriptor[17] = count
    return Connection(bytes(descriptor), active, 3, 5)


def configuration(value, cls=0xFF, subclass=0, protocol=0):
    return bytes((9, 2, 18, 0, 1, value, 0, 0x80, 50, 9, 4, 0, 0, 0, cls, subclass, protocol, 0))


def candidate(instance, product, revision, port):
    return {
        "id": f"USB\\VID_05AC&PID_{product:04X}\\{instance}",
        "name": "Apple USB Device",
        "hardware_id": f"USB\\VID_05AC&PID_{product:04X}&REV_{revision:04X}",
        "hub_instance": "USB\\ROOT_HUB30\\FIXTURE",
        "hub_port": port,
    }


class SelectionTest(unittest.TestCase):
    def test_identical_models_require_an_instance_selection(self):
        first = candidate("FIXTURE_ONE", 0x12A8, 0x1000, 1)
        second = candidate("FIXTURE_TWO", 0x12A8, 0x1000, 2)
        with redirect_stdout(StringIO()), self.assertRaises(ValueError):
            choose_device([first, second], None)
        self.assertIs(choose_device([second, first], device_key(second)), second)

    def test_selection_is_rechecked_after_elevation(self):
        device = candidate("FIXTURE", 0x12AB, 0x0711, 2)
        selected = dict(device, instance_id=device["id"])
        self.assertTrue(confirm_selection(device, selected))
        self.assertFalse(confirm_selection(device, dict(selected, hub_port=3)))
        self.assertFalse(confirm_selection(device, dict(selected, hardware_id=device["hardware_id"].replace("0711", "1503"))))

    def test_read_only_list_omits_the_instance_id(self):
        device = candidate("UNPUBLISHED_SERIAL", 0x12A8, 0x1000, 1)
        output = StringIO()
        with patch("attach.list_devices", return_value=[device]), redirect_stdout(output):
            self.assertEqual(main(["--list"]), 0)
        self.assertIn(device_key(device), output.getvalue())
        self.assertNotIn("UNPUBLISHED_SERIAL", output.getvalue())

    def test_json_candidates_preflight_and_hide_instance_data(self):
        eligible = candidate("UNPUBLISHED_SERIAL", 0x12A8, 0x1000, 1)
        eligible["name"] = "USB " + eligible["id"]
        ineligible = candidate("OTHER_SERIAL", 0x12AB, 0x0711, 2)
        first, second = Mock(), Mock()
        first.connection.return_value = connection((0x05AC, 0x12A8, 0x1000), 1, 1)
        first.configuration.return_value = configuration(1)
        second.connection.return_value = connection((0x05AC, 0x12AB, 0x0711), 1, 1)
        second.configuration.return_value = configuration(1, cls=8)
        output = StringIO()
        with patch("attach.list_devices", return_value=[eligible, ineligible]), \
                patch("attach.Hub", side_effect=(first, second)), redirect_stdout(output):
            self.assertEqual(main(["--list-json"]), 0)
        data = output.getvalue()
        rows = json.loads(data)
        self.assertEqual(rows[0], {"key": device_key(eligible), "name": "USB composite device", "vid": "05AC", "pid": "12A8",
                                   "port": 1, "eligible": True, "reason": ""})
        self.assertFalse(rows[1]["eligible"])
        self.assertIn("storage", rows[1]["reason"])
        self.assertNotIn("UNPUBLISHED_SERIAL", data)
        self.assertNotIn("OTHER_SERIAL", data)
        self.assertNotIn("ROOT_HUB30", data)
        first.close.assert_called_once()
        second.close.assert_called_once()


class DescriptorTest(unittest.TestCase):
    def test_initial_configuration_number_and_device_vendor_are_data_driven(self):
        hub = Mock()
        hub.connection.return_value = connection((0x1234, 0x5678, 0x0100), 2, 1)
        hub.configuration.return_value = configuration(2)
        info, forwarded = read_configuration(hub, (0x1234, 0x5678, 0x0100))
        self.assertEqual(info.config, 2)
        self.assertEqual(forwarded, {2})

    def test_storage_and_boot_input_need_a_different_handoff(self):
        hub = Mock()
        info = connection((0x1234, 0x5678, 0x0100), 1, 3)
        hub.configuration.side_effect = (configuration(1), configuration(2, 8), configuration(3, 3, 1, 1))
        self.assertEqual(forwardable_configurations(hub, info), {1})
        hub.configuration.side_effect = (configuration(1, 8), configuration(2), configuration(3))
        with self.assertRaisesRegex(ValueError, "active configuration"):
            forwardable_configurations(hub, info)

    def test_guest_cannot_switch_to_a_protected_configuration(self):
        device = UsbDevice.__new__(UsbDevice)
        device.configurations = frozenset({1})
        with self.assertRaisesRegex(OSError, "dedicated host handoff"):
            device.control((0, 9, 2, 0, 0), b"")

    def test_duplicate_filtered_identity_is_rejected(self):
        backend = Mock()
        backend.enumerate_devices.return_value = ["first", "second"]
        identity = (0x05AC, 0x12AB, 0x0711)
        backend.get_device_descriptor.return_value = SimpleNamespace(
            idVendor=identity[0], idProduct=identity[1], bcdDevice=identity[2], bNumConfigurations=5,
        )
        with self.assertRaisesRegex(OSError, "unique"):
            filtered_device(backend, connection(identity, 5, 5))

    def filtered(self, info, devices):
        """`devices`: (identity, configuration count, filter address) for each exposed device."""
        backend = Mock()
        backend.enumerate_devices.return_value = list(range(len(devices)))
        backend.get_device_descriptor.side_effect = lambda raw: SimpleNamespace(
            idVendor=devices[raw][0][0], idProduct=devices[raw][0][1], bcdDevice=devices[raw][0][2],
            bNumConfigurations=devices[raw][1],
        )
        with patch("usb_device.usb.core.Device",
                   side_effect=lambda raw, _backend: SimpleNamespace(raw=raw, address=devices[raw][2], bus=1)):
            return filtered_device(backend, info)[0]

    def test_apple_mode_change_picks_the_instance_at_the_hub_address(self):
        old, new = (0x05AC, 0x12AB, 0x0711), (0x05AC, 0x12AB, 0x0712)
        info = Connection(connection(new, 1, 5).descriptor, 1, 3, 9)
        self.assertEqual(self.filtered(info, [(old, 4, 7), (new, 5, 9)]), 1)
        self.assertEqual(self.filtered(info, [(new, 5, 9), (old, 4, 7)]), 0)

    def test_apple_mode_change_accepts_the_only_instance_of_its_model(self):
        info = connection((0x05AC, 0x12AB, 0x0712), 1, 5)
        self.assertEqual(self.filtered(info, [((0x05AC, 0x12AB, 0x0711), 4, None)]), 0)
        with self.assertRaisesRegex(OSError, "unique"):
            self.filtered(info, [((0x05AC, 0x12AB, 0x0711), 4, None), ((0x05AC, 0x12AB, 0x0711), 4, None)])

    def test_other_vendors_need_an_exact_unique_match(self):
        expected = (0x1234, 0x5678, 0x0100)
        info = Connection(connection(expected, 1, 2).descriptor, 1, 3, 9)
        self.assertEqual(self.filtered(info, [((0x1234, 0x5679, 0x0100), 2, 9), (expected, 2, 4)]), 1)
        for exposed in ([((0x1234, 0x5678, 0x0200), 2, 9)], [(expected, 3, 9)],
                        [(expected, 2, 9), (expected, 2, 4)]):
            with self.subTest(exposed=exposed), self.assertRaisesRegex(OSError, "unique"):
                self.filtered(info, exposed)


if __name__ == "__main__":
    unittest.main()

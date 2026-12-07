"""Exercise the Windows USB helper against QEMU with a synthetic USB device."""
import argparse
from contextlib import suppress
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from attach import bridge, main


class Fixture:
    descriptor = bytes.fromhex("12 01 00 02 00 00 00 40 34 12 78 56 00 01 00 00 00 01")
    configuration = bytes.fromhex("09 02 12 00 01 01 00 80 32 09 04 00 00 00 ff 00 00 00")
    speed = 2

    def __init__(self):
        self.config = 0
        self.alternates = {}
        self.announced = Event()
        self.descriptor_read = False

    def layout(self):
        self.announced.set()
        return [(0, 0xff, 0, 0)], []

    def control(self, setup, outgoing):
        request_type, request, value, _, length = setup
        if (request_type, request, value) == (0x80, 6, 0x0100):
            self.descriptor_read = True
            return self.descriptor[:length]
        if (request_type, request, value) == (0x80, 6, 0x0200):
            return self.configuration[:length]
        if (request_type, request) == (0, 9) and value in (0, 1):
            self.config = value
            return len(outgoing)
        raise OSError("synthetic device stalls this USB request")


def check(qemu, firmware, relay, env, accelerator):
    listing = subprocess.run([str(qemu), "-device", "help"], env=env, text=True,
                             capture_output=True, timeout=10, check=True)
    for model in ("usb-redir", "reims-graphics-pci"):
        if not re.search(r'^name "' + re.escape(model) + '"', listing.stdout, re.MULTILINE):
            raise RuntimeError(f"QEMU does not list {model}")
    print("QEMU lists usb-redir and reims-graphics-pci.", flush=True)

    with TemporaryDirectory(prefix="reims-usb-") as directory:
        root = Path(directory)
        socket_path = root / "qmp.sock"
        command = [
            str(qemu), "-L", str(firmware), "-machine", f"q35,accel={accelerator}",
            "-m", "128", "-nodefaults", "-no-user-config", "-display", "none", "-serial", "none",
            "-monitor", "none", "-qmp", f"unix:{socket_path},server=on,wait=off",
            "-S", "-device", "qemu-xhci,id=xhci",
        ]
        with subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW) as process:
            try:
                (root / "qemu.pid").write_text(str(process.pid))
                deadline = monotonic() + 10
                while not socket_path.exists():
                    if process.poll() is not None or monotonic() >= deadline:
                        raise RuntimeError("The synthetic guest did not open its QMP socket")
                    sleep(0.1)
                selected = []

                def accept_guest(guest, _directory, _device, _state):
                    selected.append(guest)
                    return True

                with patch("attach.list_devices", return_value=[{"id": "FIXTURE"}]), \
                        patch("attach.run", side_effect=accept_guest):
                    if main(["--vm-dir", str(root), "--driver-dir", str(root), "--relay", str(relay)]) != 0:
                        raise RuntimeError("The helper could not open the running guest's QMP path")
                guest = selected[0]
                with guest.monitor() as qmp:
                    qmp.call("cont")

                fixture = Fixture()
                busy_probe = Event()
                proven = Event()

                def verify_qmp_is_available():
                    if fixture.announced.wait(8):
                        sleep(0.7)
                        with suppress(OSError, RuntimeError), guest.monitor() as qmp:
                            if qmp.call("query-status")["running"]:
                                proven.set()
                    busy_probe.set()

                reader = Thread(target=verify_qmp_is_available, daemon=True)
                reader.start()
                deadline = monotonic() + 14
                bridge(guest, fixture, lambda: not busy_probe.is_set() and monotonic() < deadline)
                if not (fixture.announced.is_set() and proven.is_set()):
                    raise RuntimeError("The forwarder did not negotiate or the guest monitor stayed busy")
                with guest.monitor() as qmp:
                    if any(item["name"].startswith("usb-") for item in qmp.call("qom-list", path="/machine/peripheral")):
                        raise RuntimeError("The USB device was not removed")
                    if any(item["label"].startswith("usb-char-") for item in qmp.call("query-chardev")):
                        raise RuntimeError("The USB chardev was not removed")
                    qmp.call("quit")
                if process.wait(timeout=6) != 0:
                    raise RuntimeError("The test guest did not exit normally")
                print("Synthetic USB handshake, concurrent monitor access, and session cleanup passed.")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=6)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu", type=Path, required=True)
    parser.add_argument("--firmware-dir", type=Path, required=True)
    parser.add_argument("--relay", type=Path, required=True)
    parser.add_argument("--accel", choices=("whpx", "tcg"), default="whpx")
    args = parser.parse_args()
    environment = dict(os.environ, PATH="")
    check(args.qemu.resolve(strict=True), args.firmware_dir.resolve(strict=True),
          args.relay.resolve(strict=True), environment, args.accel)

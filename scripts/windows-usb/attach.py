"""Connect a selected Windows USB device to a running Reims guest."""
import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
from secrets import token_hex
import socket
import struct
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep

from driver_pipe import SessionCancelled, driver_session, list_devices, peer_is_qemu
from usb_hub import Hub, forwardable_configurations
import usb_redir


class SessionState:
    def __init__(self, directory):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.record = {"phase": "starting", "message": "", "pid": os.getpid(), "descriptor_read": False}

    def cancelled(self):
        return (self.directory / "cancel.request").exists()

    def check_cancelled(self):
        if self.cancelled():
            raise SessionCancelled

    def report(self, phase, message):
        self.record.update(phase=phase, message=message)
        self.save()

    def descriptor_read(self):
        if not self.record["descriptor_read"]:
            self.record["descriptor_read"] = True
            self.save()

    def save(self):
        temporary = self.directory / f".state-{token_hex(8)}.tmp"
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                json.dump(self.record, stream, ensure_ascii=False)
                stream.write("\n")
            for attempt in range(5):
                try:
                    temporary.replace(self.directory / "state.json")
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    sleep(0.02)
        finally:
            temporary.unlink(missing_ok=True)


class Monitor:
    def __init__(self, process):
        self.process = process
        if "QMP" not in self.read():
            raise RuntimeError("QEMU did not send a QMP greeting")
        self.call("qmp_capabilities")

    def read(self):
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("QEMU closed the monitor connection")
        return json.loads(line)

    def call(self, command, **arguments):
        packet = {"execute": command}
        if arguments:
            packet["arguments"] = arguments
        self.process.stdin.write(json.dumps(packet).encode() + b"\n")
        self.process.stdin.flush()
        while True:
            answer = self.read()
            if "event" in answer:
                continue
            if "error" in answer:
                raise RuntimeError(f"{command}: {answer['error']['desc']}")
            return answer["return"]


class Guest:
    def __init__(self, directory, qmp_path, relay):
        self.pid_file = directory / "qemu.pid"
        self.pid = self.current_pid()
        if self.pid is None:
            raise ValueError("The VM has no valid QEMU PID")
        self.qmp_path = qmp_path
        self.relay = relay

    def current_pid(self):
        try:
            pid = int(self.pid_file.read_text().strip())
            return pid if pid > 0 else None
        except (FileNotFoundError, ValueError):
            return None

    @contextmanager
    def monitor(self):
        if self.current_pid() != self.pid:
            raise RuntimeError("The VM stopped or restarted during the session")
        with subprocess.Popen([str(self.relay), str(self.qmp_path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as process:
            try:
                monitor = Monitor(process)
                if self.current_pid() != self.pid:
                    raise RuntimeError("The VM restarted before the monitor opened")
                yield monitor
            finally:
                process.stdin.close()


class MeasuredUsbDevice:
    def __init__(self, device, superspeed):
        self.device = device
        self.speed = 3 if superspeed else device.speed
        self.descriptor_read = False
        self.mode_request_seen = False

    def __getattr__(self, name):
        return getattr(self.device, name)

    def control(self, setup, data):
        kind, request, value, index, _ = setup
        if self.identity[0] == 0x05AC and (kind, request) == (0xC0, 0x52) and not self.mode_request_seen:
            self.mode_request_seen = True
            print(f"The guest requested Apple USB mode {index}.", flush=True)
        reply = self.device.control(setup, data)
        if (kind, request, value) == (0x80, 6, 0x0100) and len(reply) >= 18:
            if struct.unpack_from("<HHH", reply, 8) == self.identity and not self.descriptor_read:
                self.descriptor_read = True
                print("The guest read the USB device descriptor.", flush=True)
        return reply


def device_key(device):
    return sha256(device["id"].upper().encode("ascii")).hexdigest()[:12]


def hardware_identity(device):
    match = re.fullmatch(r"USB\\VID_([0-9a-f]{4})&PID_([0-9a-f]{4})&REV_([0-9a-f]{4})",
                         device["hardware_id"], re.IGNORECASE)
    if match is None:
        raise ValueError("Windows did not provide the USB vendor, product and revision")
    return tuple(int(value, 16) for value in match.groups())


def print_devices(devices):
    if not devices:
        print("No USB composite devices are available to select.")
    for device in devices:
        vendor, product, _ = hardware_identity(device)
        name = device_name(device)
        print(f'{device_key(device)}  {vendor:04x}:{product:04x}  {name} (USB port {device["hub_port"]})')


def device_name(device):
    name = "".join(char for char in device["name"] if char.isprintable()).strip()
    instance = device["id"].rsplit("\\", 1)[-1]
    if not name or "usb\\vid_" in name.lower() or (instance and instance.lower() in name.lower()):
        return "USB composite device"
    return name[:80]


def device_records(devices):
    result = []
    for device in devices:
        identity = hardware_identity(device)
        vendor, product, _ = identity
        reason = ""
        try:
            with closing(Hub(device["hub_instance"], device["hub_port"])) as hub:
                read_configuration(hub, identity)
        except ValueError as exc:
            # read_configuration and the USB descriptor parser use fixed diagnostics.
            reason = str(exc) or "The USB device cannot be attached in its current configuration."
        except OSError:
            reason = "Windows could not read the USB device descriptors."
        result.append({"key": device_key(device), "name": device_name(device),
                       "vid": f"{vendor:04X}", "pid": f"{product:04X}",
                       "port": device["hub_port"], "eligible": not reason, "reason": reason})
    return result


def choose_device(devices, selector):
    if selector:
        matching = [device for device in devices if device_key(device) == selector.lower()]
        if len(matching) != 1:
            raise ValueError("USB selection is invalid or ambiguous. Refresh with --list.")
        return matching[0]
    if len(devices) == 1:
        return devices[0]
    print_devices(devices)
    raise ValueError("Use --list and pass the selected device key with --device.")


def confirm_selection(device, selected):
    return (selected["instance_id"].upper() == device["id"].upper()
            and selected["hub_instance"].upper() == device["hub_instance"].upper()
            and selected["hub_port"] == device["hub_port"]
            and hardware_identity(selected) == hardware_identity(device))


def read_configuration(hub, identity):
    info = hub.connection()
    if info is None or info.identity != identity:
        raise ValueError("The selected USB device is no longer at its original port")
    return info, forwardable_configurations(hub, info)


def superspeed_for_session(hub):
    raw = hub.query(279, struct.pack("<IIII", hub.port, 16, 4, 0), 16)
    if len(raw) != 16:
        raise ValueError("Windows did not report the USB link speed")
    _, _, _, flags = struct.unpack("<IIII", raw)
    return bool(flags & 1)


def still_connected(hub, initial, guest):
    try:
        current = hub.connection()
        return (current is not None and current.identity == initial.identity and current.address == initial.address
                and guest.current_pid() == guest.pid)
    except (OSError, ValueError):
        return False


def wait_for_reappear(hub, identity, timeout=20):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            current = hub.connection()
        except (OSError, ValueError):
            current = None
        if current is not None and current.identity[:2] == identity[:2]:
            try:
                return current, forwardable_configurations(hub, current)
            except ValueError:
                pass
        sleep(0.25)
    return None


def current_connection(hub):
    try:
        return hub.connection()
    except (OSError, ValueError):
        return None


def open_captured(open_device, hub, identity, capture, configurations, window, cancelled):
    """Open the filtered device, retrying for `window` seconds while it settles at a new address."""
    deadline = monotonic() + window
    while True:
        try:
            return open_device(capture, configurations), capture, configurations
        except OSError:
            if monotonic() >= deadline or cancelled():
                raise
        sleep(0.5)
        current = current_connection(hub)
        if current is not None and current.identity[:2] == identity[:2]:
            try:
                configurations = forwardable_configurations(hub, current)
                capture = current
            except ValueError:
                pass


def re_enumerated(hub, identity, capture):
    """Whether the device left its address: gone from the port, or back at another address."""
    current = current_connection(hub)
    if current is None:
        return True
    return current.identity[:2] == identity[:2] and current.address != capture.address


def forward(guest, hub, identity, capture, configurations, open_device, state, cancelled):
    """Forward the captured device; after an Apple mode change re-enumerates it, reattach it once.

    An error ends the session unless the device re-enumerated, which is what an Apple mode change
    does to the first attachment.
    """
    proof = False
    reattached = False
    superspeed = superspeed_for_session(hub)
    while True:
        if cancelled():
            raise SessionCancelled
        physical, capture, configurations = open_captured(
            open_device, hub, identity, capture, configurations, 15 if reattached else 0, cancelled)
        failure = None
        try:
            with closing(physical):
                captured = MeasuredUsbDevice(physical, superspeed)
                proof = bridge(
                    guest, captured,
                    lambda initial=capture: still_connected(hub, initial, guest),
                    state,
                ) or proof
        except (OSError, ValueError) as exc:
            if reattached or cancelled():
                raise
            failure = exc
        if reattached or cancelled() or not re_enumerated(hub, identity, capture):
            if failure is not None:
                raise failure
            return proof
        reattached = True
        if state:
            state.report("attaching", "The USB device re-enumerated; reattaching.")
        reappeared = wait_for_reappear(hub, identity)
        if reappeared is None:
            if failure is not None:
                raise failure
            return proof
        capture, configurations = reappeared
        superspeed = superspeed_for_session(hub)


def export_device(listener, guest, device, done, present):
    listener.settimeout(0.25)
    deadline = monotonic() + 25
    while not done.is_set() and present():
        if monotonic() >= deadline:
            raise TimeoutError("QEMU did not connect to the USB forwarder")
        try:
            peer, _ = listener.accept()
        except TimeoutError:
            continue
        with peer:
            if not peer_is_qemu(peer, guest.pid):
                continue
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            peer.settimeout(0.5)
            next_check = 0.0

            def stopped():
                nonlocal next_check
                if done.is_set():
                    return True
                now = monotonic()
                if now >= next_check:
                    next_check = now + 0.25
                    return not present()
                return False

            usb_redir.serve(peer, device, stopped)
            return


def remove_guest_device(guest, device_id, chardev):
    if guest.current_pid() != guest.pid:
        return
    with guest.monitor() as qmp:
        def device_exists():
            return any(item["name"] == device_id for item in qmp.call("qom-list", path="/machine/peripheral"))

        if device_exists():
            qmp.call("device_del", id=device_id)
            deadline = monotonic() + 5
            while device_exists():
                if monotonic() >= deadline:
                    raise RuntimeError("QEMU did not remove the USB device")
                sleep(0.1)
        if any(item["label"] == chardev for item in qmp.call("query-chardev")):
            qmp.call("chardev-remove", id=chardev)


def bridge(guest, device, present, state=None):
    if state:
        state.check_cancelled()
        state.report("attaching", "Attaching the USB device to the virtual machine.")
    suffix = token_hex(6)
    device_id, chardev = f"usb-{suffix}", f"usb-char-{suffix}"
    done, errors = Event(), Queue()
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def worker():
            try:
                export_device(listener, guest, device, done, present)
            except (OSError, RuntimeError, ValueError) as exc:
                errors.put(exc)

        exporter = Thread(target=worker)
        exporter.start()
        try:
            with guest.monitor() as qmp:
                qmp.call("chardev-add", id=chardev, backend={"type": "socket", "data": {
                    "server": False, "addr": {"type": "inet", "data": {"host": "127.0.0.1", "port": str(port)}},
                }})
                qmp.call("device_add", driver="usb-redir", id=device_id, chardev=chardev, bus="xhci.0")
                deadline = monotonic() + 12
                while monotonic() < deadline and exporter.is_alive():
                    if state:
                        state.check_cancelled()
                    if qmp.call("qom-get", path=f"/machine/peripheral/{device_id}", property="attached") is True:
                        print("The device attached to the guest USB bus.", flush=True)
                        if state:
                            state.report("attached", "The USB device is attached to the virtual machine.")
                        break
                    sleep(0.15)
                else:
                    if state:
                        state.check_cancelled()
                    try:
                        raise errors.get_nowait()
                    except Empty:
                        # A guest descriptor read can already have triggered USB re-enumeration.
                        if not device.descriptor_read:
                            raise TimeoutError("The USB device did not attach to the guest USB bus") from None

            deadline = None if state else monotonic() + 65
            while exporter.is_alive() and (deadline is None or monotonic() < deadline):
                if state:
                    state.check_cancelled()
                    if device.descriptor_read:
                        state.descriptor_read()
                sleep(0.25)
            if state:
                state.check_cancelled()
                try:
                    raise errors.get_nowait()
                except Empty:
                    pass
            return device.descriptor_read
        finally:
            try:
                remove_guest_device(guest, device_id, chardev)
            finally:
                done.set()
                exporter.join()
                if state and device.descriptor_read:
                    state.descriptor_read()


def run(guest, directory, device, state=None):
    try:
        from usb_device import UsbDevice, backend_from
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".", 1)[0] == "usb":
            raise RuntimeError("PyUSB 1.3.1 is required to attach USB devices.") from exc
        raise

    def cancelled():
        return state is not None and (state.cancelled() or guest.current_pid() != guest.pid)

    with guest.monitor() as qmp:
        models = qmp.call("device-list-properties", typename="usb-redir")
        if not any(item["name"] == "chardev" for item in models):
            raise RuntimeError("The guest QEMU does not support usb-redir")
        qmp.call("qom-list", path="/machine/peripheral/xhci")
    backend = backend_from(directory)
    identity = hardware_identity(device)
    with closing(Hub(device["hub_instance"], device["hub_port"])) as hub:
        read_configuration(hub, identity)
        if cancelled():
            raise SessionCancelled
        with driver_session(directory, device["id"], managed=state is not None,
                            report=state.report if state else None) as driver:
            selected = driver.expect("selected", cancelled=cancelled)
            if not confirm_selection(device, selected):
                raise RuntimeError("The USB device changed before capture")
            read_configuration(hub, identity)
            driver.stream.write(b"B")
            driver.expect("replug", cancelled=cancelled)
            text = "Unplug the selected USB device, then reconnect it to the same port."
            print(text, flush=True)
            if state:
                state.report("replug", text)
            driver.expect("probe", timeout=105, cancelled=cancelled)
            capture, configurations = read_configuration(hub, identity)
            driver.stream.write(b"P")
            driver.expect("switch", cancelled=cancelled)
            proof = forward(
                guest, hub, identity, capture, configurations,
                lambda info, forwarded: UsbDevice(backend, info, forwarded), state, cancelled,
            )
    print("Windows USB driver restored.", flush=True)
    return proof


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    listing = parser.add_mutually_exclusive_group()
    listing.add_argument("--list", action="store_true", help="List USB device candidates without capturing them")
    listing.add_argument("--list-json", action="store_true", help="Return USB candidates and eligibility as JSON")
    parser.add_argument("--device", help="Device key shown by --list")
    parser.add_argument("--vm-dir", type=Path, help="Directory containing qemu.pid")
    parser.add_argument("--qmp", type=Path, help="QMP socket path, if outside the VM directory")
    parser.add_argument("--relay", type=Path, default=Path(__file__).with_name("qmp-relay.exe"))
    parser.add_argument("--driver-dir", type=Path, help="Verified libusb-win32 bin/amd64 directory")
    parser.add_argument("--session-dir", type=Path, help="Directory for managed session status and cancellation")
    args = parser.parse_args(argv)
    if (args.list or args.list_json) and args.session_dir:
        parser.error("--session-dir can only be used when connecting a device")
    if not (args.list or args.list_json) and (args.vm_dir is None or args.driver_dir is None):
        parser.error("--vm-dir and --driver-dir are required when connecting a device")
    state = None
    try:
        if args.session_dir:
            state = SessionState(args.session_dir)
            state.report("starting", "Preparing the USB device.")
            state.check_cancelled()
        devices = list_devices()
        if args.list:
            print_devices(devices)
            return 0
        if args.list_json:
            print(json.dumps(device_records(devices)))
            return 0
        device = choose_device(devices, args.device)
        directory = args.vm_dir.resolve(strict=True)
        # Windows AF_UNIX sockets are reparse points that pathlib cannot resolve.
        qmp_path = (args.qmp if args.qmp else directory / "qmp.sock").absolute()
        guest = Guest(directory, qmp_path, args.relay.resolve(strict=True))
        proof = run(guest, args.driver_dir.resolve(strict=True), device, state)
        if not proof:
            raise RuntimeError("The guest did not read the USB device descriptor before the session ended.")
        if state:
            state.descriptor_read()
            state.report("released", "Windows USB driver restored.")
    except SessionCancelled:
        state.report("released", "USB session cancelled.")
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if state:
            state.report("error", str(exc))
        sys.exit(f"Windows USB session: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

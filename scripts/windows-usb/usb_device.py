"""Pass USB transfers through a selected device's signed Windows filter."""

from array import array
from contextlib import contextmanager
import hashlib
import os
from threading import Lock
import time

import usb.backend.libusb0
import usb.core
import usb.util


# User-mode library in libusb-win32-bin-1.4.0.2/bin/amd64.
DLL_SHA256 = "0cd18719d5701e9cc642fc93a83f13830931d6f29f664fedbdf212bcb7c349bd"
# Optional trace, enabled by setting REIMS_USB_DEBUG_LOG to a file path.
DEBUG_LOG = os.environ.get("REIMS_USB_DEBUG_LOG")


def debug_log(message):
    if not DEBUG_LOG:
        return
    try:
        with open(DEBUG_LOG, "a", encoding="utf-8") as stream:
            stream.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    except OSError:
        pass


def backend_from(directory):
    path = directory / "libusb0.dll"
    if hashlib.sha256(path.read_bytes()).hexdigest() != DLL_SHA256:
        raise ValueError("select the amd64 directory from libusb-win32 1.4.0.2")
    backend = usb.backend.libusb0.get_backend(find_library=lambda _: str(path))
    if backend is None:
        raise OSError("could not load libusb0.dll with this Python interpreter")
    return backend


APPLE_VENDOR = 0x05AC


def filtered_device(backend, info):
    """The device libusb0's filter exposes for `info`, the hub's view of the captured port.

    A device must match the hub's descriptor exactly, except an Apple device: its mode change
    re-enumerates it with another revision or configuration count, and the filter can briefly
    expose the old and new instances. Among Apple devices of the same vendor and product, the
    hub's address picks one, then an exact match, then the only candidate.
    """
    expected = info.identity
    lenient = expected[0] == APPLE_VENDOR
    candidates = []
    for raw in backend.enumerate_devices():
        descriptor = backend.get_device_descriptor(raw)
        identity = (descriptor.idVendor, descriptor.idProduct, descriptor.bcdDevice)
        if identity[:2] != expected[:2]:
            continue
        try:
            device = usb.core.Device(raw, backend)
            address = getattr(device, "address", None)
            bus = getattr(device, "bus", None)
        except Exception:
            address = bus = None
        debug_log(f"expected={expected} count={info.count} address={info.address}; "
                  f"seen={identity} count={descriptor.bNumConfigurations} bus={bus} address={address}")
        candidates.append((raw, identity, descriptor.bNumConfigurations, address))
    exact = [item for item in candidates if item[1] == expected and item[2] == info.count]
    by_address = [item for item in candidates if item[3] is not None and item[3] == info.address]
    if lenient and len(by_address) == 1:
        chosen = by_address[0]
    elif len(exact) == 1:
        chosen = exact[0]
    elif lenient and len(candidates) == 1:
        chosen = candidates[0]
    else:
        debug_log(f"ambiguous; candidates={[(item[1], item[2], item[3]) for item in candidates]}")
        raise OSError("The filter did not expose a unique device matching the USB hub descriptor")
    debug_log(f"chosen={chosen[1]} count={chosen[2]} address={chosen[3]}")
    raw = chosen[0]
    return raw, usb.core.Device(raw, backend)


class UsbDevice:
    def __init__(self, backend, info, configurations):
        self.backend = backend
        self.raw, self.dev = filtered_device(backend, info)
        self.descriptor = info.descriptor
        self.identity = info.identity
        self.configurations = configurations
        self.speed = info.speed - 1  # usbredir uses Windows' zero-based speed values
        self.config = info.config
        self.lock = Lock()
        self.handles = {}
        self.alternates = {}
        self.in_flight = 0
        self.control_handle = backend.open_device(self.raw)
        try:
            backend.set_configuration(self.control_handle, self.config)
        except BaseException:
            backend.close_device(self.control_handle)
            raise

    def layout(self):
        interfaces, endpoints = [], []
        config = usb.util.find_descriptor(self.dev, bConfigurationValue=self.config)
        if config is not None:
            for intf in config:
                index = intf.bInterfaceNumber
                if intf.bAlternateSetting != self.alternates.get(index, 0):
                    continue
                interfaces.append((index, intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol))
                for ep in intf:
                    endpoints.append((ep.bEndpointAddress, ep.bmAttributes & 3, ep.bInterval,
                                      index, ep.wMaxPacketSize & 0x7ff))
        return interfaces, endpoints

    def handle(self, interface):
        if interface not in self.handles:
            handle = self.backend.open_device(self.raw)
            try:
                self.backend.set_configuration(handle, self.config)
                self.backend.claim_interface(handle, interface)
            except BaseException:
                self.backend.close_device(handle)
                raise
            self.handles[interface] = handle
        return self.handles[interface]

    def release_interfaces(self):
        handles, self.handles = self.handles, {}
        self.alternates.clear()
        error = None
        for handle in handles.values():
            try:
                self.backend.close_device(handle)
            except OSError as exc:
                error = exc
        if error:
            raise error

    def close(self):
        try:
            self.release_interfaces()
        finally:
            self.backend.close_device(self.control_handle)

    def control(self, setup, data):
        kind, request, value, index, length = setup
        if (kind, request) == (0, 9):
            if value and value not in self.configurations:
                raise OSError("The requested configuration requires a dedicated host handoff")
            with self.lock:
                if value != self.config:
                    if self.in_flight:
                        raise OSError("configuration changed with transfers in flight")
                    self.release_interfaces()
                    self.backend.set_configuration(self.control_handle, value)
                    self.config = value
            return 0
        if (kind, request) == (1, 11):
            with self.lock:
                self.backend.set_interface_altsetting(self.handle(index), index, value)
                self.alternates[index] = value
            return 0
        buf = usb.util.create_buffer(length) if kind & 0x80 else array("B", data)
        size = self.backend.ctrl_transfer(self.control_handle, kind, request, value, index, buf, 1500)
        return buf[:size].tobytes() if kind & 0x80 else size

    @contextmanager
    def endpoint(self, address):
        with self.lock:
            cfg = usb.util.find_descriptor(self.dev, bConfigurationValue=self.config)
            if cfg is None:
                raise OSError("the device has no active USB configuration")
            for interface in cfg:
                index = interface.bInterfaceNumber
                if interface.bAlternateSetting != self.alternates.get(index, 0):
                    continue
                ep = usb.util.find_descriptor(interface, bEndpointAddress=address)
                if ep is not None:
                    handle = self.handle(index)
                    break
            else:
                raise OSError("endpoint is not active")
            self.in_flight += 1
        try:
            yield handle, index, ep
        finally:
            with self.lock:
                self.in_flight -= 1

    def transfer(self, address, length, outgoing, flags, cancelled):
        with self.endpoint(address) as (handle, interface, ep):
            kind = ep.bmAttributes & 3
            if kind not in (2, 3):
                raise NotImplementedError("only bulk and interrupt endpoints are supported")
            if address & 0x80:
                read = self.backend.bulk_read if kind == 2 else self.backend.intr_read
                data = usb.util.create_buffer(length)
                while not cancelled.is_set():
                    try:
                        got = read(handle, address, interface, data, 350)
                        return data[:got].tobytes()
                    except usb.core.USBError as exc:
                        if (getattr(exc, "backend_error_code", None) not in (-110, -116)
                                and not isinstance(exc, usb.core.USBTimeoutError)):
                            raise
                return b""
            write = self.backend.bulk_write if kind == 2 else self.backend.intr_write
            got = write(handle, address, interface, array("B", outgoing), 1000)
            packet = ep.wMaxPacketSize & 0x7ff
            if flags & 0x40 and packet and got == length and got and got % packet == 0:
                write(handle, address, interface, array("B"), 1000)
            return got

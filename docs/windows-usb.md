# Forward a Windows USB device to a Reims guest

The experimental Windows helper selects one physical USB composite device
and forwards it to a running x86-64 guest through QEMU `usb-redir`. It
reads the USB configurations and endpoint information from the selected
device. Replug and recovery operate on the original Windows device
instance and port.

## Prepare the host and guest

- Start the guest with a Windows QEMU build that lists `usb-redir` in
  `-device help` and has the usual `xhci` controller.
- Use 64-bit PowerShell 7, 64-bit Python 3.10 or later with PyUSB 1.3.1,
  and Go to build the QMP relay.
- Extract the signed [libusb-win32 1.4.0.2 binary release](https://github.com/mcuee/libusb-win32/releases/tag/release_1.4.0.2).
  Use its `bin/amd64` directory. The helper checks the SYS and DLL hashes.
- Start with the device connected and recognized by Windows using the
  USB composite parent driver `usbccgp`. It must be unshared by usbipd-win.

List devices from an ordinary PowerShell window at the repository root:

```powershell
py -3 -m venv .\build\windows-usb\venv
.\build\windows-usb\venv\Scripts\python.exe -m pip install PyUSB==1.3.1
.\build\windows-usb\venv\Scripts\python.exe .\scripts\windows-usb\attach.py --list
```

The list shows a device key, USB vendor and product ID, and the port number.
When multiple devices are listed, copy the key for the device you want.

```powershell
go build -o .\build\windows-usb\qmp-relay.exe .\scripts\windows-usb\qmp-relay.go
.\build\windows-usb\venv\Scripts\python.exe .\scripts\windows-usb\attach.py `
  --device '<device key from --list>' `
  --vm-dir 'C:\path\to\vm' `
  --relay .\build\windows-usb\qmp-relay.exe `
  --driver-dir 'C:\path\to\libusb-win32\bin\amd64'
```

Use the VM directory shown by `reims-ctl list`. If the live QMP socket is
elsewhere, pass its path with `--qmp`.

Approve Windows elevation for the temporary filter and follow the terminal
prompt to replug the selected device into its original port. The helper
reports when the guest reads the device descriptor. At the final prompt,
leave the device disconnected until Windows restoration completes. To
recover an interrupted session, unplug the device and run
`pwsh -File .\scripts\windows-usb\driver-session.ps1 -Recover` in an
elevated PowerShell 7 window.

## Use from a Windows plugin

Use `--list-json` to read device keys and compatibility results. Run a
selected device with `--session-dir` pointing to a per-session directory.
The helper writes the current phase and descriptor-read result to
`state.json`. Create `cancel.request` in that directory to release it
through the Windows driver transaction.

The driver transaction uses the same capture mutex as the community
USB/IP controller. Release the active session and wait for its recovery
before starting another one.

## Preview coverage

The current forwarding layer handles control, bulk and interrupt transfers.
USB hubs, storage and boot keyboards or mice require a separate host handoff
before capture. Isochronous transfers and bulk streams remain out of scope
for this helper.

When the guest switches an Apple device's USB mode, the device re-enumerates
at a new address. The helper then waits up to 20 seconds for it to return to
the same port and attaches it to the guest once more, retrying the filtered
device's opening for 15 seconds while libusb0 still exposes the old and new
instances. For an Apple device, the hub's address picks between them; every
other device must match the hub's descriptor exactly. A second address change,
or an error while the device stays at its address, ends the session. While
the device is away, the elevated driver session holds the temporary filter
for 30 seconds, and accepts a re-enumeration in the first 60. Set
`REIMS_USB_DEBUG_LOG` to a file path to log how each filtered device was
matched.

The Air M3 was the physical sample in the [initial enumeration test](https://github.com/reims-go/reims-vgpu/pull/6).
Tests also exercise selection of other devices, non-default configuration
values, duplicate models and recovery. Broader physical device coverage and
Xcode wired debugging are pending.

The driver transaction and forwarding protocol are adapted from
[MonchiLin's Windows iPad contribution](https://github.com/MonchiLin/reims-vgpu/tree/5e69f1ba9d0f0267a670a1fb836b794184ec36bf/scripts/windows-ipad)
under this repository's [dual license](../LICENSE).

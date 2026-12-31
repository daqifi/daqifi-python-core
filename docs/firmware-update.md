# Update the firmware

`DefaultFirmwareUpdateService` updates the PIC32 firmware and the WiFi module of a Nyquist. The PIC32 update needs the
HID transport: `pip install "daqifi[hid]"`.

## Wait until the application is ready

`FirmwareUpdateServiceOptions` carries the timeouts, retry policy,
and post-reconnect readiness probe. The probe is opt-in:
when set, the service polls it after the post-flash serial
reconnect to confirm the PIC32 application is actually ready to
answer protobuf queries (not just that the serial transport
reopened).

```python
from daqifi.firmware.update_options import FirmwareUpdateServiceOptions

opts = FirmwareUpdateServiceOptions()

def app_ready(device, deadline):
    # Ready once the application's SCPI console answers. drain_errors()
    # asks SYSTem:ERRor? until the queue reads empty, and ends its result
    # with a DRAIN_INCONCLUSIVE entry when nothing answered.
    popped = device.drain_errors(max_iterations=8, empty_budget=1)
    return not any("DRAIN_INCONCLUSIVE" in e for e in popped)

opts.post_reconnect_readiness_probe = app_ready
opts.post_reconnect_readiness_timeout = 30.0   # bound the wait
opts.post_reconnect_readiness_retry_delay = 0.5
opts.validate()                                # raises ValueError on misconfig

# Pass `opts` into DefaultFirmwareUpdateService(...) along with the
# HID transport / download service / process runner. See
# tests/portomatic-generated/test_default_firmware_update_service.py
# for a full wiring example.
```

## What a PIC32 update checks, and how a failed one ends

- **The image.** Since firmware #909 the bootloader erases only the lower
  program-flash panel (physical 0x1D000000-0x1D0FFFFF) and programs only
  there. An image with data anywhere else (the upper panel, boot flash) is
  refused before anything is sent to the board; it would be skipped or
  written over unerased flash. Bootloader-linked release images never have
  such data. Records in the protected calibration range are still dropped.
- **Older bootloaders erase the saved settings.** A bootloader that
  predates firmware #1141 erases all of program flash, including the
  device's WiFi settings and its ADC calibration (see Known issues in the
  CHANGELOG). Back the calibration up first with the procedure in
  [docs/calibration_backup_restore.md](calibration_backup_restore.md).
- **Verifying.** After programming, the service asks the bootloader for the
  CRC of every programmed region (`READ_CRC`) and compares it with the
  image's. A mismatch fails the update in `VERIFYING`.
- **A failure while erasing, programming or verifying** (or a cancel then)
  re-erases the flash while the bootloader is still connected: the state
  goes `CLEANING_UP`, then `RECOVERED`. The board then stays in its
  bootloader instead of starting a half-written application. This updater
  starts from the running application, so it can't re-flash a board
  that's in its bootloader; program it through the bootloader with another
  tool, or with a programmer. If the re-erase can't run or fails, the state
  is `FAILED` and the exception's `recovery_guidance` says the board may be
  half-written.

## Several boards on one host: which bootloader gets flashed

A PIC32 update reboots the board into its HID bootloader
(`SYSTem:FORceBoot`) and then has to find that bootloader among every
HID device with the same VID/PID. Bootloaders report no serial number,
so the service first makes sure the choice is trivial, then narrows it:

1. **One board.** Before sending anything, the service counts the DAQiFi
   boards on USB: serial ports with the application's VID/PID
   (`application_vendor_id`/`application_product_id`, 04D8:F794) plus
   bootloaders already enumerated. Serial ports are listed before and
   after the bootloader scan, so a board switching modes in between is
   still counted. With more than one board, or when serial ports can't be
   listed at all, the update is refused with a message saying why. Disconnect every board except
   the one being updated, including any left in bootloader mode, and
   retry. A board reached over WiFi only isn't on USB and isn't counted.
2. **Snapshot.** Bootloaders already enumerated before `FORceBoot`
   belong to other boards and are never selected.
3. **USB port.** On Linux, a bootloader must appear on the same physical
   USB port as the board's serial port, read from sysfs. A board that
   enters its bootloader on another port during the wait is ignored.

The service then opens the selected bootloader by device path, and
refuses if more than one candidate remains. If the board's own serial
port drops after `FORceBoot` and then comes back, the board rebooted
into its application, which is what a board built without the bootloader
does. The update stops there rather than take whatever bootloader
appears next. That port is watched from the moment `FORceBoot` is
written, through the settle delay that follows it, because the drop can
begin and end inside that delay (#280); the refusal itself is still
reported against `WAITING_FOR_BOOTLOADER`, and its message names the
missing bootloader.

**Residual risk.** Step 1 runs once, at the start. A second board
plugged in (or attached over usbipd) *during* the update isn't caught by
it, nor is one that is mid-reboot (visible neither as a serial port nor
as a bootloader) at the moment of the check. Step 3 is unavailable on Windows, on macOS, and under WSL2 + usbipd,
where the virtual port can change when the board re-attaches. There, a
board that arrives and enters its bootloader in the seconds between
`FORceBoot` and enumeration is indistinguishable from the target. Don't
connect other boards while an update runs; on a shared multi-board host,
make sure no one else starts one at the same time.

## Bootloader that sat idle stops answering

Once a board is in its HID bootloader, send it its first command promptly.
If the bootloader sits idle, Windows selectively suspends it about 5–6 s
after it enumerates (11 bench trials on a host with USB selective suspend
enabled: D0 to D3 between 5.0 and 6.2 s; a first command at 5.4 s worked,
one at 6.3 s did not). On the way back from suspend the bootloader's
USB stack sees a bus reset without the SET_CONFIGURATION that should follow,
so its endpoints stay disabled. Writes are then accepted but get no reply,
or fail outright. The bootloader source documents this (its #568 note in
`datastream_usb_hid.c`; tracked as daqifi-nyquist-firmware #1172), and
recovery needs a fresh enumeration: the host closes and reopens the device,
or the board re-enters the bootloader.

`DefaultFirmwareUpdateService` sends its first command (a version request)
about 50 ms after it sees the bootloader, so a normal update stays well
inside that window. A host that takes several seconds between enumerating
the bootloader and connecting to it (a slow HID stack, an antivirus scan, a
debugger breakpoint) can miss it. If the bootloader has already sat idle, for example
after an update that was interrupted while waiting, the version request
fails and the update stops **before ERASE**. The application is untouched.
Bring the board out of the bootloader (power-cycle, or re-enter it and
retry promptly) and run the update again. The updater does not yet reopen
the device and retry by itself.

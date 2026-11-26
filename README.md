# Canon imageFORMULA R10 for SANE

An experimental Linux backend for the Canon imageFORMULA R10 document scanner
(USB `1083:167f`). The R10 appears in GNOME Document Scanner (Simple Scan) after
installation. It scans US Letter in RGB at 150 or 300 output dpi, supports
one-sided and duplex acquisition, and delivers batches through the automatic
document feeder. Scanning runs entirely on Linux using the original scanner
firmware.

[Instrucciones en español](README.es.md) · [Protocol notes](PROTOCOL.md)

## Tested setup

Arch Linux, SANE 1.4.0, GNOME Document Scanner 50.0, and R10 firmware 2.02.
Single-sided batches and physical duplex acquisition were tested on one R10.
The hardware captures at 300 × 150 dpi. The backend crops or pads to Letter and
resamples the output to square pixels. Selecting 300 dpi does not increase the
scanner's vertical optical sampling in this profile.

## Install on Arch Linux

Install the build and runtime dependencies.

```sh
sudo pacman -S --needed gcc sane python python-pillow simple-scan
sh build.sh
sudo sh install-system.sh
sudo install -m 0644 72-canon-r10.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
```

The installer uses Arch's SANE layout. For another distribution, check the
backend library directory and SANE configuration directory before installing.
The udev rule grants the active local session access to the command disk and
tells UDisks to keep that disk and its command partition out of the file manager.
The rule matches the USB identity, SCSI LUN and disk or partition geometry.
It also works if the kernel changes the block device name.

With any scanner job closed, unmount the command volume if it is still mounted.
Disconnect and reconnect the R10 to apply the rule. Check discovery as your
normal user.

```sh
scanimage -L
```

The list should contain `r10:r10`. Open Document Scanner from the desktop menu.
Choose the R10. For a batch, select **All Pages from Feeder**. In preferences,
choose **Front** or **Both** and set the text or image resolution to **150 dpi**
for smaller files. In duplex, SANE receives the front and then the back of each
sheet. Both sides are delivered even if one side is blank.

## Troubleshooting

- If the device is missing, check that Linux sees USB `1083:167f` and that
  another operating system or virtual machine has released the device.
- If the command partition is mounted, unmount it before scanning. The backend
  uses exclusive access and validates the disk identity and FAT12 layout before
  sending a command.
- If the GUI reports an error, run the following with one sheet loaded. This
  uses the installed backend and writes a diagnostic PNG to your current folder.

  ```sh
  scanimage -d r10:r10 --source ADF --resolution 150 --format=png > r10-test.png
  ```

- When reporting a problem, include the distribution, firmware, SANE version,
  whether the job was simplex or duplex, and the short diagnostic message.
  USB captures can contain the actual document pixels. Use a synthetic test
  sheet for any capture you plan to share.

## Current scope

The supported profile is Letter, front or duplex, RGB, at 150 or 300 output
dpi. Blank-page removal, other paper sizes, and other firmware revisions are
unverified. The project is independent of Canon and is not part of upstream
SANE.

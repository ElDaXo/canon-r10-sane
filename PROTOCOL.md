# R10 transport and acquisition

The R10 exposes a USB mass-storage interface. On firmware 2.02 the command
disk is LUN 0, with 16,384 sectors of 512 bytes and a FAT12 partition beginning
at LBA 63. `TRANSFER.DAT` maps to LBA 1205 and `INDATA.DAT` begins at LBA
5301. Before opening the mailbox for commands the worker checks the USB ID,
LUN, capacity, mount state, and the current FAT chains. It opens the disk
exclusively and uses aligned direct I/O.

## Command mailbox

The 512-byte sector at LBA 1205 begins with the 12-byte prefix
`000000140001900000000000`, a 12-byte padded CDB and a four-byte status
field at offset 24. An outbound sector uses status `ffffffff`. For commands
with outbound parameters, a four-byte big-endian length follows at offset 28.
The worker waits for the CDB echo and a terminal status. Incoming payloads
are read from LBA 5301. A cold mailbox can have a zeroed prefix. The first
active probe uses standard INQUIRY and verifies the recorded R10 response.

The panel bytes varied across jobs, even with the same paper state. In the
default system configuration the panel response is recorded and the result of
the actual feed command determines whether acquisition can continue. A check
condition is read with REQUEST SENSE. Sense key 05 with ASC/ASCQ 3A/00 is
reported as no documents. Each job uses an allowlist of captured commands.
The worker does not send firmware update commands.

## Image data

The hardware profile requests 2,082,432 bytes per image READ. The block
transport supplies 2,082,816 bytes, so the trailing sector padding is excluded.
The last READ can return status 2 while still carrying pixels. REQUEST SENSE
reports the residual used to find the last valid byte. Color rows have three
consecutive channel planes in RGB order, 2552 samples per plane before the
Letter crop.

In duplex, two SET WINDOW commands identify the front and back windows. The
recorded scan command selects both windows. The returned image stream alternates
front and back bytes. After splitting the stream, each side uses the same
planar RGB conversion. The worker flips the front horizontally and passes the
back in its observed orientation. SANE receives the two images as consecutive
pages, with the second buffered before the next sheet is fed.

The fixed simplex and duplex command profiles in `r10scan.py` come from observed
traffic on one R10. The calibration parameters have not been characterized
across units or firmware versions. `r10decode.py` contains the shared pixel
decoder and a CLI for the recorded simplex PCAP formats. Physical scans use
the live mailbox transport and require neither packet capture nor tshark.

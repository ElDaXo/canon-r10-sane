#!/usr/bin/env python3
"""Escaneo experimental de una hoja del Canon R10 desde Linux."""
import argparse
import fcntl
import math
import mmap
import os
from pathlib import Path
import signal
import stat
import struct
import sys
import time

from PIL import Image

from r10decode import PAGE_REQUEST, decode_duplex, decode_page
from r10probe import (
    CDB, HEADER, IDLE, INDATA, PENDING, RESPONSE, SECTOR, STATUS, TRANSFER,
    PartitionNotReady, ProbeError, identities, require, timed_out, validate_fat,
)

# Exact command and outgoing parameter bytes from the R10 color capture.
PROFILE = (
    ("TEST UNIT READY", "000000000000000000000000",
     ""),
    ("OBJECT POSITION reset", "310000000000000000000000",
     ""),
    ("MODE SELECT", "151000000c00000000000000",
     "0002b00000000000000000000306000004b00000"),
    ("SET WINDOW", "240000000000000034000000",
     "0002b00000000000000000000000002c0000012c009600000000fffffe28000027e0000045f880808005080000100000000000000000000000008400"),
    ("SET SCAN MODE 32", "d61000001400000000000000",
     "0002b0000000000013000000320e0001000060000000000000000000"),
    ("SET SCAN MODE 30", "d61000001400000000000000",
     "0002b0000000000013000000300e0000000000000000000000000000"),
    ("SET SCAN MODE 36", "d61000001400000000000000",
     "0002b0000000000013000000360e0000000000000000000000000000"),
    ("COR CAL", "e10000000003000028000000",
     "0002b00000000000030303009191910008b70b830a6f0000000000000000000080808000000000000000000000000000"),
    ("SCAN", "1b0000000100000000000000",
     "0002b0000000000000"),
    ("OBJECT POSITION feed", "310100000000000000000000",
     ""),
)
# Duplex settings recorded on this R10. The final calibration values are
# experimental, as with the fixed simplex profile.
DUPLEX_PROFILE = (
    ("TEST UNIT READY", "000000000000000000000000",
     ""),
    ("OBJECT POSITION reset", "310000000000000000000000",
     ""),
    ("MODE SELECT", "151000000c00000000000000",
     "0002b00000000000000000000306000004b00000"),
    ("SET WINDOW frente", "240000000000000034000000",
     "0002b00000000000000000000000002c0000012c009600000000fffffe28000027e0000045f880808005080000100000000000000000000000008400"),
    ("SET WINDOW reverso", "240000000000000034000000",
     "0002b00000000000000000000000002c0100012c009600000000fffffe28000027e0000045f880808005080000100000000000000000000000008400"),
    ("SET SCAN MODE 32 dúplex", "d61000001400000000000000",
     "0002b0000000000013000000320e0201000060000000000000000000"),
    ("SET SCAN MODE 30", "d61000001400000000000000",
     "0002b0000000000013000000300e0000000000000000000000000000"),
    ("SET SCAN MODE 36", "d61000001400000000000000",
     "0002b0000000000013000000360e0000000000000000000000000000"),
    ("COR CAL dúplex", "e10000000003000028000000",
     "0002b00000000000030303009191910008bb0b740a5f000000000000141414008f8f8f0007940ba1082d000000000000"),
    ("SCAN dúplex", "1b0000000200000000000000",
     "0002b000000000000001"),
    ("OBJECT POSITION feed", "310100000000000000000000",
     ""),
)
PANEL = bytes.fromhex("28008400000000000800")
READ_PAGE = bytes.fromhex("2800000000001fc68000")
SENSE = bytes.fromhex("030000000e00")
CHECK_CONDITION = bytes.fromhex("00000002")
TRANSPORT_SIZE = (PAGE_REQUEST + SECTOR - 1) // SECTOR * SECTOR
MAX_BLOCKS = 16
# Cold mailbox seen before the first command in the original capture (frame 414).
COLD_MAILBOX = (bytes(28) + RESPONSE[8:]).ljust(SECTOR, b"\0")


def mailbox_ready(sector):
    return (sector[:12] == HEADER and sector[STATUS] == IDLE
            or sector in (bytes(SECTOR), COLD_MAILBOX))


def request(cdb, outgoing=b""):
    require(len(cdb) <= 12 and len(outgoing) <= SECTOR - 32, "Comando demasiado largo")
    prefix = HEADER + cdb.ljust(12, b"\0") + PENDING
    body = len(outgoing).to_bytes(4, "big") + outgoing if outgoing else b""
    return (prefix + body).ljust(SECTOR, b"\0")


PROFILE_SECTORS = [(name, request(bytes.fromhex(cdb), bytes.fromhex(data)))
                   for name, cdb, data in PROFILE]
ALLOWED = {request(cdb) for cdb in (CDB, PANEL, READ_PAGE, SENSE)}
DUPLEX_SECTORS = [(name, request(bytes.fromhex(cdb), bytes.fromhex(data)))
                  for name, cdb, data in DUPLEX_PROFILE]
ALLOWED.update(sector for _, sector in PROFILE_SECTORS + DUPLEX_SECTORS)


def command(read, write, sector, deadline, accepted=(IDLE,)):
    require(sector in ALLOWED, "Comando fuera del perfil")
    require(time.monotonic() < deadline, "Tiempo agotado antes del comando")
    write(sector)
    while time.monotonic() < deadline:
        reply = read(TRANSFER, SECTOR)
        require(reply[:24] == sector[:24], "El buzón no devolvió el eco esperado")
        state = reply[STATUS]
        if state != PENDING:
            require(state in accepted, f"Estado del buzón {state.hex()} para {sector[12]:02x}")
            return state
        time.sleep(min(0.016, max(0, deadline - time.monotonic())))
    raise ProbeError(f"Tiempo agotado esperando el comando {sector[12]:02x}")


class NoPaperError(ProbeError):
    pass


def panel_reply(read, write, deadline):
    state = command(read, write, request(PANEL), deadline, (IDLE, CHECK_CONDITION))
    if state == CHECK_CONDITION:
        command(read, write, request(SENSE), deadline)
        sense = read(INDATA, SECTOR)[:14]
        if (sense[0] & 0x7f) in (0x70, 0x71):
            key, asc, ascq = sense[2] & 0x0f, sense[12], sense[13]
            print(f"Panel CHECK CONDITION: sense={sense.hex()} "
                  f"key={key:02x} ASC={asc:02x} ASCQ={ascq:02x}", flush=True)
            if key == 6 and asc == 0x29:
                # Unit attention after power-on or reset. Attempt the panel once more.
                state = command(read, write, request(PANEL), deadline,
                                (IDLE, CHECK_CONDITION))
                if state == IDLE:
                    return read(INDATA, SECTOR)[:8]
                command(read, write, request(SENSE), deadline)
                sense = read(INDATA, SECTOR)[:14]
        raise ProbeError(f"Panel rechazado por el R10. REQUEST SENSE={sense.hex()}")
    return read(INDATA, SECTOR)[:8]


def interpret_panel(panel):
    if panel[:7] == bytes.fromhex("00000001000000") and (panel[7] & 0xde) == 0x02:
        return (panel[7] & 1) == 0
    return None


def read_panel(read, write, deadline):
    panel = panel_reply(read, write, deadline)
    return panel.hex(), interpret_panel(panel)


def no_paper_sense(sense):
    return (len(sense) >= 14 and (sense[0] & 0x7f) in (0x70, 0x71)
            and (sense[2] & 0x0f) == 5 and sense[12:14] == b"\x3a\x00")


def scan(read, write, deadline, panel_only=False, panel_init=False, allow_unconfirmed=False, next_sheet=False, duplex=False):
    command(read, write, request(CDB), deadline)
    require(read(INDATA, SECTOR)[:36] == RESPONSE, "Identificación INQUIRY distinta de R10 2.02")
    if panel_init:
        mode_select = next(sector for name, sector in PROFILE_SECTORS if name == "MODE SELECT")
        print("MODE SELECT: aplicando el modo de la captura antes de consultar el panel",
              flush=True)
        command(read, write, mode_select, deadline)
    panel, paper = read_panel(read, write, deadline)
    if panel_only:
        status = "estado de papel sin interpretar" if paper is None else (
            "papel probable" if paper else "sin papel probable")
        print(f"Panel {panel} ({status})", flush=True)
        return None
    if allow_unconfirmed:
        print(f"Panel {panel} (consulta informativa; la alimentación confirmará si hay papel)",
              flush=True)
    else:
        require(paper is not None, f"Estado de panel sin interpretar: {panel}")
        print(f"Panel {panel} ({'papel probable' if paper else 'sin papel probable'})", flush=True)
        if not paper:
            panel_deadline = min(deadline, time.monotonic() + 3)
            print("Esperando al sensor de papel durante hasta 3 segundos", flush=True)
            while not paper and time.monotonic() + 0.25 < panel_deadline:
                time.sleep(0.25)
                panel, paper = read_panel(read, write, panel_deadline)
                require(paper is not None, f"Estado de panel sin interpretar: {panel}")
            print(f"Panel final {panel} ({'papel probable' if paper else 'sin papel probable'})",
                  flush=True)
            if not paper:
                raise NoPaperError("No se detectó papel en el alimentador")
    # A continued job already has a configured acquisition. The official
    # host tries OBJECT POSITION feed directly after the preceding page.
    profile = DUPLEX_SECTORS if duplex else PROFILE_SECTORS
    sequence = profile[-1:] if next_sheet else profile
    for name, sector in sequence:
        print(name, flush=True)
        state = command(read, write, sector, deadline, (IDLE, CHECK_CONDITION))
        if state == CHECK_CONDITION:
            command(read, write, request(SENSE), deadline)
            sense = read(INDATA, SECTOR)[:14]
            if no_paper_sense(sense):
                raise NoPaperError(f"{name}: el R10 no encontró papel")
            raise ProbeError(f"{name} rechazado. REQUEST SENSE={sense.hex()}")
    blocks = []
    for _ in range(MAX_BLOCKS * (2 if duplex else 1)):
        state = command(read, write, request(READ_PAGE), deadline, (IDLE, CHECK_CONDITION))
        blocks.append(b"".join(
            read(INDATA + offset // SECTOR, min(65536, TRANSPORT_SIZE - offset))
            for offset in range(0, TRANSPORT_SIZE, 65536)
        ))
        if state == CHECK_CONDITION:
            command(read, write, request(SENSE), deadline)
            sense = read(INDATA, SECTOR)[:14]
            if no_paper_sense(sense):
                raise NoPaperError("El R10 notificó que no encontró papel")
            return (decode_duplex if duplex else decode_page)(blocks, sense)
    raise ProbeError("Se alcanzó el máximo de bloques sin encontrar el fin de página")


def initial_identity(device, deadline, next_sheet):
    partition_deadline = min(deadline, time.monotonic() + 2)
    while True:
        try:
            return identities(device)
        except PartitionNotReady:
            if not next_sheet or time.monotonic() + 0.05 >= partition_deadline:
                raise
            time.sleep(0.05)


def run_device(path, mode, deadline, on_page, allow_unconfirmed=False, next_sheet=False, duplex=False):
    initial = path.stat()
    require(stat.S_ISBLK(initial.st_mode), "Se requiere un disco de bloques")
    identity = initial_identity(initial.st_rdev, deadline, next_sheet)
    active = mode != "dry-run"
    flags = os.O_EXCL | os.O_DIRECT | os.O_CLOEXEC
    fd = os.open(path, flags | (os.O_RDWR | os.O_DSYNC if active else os.O_RDONLY))
    try:
        opened = os.fstat(fd)
        require(stat.S_ISBLK(opened.st_mode) and opened.st_rdev == initial.st_rdev,
                "El disco cambió al abrirlo")
        diskseq = struct.unpack("=Q", fcntl.ioctl(fd, 0x80081280, bytes(8)))[0]
        sector_size = struct.unpack("=I", fcntl.ioctl(fd, 0x1268, bytes(4)))[0]
        require(diskseq == identity[1] and sector_size == SECTOR, "Disco abierto inesperado")
        with mmap.mmap(-1, TRANSPORT_SIZE) as aligned, memoryview(aligned) as buffer:
            def read(lba, count):
                require(time.monotonic() < deadline, "Tiempo agotado antes de leer")
                with buffer[:count] as target:
                    require(os.preadv(fd, [target], lba * SECTOR) == count,
                            f"Lectura incompleta en LBA {lba}")
                    return bytes(target)

            def write(sector):
                require(active and sector in ALLOWED, "Escritura fuera del perfil")
                require(identities(opened.st_rdev) == identity, "Cambió la identidad del disco")
                require(time.monotonic() < deadline, "Tiempo agotado antes de escribir")
                with buffer[:SECTOR] as target:
                    target[:] = sector
                    require(os.pwritev(fd, [target], TRANSFER * SECTOR) == SECTOR,
                            "Escritura incompleta; estado del escáner incierto")

            validate_fat(lambda lba: read(lba, SECTOR), indata_span=SECTOR if mode in ("panel", "panel-init") else TRANSPORT_SIZE)
            idle = read(TRANSFER, SECTOR)
            panel_exception = (idle[:24] == request(PANEL)[:24]
                               and idle[STATUS] == CHECK_CONDITION)
            require(mailbox_ready(idle) or panel_exception,
                    "El buzón no está disponible. "
                    f"Cabecera={idle[:12].hex()} CDB={idle[12:24].hex()} "
                    f"estado={idle[STATUS].hex()}")
            if idle[:12] != HEADER:
                print("Buzón de arranque. La primera consulta activa será INQUIRY.", flush=True)
            if active and panel_exception:
                command(read, write, request(SENSE), deadline)
                sense = read(INDATA, SECTOR)[:14]
                print(f"REQUEST SENSE del panel anterior: {sense.hex()}", flush=True)
                key = sense[2] & 0x0f
                require((sense[0] & 0x7f) in (0x70, 0x71) and key == 6 and sense[12] == 0x29,
                        "El error anterior del panel requiere diagnóstico antes de continuar")
            if active:
                result = scan(read, write, deadline,
                              panel_only=mode in ("panel", "panel-init"),
                              panel_init=mode == "panel-init",
                              allow_unconfirmed=allow_unconfirmed, next_sheet=next_sheet, duplex=duplex)
                if result is not None:
                    on_page(*result)
            else:
                print("Dry-run válido. Identidad, FAT12 y buzón inicial verificados.")
                print("Perfil: INQUIRY, panel, " + ", ".join(name for name, _ in PROFILE_SECTORS)
                      + ", READ y REQUEST SENSE.")
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--panel", action="store_true", help="solo consulta INQUIRY y panel")
    modes.add_argument("--panel-init", action="store_true",
                       help="aplica MODE SELECT y consulta el panel sin alimentar papel")
    modes.add_argument("--scan", type=Path, metavar="PNG", help="adquiere una hoja y guarda un PNG")
    parser.add_argument("--flip", choices=("horizontal", "vertical", "both", "none"),
                        default="horizontal")
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 60:
        parser.error("--timeout debe estar entre 0 y 60 segundos")
    if args.scan is not None and (args.scan.exists() or not args.scan.parent.is_dir()):
        parser.error("el PNG debe tener un destino nuevo en un directorio existente")

    def save(page, residual):
        transforms = {"horizontal": Image.Transpose.FLIP_LEFT_RIGHT,
                      "vertical": Image.Transpose.FLIP_TOP_BOTTOM, "both": Image.Transpose.ROTATE_180}
        if args.flip != "none":
            page = page.transpose(transforms[args.flip])
        with args.scan.open("xb") as target:
            page.save(target, format="PNG", dpi=(300, 150))
        print(f"{page.width} × {page.height} RGB, residual {residual}, {args.scan}")

    mode = "dry-run"
    if args.scan is not None:
        mode = "scan"
    elif args.panel:
        mode = "panel"
    elif args.panel_init:
        mode = "panel-init"
    signal.signal(signal.SIGALRM, timed_out)
    deadline = time.monotonic() + args.timeout
    signal.setitimer(signal.ITIMER_REAL, args.timeout)
    try:
        run_device(args.device, mode, deadline, save)
    except (OSError, ValueError, ProbeError) as error:
        print(f"r10scan: {error}", file=sys.stderr)
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return 0


if __name__ == "__main__":
    sys.exit(main())

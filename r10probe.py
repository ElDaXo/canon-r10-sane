#!/usr/bin/env python3
"""Canon R10 experimental INQUIRY probe for Linux. Defaults to dry-run."""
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

SECTOR = 512
DISK_SIZE = 8 * 1024 * 1024
PARTITION = 63
PARTITION_SECTORS = 12225
TRANSFER = 1205
INDATA = 5301
STATUS = slice(24, 28)
IDLE = bytes(4)
PENDING = bytes.fromhex("ffffffff")
HEADER = bytes.fromhex("000000140001900000000000")
CDB = bytes.fromhex("120000002400").ljust(12, b"\0")
REQUEST = (HEADER + CDB + PENDING).ljust(SECTOR, b"\0")
RESPONSE = bytes.fromhex("060002023b000010") + b"CANON   R10             2.02"


class ProbeError(Exception):
    pass


class PartitionNotReady(ProbeError):
    pass


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def identities(device):
    major_minor = f"{os.major(device)}:{os.minor(device)}"
    disk = Path("/sys/dev/block", major_minor).resolve(strict=True)
    require(not (disk / "partition").exists(), "Se requiere el disco completo")
    scsi = (disk / "device").resolve(strict=True)
    require(scsi.name.split(":")[-1] == "0" and
            (scsi / "type").read_text().strip() == "0", "Se requiere disco SCSI LUN 0")
    usb = next((p for p in scsi.parents if (p / "idVendor").is_file()), None)
    require(usb is not None and
            ((usb / "idVendor").read_text().strip(), (usb / "idProduct").read_text().strip())
            == ("1083", "167f"), "USB distinto de Canon 1083:167f")
    require(int((disk / "size").read_text()) * SECTOR == DISK_SIZE and
            int((disk / "queue/logical_block_size").read_text()) == SECTOR,
            "Capacidad o tamaño de sector inesperado en sysfs")
    partitions = [p for p in disk.iterdir() if (p / "partition").is_file()]
    if not partitions:
        raise PartitionNotReady("La partición del R10 todavía no aparece en sysfs")
    require(len(partitions) == 1, "Se esperaba una sola partición")
    partition = partitions[0]
    require(tuple(int((partition / attr).read_text()) for attr in
                  ("partition", "start", "size")) == (1, PARTITION, PARTITION_SECTORS),
            "Partición de sysfs inesperada")
    mounts = {line.split()[2] for line in Path("/proc/self/mountinfo").read_text().splitlines()}
    for node in (disk, partition):
        require((node / "dev").read_text().strip() not in mounts,
                f"{node.name} está montado")
        require(not any((node / "holders").iterdir()), f"{node.name} tiene consumidores activos")
    return disk, int((disk / "diskseq").read_text())


def validate_fat(read, indata_span=SECTOR):
    mbr = read(0)
    partition = mbr[446:462]
    require(mbr[510:] == b"\x55\xaa" and not any(mbr[462:510]) and
            partition[4] == 4 and
            struct.unpack_from("<II", partition, 8) == (PARTITION, PARTITION_SECTORS),
            "MBR distinto del observado")
    boot = read(PARTITION)
    geometry = struct.unpack_from("<HBHBHHBH", boot, 11)
    require(boot[510:] == b"\x55\xaa" and
            geometry == (512, 8, 1, 1, 512, PARTITION_SECTORS, 0xf8, 5) and
            struct.unpack_from("<II", boot, 28) == (PARTITION, 0),
            "Geometría FAT12 distinta de la observada")
    fat_start = PARTITION + 1
    root_start = fat_start + 5
    data_start = root_start + 32
    last_cluster = (PARTITION + PARTITION_SECTORS - data_start) // 8 + 1
    fat = b"".join(read(lba) for lba in range(fat_start, root_start))
    require(fat[:3] == b"\xf8\xff\xff", "Cabecera FAT12 inesperada")

    def next_cluster(cluster):
        offset = cluster + cluster // 2
        value = int.from_bytes(fat[offset:offset + 2], "little")
        return value >> 4 if cluster % 2 else value & 0xfff

    expected = {b"TRANSFERDAT": (140, TRANSFER), b"INDATA  DAT": (652, INDATA)}
    found = set()
    occupied = set()
    root = b"".join(read(lba) for lba in range(root_start, data_start))
    for offset in range(0, len(root), 32):
        entry = root[offset:offset + 32]
        if entry[0] == 0:
            break
        if entry[0] == 0xe5 or entry[11] & 0x08:
            continue
        name = entry[:11]
        require(not entry[11] & 0x10, "Se encontró un subdirectorio FAT inesperado")
        require(entry[20:22] == b"\0\0", "Parte alta de clúster FAT12 no nula")
        first, size = struct.unpack_from("<HI", entry, 26)
        if name in expected:
            cluster, lba = expected[name]
            require(name not in found and size >= SECTOR and first == cluster and
                    data_start + (first - 2) * 8 == lba,
                    f"Mapa inesperado de {name.decode('ascii')}")
            if name == b"INDATA  DAT":
                require(size >= indata_span, "INDATA.DAT es demasiado corto para la lectura")
            found.add(name)
        if size == 0:
            require(first == 0, "Archivo vacío con clúster asignado")
            continue
        cluster = first
        for index in range((size + 4095) // 4096):
            require(2 <= cluster <= last_cluster and cluster not in occupied,
                    "Cadena FAT12 inválida o compartida")
            if name == b"INDATA  DAT" and index * 4096 < indata_span:
                require(cluster == first + index, "INDATA.DAT no es contiguo en el rango requerido")
            occupied.add(cluster)
            cluster = next_cluster(cluster)
        require(cluster >= 0xff8, "Longitud de cadena FAT12 distinta del tamaño de archivo")
    require(found == expected.keys(), "Faltan TRANSFER.DAT o INDATA.DAT")
    for cluster in range(2, last_cluster + 1):
        require(cluster in occupied or next_cluster(cluster) in (0, 0xff7),
                "FAT12 contiene una cadena asignada sin entrada de directorio")


def exchange(read, write, deadline):
    previous = read(TRANSFER)
    require(previous[:12] == HEADER and previous[STATUS] == IDLE,
            "TRANSFER.DAT no presenta cabecera esperada y estado cero")
    require(time.monotonic() < deadline, "Tiempo agotado antes de escribir")
    write(TRANSFER, REQUEST)
    while time.monotonic() < deadline:
        reply = read(TRANSFER)
        require(reply[:24] == REQUEST[:24], "Eco INQUIRY inesperado")
        if reply[STATUS] == IDLE:
            response = read(INDATA)[:36]
            require(time.monotonic() < deadline, "Tiempo agotado al leer INDATA.DAT")
            require(response == RESPONSE, f"Respuesta INQUIRY inesperada: {response.hex()}")
            return response
        require(reply[STATUS] == PENDING, f"Estado INQUIRY inesperado: {reply[STATUS].hex()}")
        time.sleep(min(0.02, max(0, deadline - time.monotonic())))
    raise ProbeError("Tiempo agotado esperando estado cero")


def inspect_device(path, execute, deadline):
    initial = path.stat()
    require(stat.S_ISBLK(initial.st_mode), "Se requiere un dispositivo de bloques")
    identity = identities(initial.st_rdev)
    flags = os.O_EXCL | os.O_DIRECT | os.O_CLOEXEC
    fd = os.open(path, flags | (os.O_RDWR | os.O_DSYNC if execute else os.O_RDONLY))
    try:
        opened = os.fstat(fd)
        require(stat.S_ISBLK(opened.st_mode) and opened.st_rdev == initial.st_rdev,
                "El dispositivo cambió al abrirlo")
        # Linux BLKGETDISKSEQ and BLKSSZGET. The sequence is tied to the open disk.
        sequence = struct.unpack("=Q", fcntl.ioctl(fd, 0x80081280, bytes(8)))[0]
        sector_size = struct.unpack("=I", fcntl.ioctl(fd, 0x1268, bytes(4)))[0]
        require(sequence == identity[1] and sector_size == SECTOR,
                "El disco abierto o su sector lógico no coincide con sysfs")
        with mmap.mmap(-1, mmap.PAGESIZE) as aligned, memoryview(aligned)[:SECTOR] as buffer:
            def read(lba):
                require(os.preadv(fd, [buffer], lba * SECTOR) == SECTOR,
                        f"Lectura incompleta en LBA {lba}")
                return bytes(buffer)

            def write(lba, payload):
                require(execute and lba == TRANSFER and payload == REQUEST,
                        "Escritura no autorizada")
                require(identities(opened.st_rdev) == identity, "Identidad del disco cambió")
                require(time.monotonic() < deadline, "Tiempo agotado antes de escribir")
                buffer[:] = payload
                print(f"Enviando un sector INQUIRY a LBA {lba}", flush=True)
                require(os.pwritev(fd, [buffer], lba * SECTOR) == SECTOR,
                        "Escritura incompleta; estado del dispositivo incierto")

            validate_fat(read)
            if execute:
                return exchange(read, write, deadline)
            previous = read(TRANSFER)
            require(previous[:12] == HEADER and previous[STATUS] == IDLE,
                    "TRANSFER.DAT no presenta cabecera esperada y estado cero")
    finally:
        os.close(fd)


def timed_out(_signum, _frame):
    raise TimeoutError("Tiempo agotado; si se inició una escritura, su resultado es incierto")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--image", type=Path, help="imagen de disco regular, solo lectura")
    target.add_argument("--device", type=Path, help="disco completo LUN 0")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="validar y mostrar INQUIRY (por defecto)")
    mode.add_argument("--execute-inquiry", action="store_true",
                      help="autorizar explícitamente una escritura de 512 B en el dispositivo")
    parser.add_argument("--timeout", type=float, default=5.0, help="límite total en segundos")
    args = parser.parse_args()
    if args.execute_inquiry and args.device is None:
        parser.error("--execute-inquiry requiere --device")
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 60:
        parser.error("--timeout debe estar en el intervalo (0, 60]")
    signal.signal(signal.SIGALRM, timed_out)
    deadline = time.monotonic() + args.timeout
    signal.setitimer(signal.ITIMER_REAL, args.timeout)
    try:
        if args.image is not None:
            require(stat.S_ISREG(args.image.stat().st_mode), "Se requiere una imagen regular")
            fd = os.open(args.image, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_size == DISK_SIZE,
                        "Se requiere una imagen regular de 8 MiB")

                def read_image(lba):
                    sector = os.pread(fd, SECTOR, lba * SECTOR)
                    require(len(sector) == SECTOR, f"Lectura incompleta en LBA {lba}")
                    return sector

                validate_fat(read_image)
            finally:
                os.close(fd)
        else:
            response = inspect_device(args.device, args.execute_inquiry, deadline)
            if response is not None:
                print(f"INQUIRY verificado: {response.hex(' ')}")
                return 0
        print(f"Dry-run válido. Escritura propuesta: LBA {TRANSFER}, {SECTOR} bytes.")
        print(REQUEST.hex(" "))
        print(f"Lecturas propuestas: estado en LBA {TRANSFER}, respuesta en LBA {INDATA}.")
        return 0
    except (ProbeError, OSError) as error:
        print(f"r10probe: {error}", file=sys.stderr)
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    sys.exit(main())

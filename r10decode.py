#!/usr/bin/env python3
"""Extrae la primera página RGB del Canon R10 desde una captura USB."""
import argparse
from bisect import bisect_left, bisect_right
import json
from pathlib import Path
import re
import subprocess
import sys

from PIL import Image

HEADER = bytes.fromhex("000000140001900000000000")
DATA_LBA = 5301
TRANSFER_LBA = 1205
PAGE_REQUEST = 0x1fc680
WIDTH = 2552


def tshark(capture, display_filter, *options):
    return subprocess.run(
        ["tshark", "-r", str(capture), "-Y", display_filter, *options],
        capture_output=True, text=True, check=True,
    ).stdout


def packets(capture, display_filter):
    ids = tshark(capture, display_filter, "-T", "fields", "-e", "frame.number",
                 "-e", "frame.len", "-e", "usb.endpoint_address").splitlines()
    frames = json.loads(tshark(capture, display_filter, "-T", "jsonraw"))
    for row, frame in zip(ids, frames, strict=True):
        number, wire_length, endpoint = row.split()
        raw = bytes.fromhex(frame["_source"]["layers"]["frame_raw"][0])
        # The Linux usbmon and Windows USBPcap filters select different link headers.
        header_length = {539: 27, 576: 64}.get(int(wire_length))
        yield int(number), int(wire_length), endpoint, header_length, raw


def decode(capture, bus, device, allow_truncated):
    target = f"usb.bus_id == {bus} && usb.device_address == {device}"
    descriptor = tshark(capture, target + " && usb.idVendor == 0x1083 && usb.idProduct == 0x167f",
                        "-T", "fields", "-e", "frame.number")
    if not descriptor:
        raise ValueError("La captura no identifica este dispositivo como Canon 1083:167f")
    commands = packets(capture, target + " && usb.endpoint_address == 0x02 && (frame.len == 539 || frame.len == 576)")
    page_reads = []
    page_commands = {}
    sense_frame = None
    link_header = None
    for number, _, _, header, raw in commands:
        sector = raw[header:]
        if sector[:12] != HEADER or sector[24:28] != b"\xff" * 4:
            continue
        cdb = sector[12:24]
        if cdb[:3] == b"\x28\x00\x00" and int.from_bytes(cdb[6:9], "big") == PAGE_REQUEST:
            page_reads.append(number)
            page_commands[number] = sector[:24]
            link_header = header
        elif page_reads and cdb[0] == 3:
            sense_frame = number
            break
    if not page_reads or sense_frame is None:
        raise ValueError("No se encontró una secuencia de página compatible seguida de REQUEST SENSE")

    window = f"{target} && frame.number > {page_reads[0]} && frame.number <= {sense_frame + 64}"
    read_filter = window + ' && _ws.col.info contains "SCSI Read(10)" && _ws.col.info contains "LBA:"'
    rows = tshark(capture, read_filter, "-T", "fields", "-e", "frame.number",
                  "-e", "_ws.col.Info").splitlines()
    jobs = {}
    for row in rows:
        match = re.match(r"(\d+)\s+SCSI Read\(10\) LUN: 0x00 (\d+) bytes .* LBA: 0x([0-9a-fA-F]+)", row)
        if match:
            number, size, lba = match.groups()
            jobs[int(number)] = (int(size), int(lba, 16), bytearray())
    starts = list(jobs)
    if not starts:
        raise ValueError("No se encontraron lecturas de transporte para la página")

    inbound = packets(capture, window + f" && usb.endpoint_address == 0x81 && frame.len > {link_header + 13}")
    missing = 0
    completion = {}
    for number, wire_length, _, _, raw in inbound:
        index = bisect_left(starts, number) - 1
        if index < 0:
            continue
        size, lba, data = jobs[starts[index]]
        payload = raw[link_header:]
        if lba == TRANSFER_LBA and number < sense_frame:
            command_index = bisect_right(page_reads, number) - 1
            command = page_reads[command_index]
            if len(payload) == 512 and payload[:24] == page_commands[command]:
                state = payload[24:28]
                if state != b"\xff" * 4:
                    completion[command] = state
            continue
        if lba < DATA_LBA or len(data) == size:
            continue
        expected = wire_length - link_header
        if len(payload) < expected:
            if not allow_truncated:
                raise ValueError(f"Trama {number} truncada. Usa --allow-truncated para rellenar huecos.")
            missing += expected - len(payload)
            payload = payload.ljust(expected, b"\xff")
        if len(data) + len(payload) > size:
            raise ValueError(f"La lectura anunciada en trama {starts[index]} contiene datos de más")
        data.extend(payload)

    states = [completion.get(command) for command in page_reads]
    if states != [bytes(4)] * (len(states) - 1) + [b"\0\0\0\x02"]:
        raise ValueError(f"Estados inesperados en las lecturas de página: {states!r}")

    blocks = [bytearray() for _ in page_reads]
    sense = None
    for number, (size, lba, data) in jobs.items():
        if lba == TRANSFER_LBA or lba < DATA_LBA:
            continue
        if number > sense_frame:
            if lba == DATA_LBA and len(data) >= 14:
                sense = data[:14]
                break
            continue
        index = bisect_right(page_reads, number) - 1
        block = blocks[index]
        if lba != DATA_LBA + len(block) // 512 or len(data) != size:
            raise ValueError(f"Lectura incompleta o no consecutiva en trama {number}")
        block.extend(data)
    image, residual = decode_page(blocks, sense)
    return image, len(blocks), residual, missing


def page_payload(blocks, sense):
    """Strip the transport padding and the final SCSI residual."""
    transport_size = (PAGE_REQUEST + 511) // 512 * 512
    if not blocks or not all(len(block) == transport_size for block in blocks):
        raise ValueError("Faltan sectores de uno o más bloques de página")
    if sense is None or len(sense) < 14 or sense[0] != 0xf0 or sense[2] != 0x20:
        raise ValueError("REQUEST SENSE no contiene el residual ILI esperado")
    residual = int.from_bytes(sense[3:7], "big")
    if residual >= PAGE_REQUEST:
        raise ValueError("Residual fuera de rango")
    pixels = b"".join(block[:PAGE_REQUEST] for block in blocks[:-1]) + blocks[-1][:PAGE_REQUEST - residual]
    return pixels, residual


def rgb_page(pixels):
    height, remainder = divmod(len(pixels), WIDTH * 3)
    if not height or remainder:
        raise ValueError("El tamaño válido no forma filas RGB completas de 2552 píxeles")
    channels = []
    for channel in range(3):
        offset = channel * WIDTH
        plane = b"".join(pixels[row + offset:row + offset + WIDTH]
                         for row in range(0, len(pixels), WIDTH * 3))
        channels.append(Image.frombytes("L", (WIDTH, height), plane))
    return Image.merge("RGB", channels)


def decode_page(blocks, sense):
    pixels, residual = page_payload(blocks, sense)
    return rgb_page(pixels), residual


def decode_duplex(blocks, sense):
    pixels, residual = page_payload(blocks, sense)
    if len(pixels) % (WIDTH * 6):
        raise ValueError("El bloque dúplex no contiene filas completas de ambas caras")
    return (rgb_page(pixels[0::2]), rgb_page(pixels[1::2])), residual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--bus", type=int, required=True)
    parser.add_argument("--device", type=int, required=True)
    parser.add_argument("--flip", choices=("none", "horizontal", "vertical", "both"), default="none")
    parser.add_argument("--allow-truncated", action="store_true",
                        help="rellena bytes ausentes con 0xff y reporta la pérdida")
    args = parser.parse_args()
    try:
        page, blocks, residual, missing = decode(args.capture, args.bus, args.device, args.allow_truncated)
        transforms = {
            "horizontal": Image.Transpose.FLIP_LEFT_RIGHT,
            "vertical": Image.Transpose.FLIP_TOP_BOTTOM,
            "both": Image.Transpose.ROTATE_180,
        }
        if args.flip in transforms:
            page = page.transpose(transforms[args.flip])
        with args.output.open("xb") as target:
            page.save(target, format="PNG", dpi=(300, 150))
        print(f"{page.width} × {page.height} RGB, {blocks} bloques, residual {residual}")
        if missing:
            print(f"Captura incompleta. Bytes de transporte rellenados: {missing}", file=sys.stderr)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"r10decode: {getattr(error, 'stderr', None) or error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

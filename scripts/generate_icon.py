"""Generate PaperLoom's two-tone book icon using only the Python standard library.

Run: python -I scripts/generate_icon.py
No downloaded artwork, GUI initialization or imaging dependency is required.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import struct
import zlib


SIZE = 256
SCALE = 3
TEAL = (15, 111, 115, 255)
MINT = (85, 216, 183, 255)
PAPER = (247, 254, 249, 255)


def polygon(pixels: bytearray, width: int, points: list[tuple[float, float]], color: tuple[int, int, int, int]) -> None:
    vertices = [(x * SCALE, y * SCALE) for x, y in points]
    low = max(0, int(min(y for _, y in vertices)))
    high = min(width, int(max(y for _, y in vertices)) + 1)
    for y in range(low, high):
        scan = y + 0.5
        intersections = []
        for (x1, y1), (x2, y2) in zip(vertices, vertices[1:] + vertices[:1]):
            if min(y1, y2) <= scan < max(y1, y2):
                intersections.append(x1 + (scan - y1) * (x2 - x1) / (y2 - y1))
        intersections.sort()
        for start, end in zip(intersections[::2], intersections[1::2]):
            left, right = max(0, round(start)), min(width, round(end))
            offset = (y * width + left) * 4
            pixels[offset : offset + (right - left) * 4] = bytes(color) * (right - left)


def artwork() -> tuple[bytearray, int]:
    width = SIZE * SCALE
    pixels = bytearray(width * width * 4)
    # Rounded-square tile; a restrained vertical tint gives depth at large sizes.
    for y in range(8 * SCALE, 248 * SCALE):
        logical_y = (y + 0.5) / SCALE
        if logical_y < 52:
            inset = 44 - (44**2 - (52 - logical_y) ** 2) ** 0.5
        elif logical_y > 204:
            inset = 44 - (44**2 - (logical_y - 204) ** 2) ** 0.5
        else:
            inset = 0
        left = round((8 + inset) * SCALE)
        right = width - left
        tint = int((1 - logical_y / SIZE) * 8)
        color = bytes((TEAL[0], TEAL[1] + tint, TEAL[2] + tint, 255))
        offset = (y * width + left) * 4
        pixels[offset : offset + (right - left) * 4] = color * (right - left)
    # Offset under-page edge, open ivory page and fresh green translation page.
    polygon(pixels, width, [(41, 70), (111, 82), (128, 98), (145, 82), (216, 70), (216, 184), (148, 196), (128, 211), (108, 196), (41, 184)], (8, 91, 96, 255))
    polygon(pixels, width, [(46, 53), (107, 63), (122, 76), (122, 194), (106, 183), (46, 173)], PAPER)
    polygon(pixels, width, [(134, 76), (149, 63), (210, 53), (210, 173), (150, 183), (134, 194)], MINT)
    # Quiet reading lines follow the page perspective, staying distinct at 24 px.
    for y, length in ((91, 44), (115, 44), (139, 31)):
        polygon(pixels, width, [(63, y), (63 + length, y + 7), (63 + length, y + 13), (63, y + 6)], (121, 171, 165, 255))
    for y, length in ((92, 41), (116, 41), (140, 28)):
        polygon(pixels, width, [(151, y + 7), (151 + length, y), (151 + length, y + 6), (151, y + 13)], (17, 119, 114, 255))
    return pixels, width


def chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)


def png(pixels: bytearray, source_width: int, size: int) -> bytes:
    stride = source_width // size
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            sums = [0, 0, 0, 0]
            for sy in range(y * stride, (y + 1) * stride):
                for sx in range(x * stride, (x + 1) * stride):
                    offset = (sy * source_width + sx) * 4
                    for component in range(4):
                        sums[component] += pixels[offset + component]
            rows.extend(round(value / (stride * stride)) for value in sums)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "assets" / "icon.ico")
    parser.add_argument("--preview", type=Path)
    args = parser.parse_args()
    pixels, width = artwork()
    sizes = (16, 24, 32, 48, 64, 128, 256)
    images = [png(pixels, width, size) for size in sizes]
    directory = bytearray(struct.pack("<HHH", 0, 1, len(sizes)))
    offset = 6 + 16 * len(sizes)
    for size, image in zip(sizes, images):
        directory.extend(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(image), offset))
        offset += len(image)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(directory + b"".join(images))
    if args.preview:
        args.preview.parent.mkdir(parents=True, exist_ok=True)
        args.preview.write_bytes(images[-1])
    print(f"Generated {args.output} ({len(sizes)} resolutions)")


if __name__ == "__main__":
    main()

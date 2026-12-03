"""Draw assets/apex.ico (the Desktop shortcut's icon) with the standard library only.

    python tools/make_icon.py

A rounded dark tile with a blue apex mark, at 256, 64, 48, 32 and 16 px, stored as
PNG images inside one .ico (Windows Vista and later read that form).
"""
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / 'assets' / 'apex.ico'
BG, FG = (11, 15, 23), (79, 156, 255)


def pixel(x, y, n):
    """RGBA of one pixel of an n-by-n icon; x, y are in 0..1 (the pixel's centre)."""
    r = 0.22                                             # corner radius of the tile
    cx, cy = min(max(x, r), 1 - r), min(max(y, r), 1 - r)
    if (x - cx) ** 2 + (y - cy) ** 2 > r * r:
        return (0, 0, 0, 0)                              # outside the rounded tile
    # the mark: an "A" without its crossbar (two legs meeting at the apex), plus a dot under it
    top, base, half, thick = 0.20, 0.78, 0.30, 0.085
    if top <= y <= base:
        spread = half * (y - top) / (base - top)         # how far the legs are from the centre at this height
        if abs(abs(x - 0.5) - spread) <= thick * (0.75 + 0.5 * (y - top)):
            return (*FG, 255)
    if (x - 0.5) ** 2 + (y - 0.70) ** 2 <= 0.055 ** 2:
        return (*FG, 255)
    return (*BG, 255)


def png(n, ss=4):
    """An n-by-n RGBA PNG, each pixel the average of ss*ss samples (smooth edges)."""
    rows = []
    for j in range(n):
        row = bytearray([0])                             # filter type 0
        for i in range(n):
            acc = [0, 0, 0, 0]
            for b in range(ss):
                for a in range(ss):
                    p = pixel((i + (a + 0.5) / ss) / n, (j + (b + 0.5) / ss) / n, n)
                    for k in range(3):
                        acc[k] += p[k] * p[3]
                    acc[3] += p[3]
            alpha = acc[3] // (ss * ss)
            row += bytes([acc[k] // acc[3] if acc[3] else 0 for k in range(3)] + [alpha])
        rows.append(bytes(row))
    chunk = lambda tag, data: struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', n, n, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b''.join(rows), 9)) + chunk(b'IEND', b''))


def main():
    sizes = [256, 64, 48, 32, 16]
    images = [png(n) for n in sizes]
    head = struct.pack('<HHH', 0, 1, len(sizes))
    offset = len(head) + 16 * len(sizes)
    entries = b''
    for n, img in zip(sizes, images):
        entries += struct.pack('<BBBBHHII', n % 256, n % 256, 0, 0, 1, 32, len(img), offset)
        offset += len(img)
    OUT.write_bytes(head + entries + b''.join(images))
    print('wrote', OUT, OUT.stat().st_size, 'bytes')


if __name__ == '__main__':
    main()

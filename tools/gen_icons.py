#!/usr/bin/env python3
"""生成应用图标（纯标准库，无 Pillow 依赖）：圆角渐变底 + 白色下载箭头。"""
import struct
import sys
import zlib
from pathlib import Path

SS = 4  # 超采样倍数


def lerp(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def rounded_rect_hit(x, y, size, radius, inset=0.0):
    x0 = y0 = inset
    x1 = y1 = size - inset
    r = radius
    if x < x0 or y < y0 or x > x1 or y > y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def render(size):
    S = size * SS
    top = (76, 125, 255)
    bottom = (122, 69, 255)
    radius = S * 0.22
    # 箭头几何（按 256 基准比例）
    k = S / 256.0
    shaft_w = 30 * k
    shaft_top = 54 * k
    shaft_bottom = 150 * k
    head_top = 134 * k
    head_bottom = 196 * k
    head_half = 58 * k
    bar_top = 214 * k
    bar_bottom = 232 * k
    bar_half = 62 * k
    cx = S / 2.0

    px = bytearray(S * S * 4)
    for y in range(S):
        t = y / (S - 1)
        bg = lerp(top, bottom, t)
        for x in range(S):
            i = (y * S + x) * 4
            if not rounded_rect_hit(x + 0.5, y + 0.5, S, radius):
                px[i:i + 4] = b"\x00\x00\x00\x00"
                continue
            r, g, b = bg
            # 白色图形
            in_shaft = abs(x - cx) <= shaft_w / 2 and shaft_top <= y <= shaft_bottom
            in_head = False
            if head_top <= y <= head_bottom:
                frac = (y - head_top) / (head_bottom - head_top)
                if abs(x - cx) <= head_half * (1 - frac):
                    in_head = True
            in_bar = abs(x - cx) <= bar_half and bar_top <= y <= bar_bottom
            if in_shaft or in_head or in_bar:
                r = g = b = 255
            px[i:i + 4] = bytes((r, g, b, 255))

    # 降采样
    out = bytearray(size * size * 4)
    n = SS * SS
    for y in range(size):
        for x in range(size):
            acc = [0, 0, 0, 0]
            for dy in range(SS):
                row = (y * SS + dy) * S
                for dx in range(SS):
                    i = (row + x * SS + dx) * 4
                    for c in range(4):
                        acc[c] += px[i + c]
            o = (y * size + x) * 4
            out[o:o + 4] = bytes(v // n for v in acc)
    return bytes(out)


def write_png(path, size, rgba):
    raw = bytearray()
    stride = size * 4
    for y in range(size):
        raw.append(0)
        raw += rgba[y * stride:(y + 1) * stride]

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(png)
    print(f"{path} ({size}x{size}, {len(png)} bytes)")


if __name__ == "__main__":
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    for size in (64, 256):
        data = render(size)
        name = "ICON.PNG" if size == 64 else "ICON_256.PNG"
        write_png(root / name, size, data)
        write_png(root / "app" / "ui" / "images" / f"icon_{size}.png", size, data)

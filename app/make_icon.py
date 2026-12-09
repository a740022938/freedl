# -*- coding: utf-8 -*-
"""生成 FreeDL 图标：纯标准库写 PNG，再包成 ICO。"""
import struct
import zlib
import os
import math

S = 256
px = bytearray()

for y in range(S):
    for x in range(S):
        cx, cy = x / S, y / S
        # 圆角方块底
        r = 56 / S
        dx = max(abs(cx - 0.5) - (0.5 - r), 0)
        dy = max(abs(cy - 0.5) - (0.5 - r), 0)
        inside = (dx * dx + dy * dy) ** 0.5 <= r
        if not inside:
            px += b"\x00\x00\x00\x00"
            continue
        # 渐变背景
        t = (cx + cy) / 2
        rr = int(30 + 110 * t)
        gg = int(150 - 40 * t)
        bb = int(255 - 20 * t)
        # 向下箭头
        ax, ay = abs(cx - 0.5), cy
        arrow = False
        if 0.22 <= ay <= 0.60 and ax <= 0.075:
            arrow = True
        if 0.60 <= ay <= 0.72 and ax <= (0.72 - ay) * 1.35:
            arrow = True
        if 0.74 <= ay <= 0.80 and ax <= 0.22:
            arrow = True
        if arrow:
            rr, gg, bb = 255, 255, 255
        px += bytes((max(0, min(255, rr)), max(0, min(255, gg)), max(0, min(255, bb)), 255))

raw = bytearray()
for y in range(S):
    raw += b"\x00" + px[y * S * 4:(y + 1) * S * 4]


def chunk(tag, data):
    return (struct.pack(">I", len(data)) + tag + data +
            struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


png = (b"\x89PNG\r\n\x1a\n" +
       chunk(b"IHDR", struct.pack(">IIBBBBB", S, S, 8, 6, 0, 0, 0)) +
       chunk(b"IDAT", zlib.compress(bytes(raw), 9)) +
       chunk(b"IEND", b""))

out_dir = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(out_dir, "freedl.png"), "wb") as f:
    f.write(png)

ico = (struct.pack("<HHH", 0, 1, 1) +
       struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png)
with open(os.path.join(out_dir, "freedl.ico"), "wb") as f:
    f.write(ico)

print("icon written:", os.path.join(out_dir, "freedl.ico"), len(ico), "bytes")

#!/usr/bin/env python3
"""The savesync window, opened from the app icon.

Shows whether syncing is running, which games are synced, the Save Vault and
the other devices, and lets you add games, sync now and change the vault.
Also creates the app icon itself (`savesync.py install-shortcut`).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import logging
import math
import os
import plistlib
import queue
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import savesync as ss  # noqa: E402

IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
APP_NAME = "savesync"
REPO_URL = "https://github.com/jarridkam/savesync"


def open_path(path):
    path = str(path)
    if IS_MAC:
        subprocess.Popen(["open", path])
    elif IS_WIN:
        os.startfile(path)  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", path])


# =========================================================================== icon
# Drawn in code so there's no image file to ship: a rounded square with a blue
# gradient and two white arrows chasing each other in a circle.

def _cov(d, n):
    x = 0.5 - d * n
    return 0.0 if x <= 0 else 1.0 if x >= 1 else x


def _sd_round_box(px, py, half, r):
    qx, qy = abs(px) - (half - r), abs(py) - (half - r)
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def _sd_triangle(p, a, b, c):
    def sub(u, v):
        return (u[0] - v[0], u[1] - v[1])

    def dot(u, v):
        return u[0] * v[0] + u[1] * v[1]

    e0, e1, e2 = sub(b, a), sub(c, b), sub(a, c)
    v0, v1, v2 = sub(p, a), sub(p, b), sub(p, c)

    def edge(v, e):
        t = max(0.0, min(1.0, dot(v, e) / dot(e, e)))
        return (v[0] - e[0] * t, v[1] - e[1] * t)

    pq0, pq1, pq2 = edge(v0, e0), edge(v1, e1), edge(v2, e2)
    s = 1.0 if e0[0] * e2[1] - e0[1] * e2[0] > 0 else -1.0
    dist2 = min(dot(pq0, pq0), dot(pq1, pq1), dot(pq2, pq2))
    inside = min(s * (v0[0] * e0[1] - v0[1] * e0[0]), s * (v1[0] * e1[1] - v1[1] * e1[0]),
                 s * (v2[0] * e2[1] - v2[1] * e2[0]))
    return -math.sqrt(dist2) * (1.0 if inside > 0 else -1.0)


def render_drawn_icon(n: int, margin: float) -> bytes:
    """Fallback when icon.png is missing: a drawn icon at n x n, as PNG bytes."""
    s = 1 - 2 * margin
    half, radius = s / 2, 0.2245 * s
    ring_r, ring_t, arrow_w = 0.25 * s, 0.085 * s, 0.11 * s
    delta = 1.5 * arrow_w / ring_r
    arcs = []
    for start, end in ((math.radians(30), math.radians(150)), (math.radians(210), math.radians(330))):
        tip = (ring_r * math.cos(end + delta), ring_r * math.sin(end + delta))
        b1 = ((ring_r - arrow_w) * math.cos(end), (ring_r - arrow_w) * math.sin(end))
        b2 = ((ring_r + arrow_w) * math.cos(end), (ring_r + arrow_w) * math.sin(end))
        p0 = (ring_r * math.cos(start), ring_r * math.sin(start))
        p1 = (ring_r * math.cos(end), ring_r * math.sin(end))
        arcs.append((start, end, p0, p1, (b1, b2, tip)))
    top, bottom = (56, 189, 248), (79, 70, 229)
    glyph_box = ring_r + arrow_w + 0.02
    rows = []
    for y in range(n):
        v = (y + 0.5) / n
        py = 0.5 - v
        t = min(1.0, max(0.0, (v - margin) / s))
        col = [top[i] + (bottom[i] - top[i]) * t for i in range(3)]
        row = bytearray()
        for x in range(n):
            px = (x + 0.5) / n - 0.5
            bg = _cov(_sd_round_box(px, py, half, radius), n)
            if bg == 0:
                row += b"\0\0\0\0"
                continue
            g = 0.0
            if abs(px) < glyph_box and abs(py) < glyph_box:
                ang = math.atan2(py, px) % (2 * math.pi)
                dist = math.hypot(px, py)
                d = 9.0
                for start, end, p0, p1, tri in arcs:
                    if start <= ang <= end:
                        d = min(d, abs(dist - ring_r) - ring_t / 2)
                    else:  # rounded ends
                        d = min(d, math.hypot(px - p0[0], py - p0[1]) - ring_t / 2,
                                math.hypot(px - p1[0], py - p1[1]) - ring_t / 2)
                    d = min(d, _sd_triangle((px, py), *tri))
                g = _cov(d, n)
            row += bytes((int(col[0] + (255 - col[0]) * g), int(col[1] + (255 - col[1]) * g),
                          int(col[2] + (255 - col[2]) * g), int(255 * bg)))
        rows.append(bytes(row))
    return png_bytes(n, n, rows)


def png_bytes(w, h, rows) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\0" + r for r in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


# --- the real icon: icon.png (any size, 8-bit RGB or RGBA) scaled down without PIL

def icon_source():
    for p in (HERE / "icon.png", ss.savesync_home() / "icon.png"):
        if p.exists():
            return p
    return None


def load_png(path):
    """Decode an 8-bit, non-interlaced RGB, RGBA or palette PNG. Returns (w, h, rows of RGBA bytes)."""
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, w, palette, trns = 8, [], None, None, b""
    while pos < len(data):
        n, = struct.unpack(">I", data[pos:pos + 4])
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype not in (2, 3, 6) or interlace:
                raise ValueError(f"{path}: must be an 8-bit RGB, RGBA or palette PNG without interlacing")
        elif kind == b"PLTE":
            palette = [body[i:i + 3] for i in range(0, len(body), 3)]
        elif kind == b"tRNS":
            trns = body
        elif kind == b"IDAT":
            idat.append(body)
        pos += 12 + n
    bpp = {2: 3, 3: 1, 6: 4}[ctype]
    raw = zlib.decompress(b"".join(idat))
    stride = w * bpp
    rows, prev = [], bytearray(stride)
    for y in range(h):
        off = y * (stride + 1)
        f, line = raw[off], bytearray(raw[off + 1:off + 1 + stride])
        if f == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif f == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride):
                line[i] = (line[i] + ((line[i - bpp] if i >= bpp else 0) + prev[i]) // 2) & 255
        elif f == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        if bpp == 1:   # palette index -> RGBA
            rgba = bytearray()
            for idx in line:
                rgba += palette[idx] + bytes((trns[idx] if idx < len(trns) else 255,))
            line = rgba
        elif bpp == 3:
            rgba = bytearray(w * 4)
            rgba[0::4], rgba[1::4], rgba[2::4], rgba[3::4] = line[0::3], line[1::3], line[2::3], b"\xff" * w
            line = rgba
        rows.append(bytes(line))
    return w, h, rows


def scale_rgba(w, h, rows, n):
    """Box-filter an RGBA image (rows of bytes) down to n x n."""
    xs = [(ox * w) // n for ox in range(n + 1)]
    ys = [(oy * h) // n for oy in range(n + 1)]
    # horizontal pass
    hrows = []
    for row in rows:
        out = []
        for ox in range(n):
            x0, x1 = xs[ox], max(xs[ox + 1], xs[ox] + 1)
            cnt = x1 - x0
            seg = row[x0 * 4:x1 * 4]
            out += [sum(seg[0::4]) // cnt, sum(seg[1::4]) // cnt, sum(seg[2::4]) // cnt, sum(seg[3::4]) // cnt]
        hrows.append(out)
    # vertical pass
    result = []
    for oy in range(n):
        y0, y1 = ys[oy], max(ys[oy + 1], ys[oy] + 1)
        cnt = y1 - y0
        block = hrows[y0:y1]
        result.append(bytes(v // cnt for v in map(sum, zip(*block))) if cnt > 1 else bytes(block[0]))
    return result


_BASE = {}


def icon_base(size=512):
    """The source icon scaled to `size` once; smaller sizes are made from this."""
    if size not in _BASE:
        src = icon_source()
        w, h, rows = load_png(src)
        _BASE[size] = scale_rgba(w, h, rows, size)
    return _BASE[size]


def render_icon(n: int, margin: float = 0.0, radius: float = 0.2245) -> bytes:
    """The app icon at n x n as PNG bytes: icon.png scaled, with rounded corners and a margin.

    `margin` is the transparent border as a fraction of n (macOS icons want ~0.1);
    `radius` is the corner radius as a fraction of the visible square.
    """
    if icon_source() is None:
        return render_drawn_icon(n, margin)
    inner = max(1, round(n * (1 - 2 * margin)))
    base = icon_base(512 if inner > 256 else 256)
    img = scale_rgba(len(base), len(base), base, inner) if inner != len(base) else base
    off = (n - inner) // 2
    half, r = 0.5, radius
    rows = []
    for y in range(n):
        row = bytearray(n * 4)
        sy = y - off
        if 0 <= sy < inner:
            src = img[sy]
            py = 0.5 - (sy + 0.5) / inner
            for x in range(n):
                sx = x - off
                if 0 <= sx < inner:
                    px = (sx + 0.5) / inner - 0.5
                    a = _cov(_sd_round_box(px, py, half, r), inner)
                    if a > 0:
                        i, j = x * 4, sx * 4
                        row[i:i + 3] = src[j:j + 3]
                        row[i + 3] = int(src[j + 3] * a)
        rows.append(bytes(row))
    return png_bytes(n, n, rows)


def icns_bytes() -> bytes:
    # macOS icons leave a margin around the rounded square
    entries = [(b"icp4", 16), (b"icp5", 32), (b"ic07", 128), (b"ic08", 256), (b"ic09", 512)]
    body = b"".join(kind + struct.pack(">I", 8 + len(png)) + png
                    for kind, png in ((k, render_icon(n, 0.1)) for k, n in entries))
    return b"icns" + struct.pack(">I", 8 + len(body)) + body


def ico_bytes() -> bytes:
    sizes = [16, 24, 32, 48, 256]
    pngs = [render_icon(n, 0.0, 0.12) for n in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    dirs = b""
    for n, png in zip(sizes, pngs):
        dirs += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    return header + dirs + b"".join(pngs)


# --- the pointing glove (glove.png): shown next to the selected row and on hovered buttons.
# (A version rotated to point up is also written out, for anyone who wants it as a mouse pointer.)

def glove_source():
    for p in (HERE / "glove.png", ss.savesync_home() / "glove.png"):
        if p.exists():
            return p
    return None


def crop_rows(rows):
    """Drop fully transparent rows and columns around an RGBA image."""
    w = len(rows[0]) // 4
    opaque = [(x, y) for y, r in enumerate(rows) for x in range(w) if r[x * 4 + 3]]
    if not opaque:
        return rows
    x0, x1 = min(x for x, _ in opaque), max(x for x, _ in opaque) + 1
    y0, y1 = min(y for _, y in opaque), max(y for _, y in opaque) + 1
    return [bytes(r[x0 * 4:x1 * 4]) for r in rows[y0:y1]]


def rotate_ccw(rows):
    """Turn an RGBA image a quarter turn counter-clockwise (right-pointing -> up-pointing)."""
    w = len(rows[0]) // 4
    return [b"".join(rows[y][x * 4:x * 4 + 4] for y in range(len(rows))) for x in range(w - 1, -1, -1)]


def scale_up(rows, k):
    return [b"".join(r[i:i + 4] * k for i in range(0, len(r), 4)) for r in rows for _ in range(k)]


def glove_images():
    """(selector rows, pointer rows, pointer hotspot). Pointer hotspot is the fingertip."""
    src = glove_source()
    if src is None:
        return None, None, (0, 0)
    w, h, rows = load_png(src)
    selector = crop_rows(rows)
    pointer = rotate_ccw(selector)
    pw = len(pointer[0]) // 4
    tip = [x for x in range(pw) if pointer[0][x * 4 + 3]]        # opaque pixels on the top row
    hotspot = ((tip[0] + tip[-1]) // 2 if tip else pw // 2, 0)
    return selector, pointer, hotspot


# --- pixel-art card icons: a 90s console pad and a CRT monitor, drawn as text

SPRITE_COLORS = {
    "o": (0x3C, 0x3C, 0x4C), "g": (0xC4, 0xC6, 0xD2), "G": (0x8E, 0x90, 0xA2), "k": (0x24, 0x24, 0x30),
    "t": (0x40, 0xC8, 0x80), "r": (0xF0, 0x50, 0x50), "b": (0x58, 0x88, 0xF8), "p": (0xF0, 0x70, 0xC8),
    "e": (0xDC, 0xD2, 0xB4), "E": (0xA8, 0x9E, 0x80), "s": (0x10, 0x18, 0x34), "S": (0x30, 0x54, 0xC8),
    "L": (0x58, 0x84, 0xF0), "w": (0xD8, 0xE8, 0xFF), "n": (0x60, 0xF0, 0x60),
}

# PlayStation-style pad: grey body, d-pad left, four coloured buttons right, two grips.
SPRITE_PAD = [
    "....oooooo..........oooooo....",
    "...oggggggo........oggggggo...",
    "..ogggggggoooooooooogggggggo..",
    ".oggggggggggggggggggggggggggo.",
    ".ogggkkggggggggggggggttgggggo.",
    ".ogggkkgggggGGgGGggggttgggggo.",
    ".ogkkkkkkggggggggggppggggrrgo.",
    ".ogkkkkkkggggggggggppggggrrgo.",
    ".ogggkkggggggggggggggbbgggggo.",
    ".ogggkkggggggggggggggbbgggggo.",
    ".oggggggggggooooooggggggggggo.",
    ".ogggggggggo......ogggggggggo.",
    ".ogggggggggo......ogggggggggo.",
    "..oggggggggo......oggggggggo..",
    "...ooooooo..........ooooooo...",
]

# Beige CRT monitor with scanlines, a power light and a stand.
SPRITE_CRT = [
    "..oooooooooooooooooo..",
    ".oeeeeeeeeeeeeeeeeeeo.",
    ".oeooooooooooooooooeo.",
    ".oeoSSwSSSSSSSSSSSoeo.",
    ".oeoSwLLLLLLLLLLLSoeo.",
    ".oeoSSSSSSSSSSSSSSoeo.",
    ".oeoSLLLLLLLLLLLLSoeo.",
    ".oeoSSSSSSSSSSSSSSoeo.",
    ".oeoSLLLLLLLLLLLLSoeo.",
    ".oeossssssssssssssoeo.",
    ".oeooooooooooooooooeo.",
    ".oeeeeeeeeeeeeeeeneeo.",
    ".oEEEEEEEEEEEEEEEEEEo.",
    "..oooooooooooooooooo..",
    ".......oEEEEEEEo......",
    ".....oooooooooooo.....",
]


def sprite_png(sprite, scale=2) -> bytes:
    """A PNG of a text sprite; '.' is transparent, other letters index SPRITE_COLORS."""
    w = max(len(r) for r in sprite)
    rows = []
    for line in sprite:
        row = bytearray()
        for ch in line.ljust(w, "."):
            row += bytes(SPRITE_COLORS[ch]) + b"\xff" if ch != "." else b"\0\0\0\0"
        rows.append(bytes(row))
    rows = scale_up(rows, scale)
    return png_bytes(w * scale, len(rows), rows)


def cur_bytes(rows, hotspot=(0, 0)) -> bytes:
    """A Windows .cur file (32-bit BGRA, one image) from RGBA rows."""
    h, w = len(rows), len(rows[0]) // 4
    pixels = b""
    for row in reversed(rows):                      # DIBs are bottom-up
        pixels += b"".join(bytes((row[i + 2], row[i + 1], row[i], row[i + 3])) for i in range(0, len(row), 4))
    mask_stride = ((w + 31) // 32) * 4
    mask = b""
    for row in reversed(rows):
        bits = 0
        for x in range(w):
            if row[x * 4 + 3] == 0:
                bits |= 1 << (mask_stride * 8 - 1 - x)
        mask += bits.to_bytes(mask_stride, "big")
    dib = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, len(pixels) + len(mask), 0, 0, 0, 0)
    img = dib + pixels + mask
    header = struct.pack("<HHH", 0, 2, 1)
    entry = struct.pack("<BBBBHHII", w % 256, h % 256, 0, 0, hotspot[0], hotspot[1], len(img), 22)
    return header + entry + img


def write_glove_files(home: Path):
    """The glove as a row selector (PNG) and as a mouse pointer (PNG for macOS, .cur for Windows)."""
    selector, pointer, hotspot = glove_images()
    if selector is None:
        return
    (home / "glove-selector.png").write_bytes(png_bytes(len(selector[0]) // 4, len(selector), selector))
    (home / "glove-pointer.png").write_bytes(png_bytes(len(pointer[0]) // 4, len(pointer), pointer))
    big = scale_up(pointer, 2) if len(pointer) < 24 else pointer   # Windows wants roughly 32px
    k = 2 if len(pointer) < 24 else 1
    (home / "glove-pointer.cur").write_bytes(cur_bytes(big, (hotspot[0] * k, hotspot[1] * k)))


# =========================================================================== sounds
# Little retro menu sounds, made here from sine and square waves (no sound files shipped):
# a quick two-step blip when the pointer moves onto a button or row, and a bright rising
# chime when a button is clicked.

SOUND_RATE = 22050
SOUND_VERSION = 1


def _tone(freq, ms, volume=0.5, square=0.35, attack_ms=2, decay=6.0, vibrato=0.0):
    """One note: mostly sine with some square for a chiptune edge, fading out."""
    n = int(SOUND_RATE * ms / 1000)
    attack = max(1, int(SOUND_RATE * attack_ms / 1000))
    out = []
    phase = 0.0
    for i in range(n):
        t = i / SOUND_RATE
        f = freq * (1 + vibrato * math.sin(2 * math.pi * 7 * t))
        phase += 2 * math.pi * f / SOUND_RATE
        wave = (1 - square) * math.sin(phase) + square * (1.0 if math.sin(phase) >= 0 else -1.0)
        env = min(1.0, i / attack) * math.exp(-decay * i / n)
        out.append(volume * env * wave)
    return out


def _mix(parts):
    """parts: [(start_ms, samples)] -> one track."""
    end = max(int(SOUND_RATE * s / 1000) + len(x) for s, x in parts)
    track = [0.0] * end
    for start, samples in parts:
        o = int(SOUND_RATE * start / 1000)
        for i, v in enumerate(samples):
            track[o + i] += v
    return track


def _wav(samples) -> bytes:
    import wave
    peak = max(1e-9, max(abs(v) for v in samples))
    scale = min(1.0, 0.9 / peak)
    frames = b"".join(struct.pack("<h", int(max(-1, min(1, v * scale)) * 32767)) for v in samples)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SOUND_RATE)
        w.writeframes(frames)
    return buf.getvalue()


def sound_cursor() -> bytes:
    """'bwoop bwoop': two short falling blips."""
    return _wav(_mix([(0, _tone(1480, 38, 0.45, decay=4)), (42, _tone(1175, 46, 0.4, decay=5))]))


def sound_confirm() -> bytes:
    """'bada-bing': two quick rising notes and a ringing high one."""
    return _wav(_mix([
        (0, _tone(988, 55, 0.4, decay=3)),            # B5
        (55, _tone(1319, 55, 0.4, decay=3)),          # E6
        (110, _tone(1976, 320, 0.45, decay=5, vibrato=0.004)),   # B6, rings out
        (110, _tone(2637, 260, 0.15, square=0.1, decay=6)),      # sparkle on top
    ]))


SOUNDS = {"cursor": sound_cursor, "confirm": sound_confirm}


class Sounds:
    """Plays the menu sounds without blocking; can be switched off (kept in app.json)."""

    def __init__(self, home: Path):
        self.home = home
        self.dir = home / "sounds"
        self.paths = {}
        self.last = 0.0
        try:
            self.on = bool(json.loads((home / "app.json").read_text("utf-8")).get("sounds", True))
        except (OSError, ValueError):
            self.on = True
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            for name, make in SOUNDS.items():
                own = next((self.dir / f"{name}{ext}" for ext in (".wav", ".mp3")
                            if (self.dir / f"{name}{ext}").is_file()), None)   # your own sound
                p = self.dir / f"{name}-v{SOUND_VERSION}.wav"
                if not p.exists():
                    p.write_bytes(make())
                self.paths[name] = own or p
            readme = self.dir / "README.txt"
            if not readme.exists():
                readme.write_text("savesync's menu sounds.\n\nTo use your own, put a WAV file here named\n"
                                  "  cursor.wav   (moving onto a button or row)\n"
                                  "  confirm.wav  (clicking a button)\n"
                                  "(.mp3 works too.)\n"
                                  "and reopen the savesync app. Delete it to go back to the built-in sound.\n",
                                  "utf-8")
        except OSError:
            self.paths = {}
        self.player = None
        if not IS_WIN and not IS_MAC:
            self.player = shutil.which("paplay") or shutil.which("aplay")
        # macOS: play through AudioToolbox's system sounds (a few ms, no process). afplay
        # is the fallback, but it adds most of a second before each sound and piles up.
        self.mac_ids = {}
        if IS_MAC:
            try:
                self._mac_setup()
            except (OSError, AttributeError, ValueError):
                self.mac_ids = {}

    def _mac_setup(self):
        import ctypes
        at = ctypes.CDLL("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                                               ctypes.c_long, ctypes.c_bool]
        at.AudioServicesCreateSystemSoundID.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        at.AudioServicesPlaySystemSound.argtypes = [ctypes.c_uint32]
        for name, path in self.paths.items():       # the user's own sound, if any, is already in paths
            b = os.fsencode(str(path))
            url = cf.CFURLCreateFromFileSystemRepresentation(None, b, len(b), False)
            sid = ctypes.c_uint32()
            if url and at.AudioServicesCreateSystemSoundID(url, ctypes.byref(sid)) == 0:
                self.mac_ids[name] = sid.value
        self._mac_play = at.AudioServicesPlaySystemSound

    def set_on(self, on: bool):
        self.on = on
        p = self.home / "app.json"
        try:
            data = json.loads(p.read_text("utf-8")) if p.exists() else {}
        except (OSError, ValueError):
            data = {}
        data["sounds"] = on
        try:
            p.write_text(json.dumps(data), "utf-8")
        except OSError:
            pass

    def play(self, name):
        path = self.paths.get(name)
        if not self.on or path is None:
            return
        now = time.time()
        if name == "cursor" and now - self.last < 0.06:   # sweeping over many buttons: don't machine-gun
            return
        self.last = now
        try:
            if IS_WIN and path.suffix.lower() == ".mp3":
                self._play_mci(name, path)
            elif IS_WIN:
                import winsound
                winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            elif IS_MAC and name in self.mac_ids:
                self._mac_play(self.mac_ids[name])
            elif IS_MAC:
                subprocess.Popen(["afplay", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif self.player:
                subprocess.Popen([self.player, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, RuntimeError):
            pass


    def _play_mci(self, name, path):
        """MP3 on Windows, through the Media Control Interface (no extra installs)."""
        import ctypes
        mci = ctypes.windll.winmm.mciSendStringW
        alias = f"savesync_{name}"
        opened = getattr(self, "_opened", set())
        if alias not in opened:
            if mci(f'open "{path}" type mpegvideo alias {alias}', None, 0, None) != 0:
                return
            self._opened = opened | {alias}
        mci(f"play {alias} from 0", None, 0, None)


SOUND = None   # set by App; Button and GloveList play through it


def play_sound(name):
    if SOUND is not None:
        SOUND.play(name)


# =========================================================================== shortcuts

def mac_app_path() -> Path:
    base = Path("/Applications") if os.access("/Applications", os.W_OK) else Path.home() / "Applications"
    return base / f"{APP_NAME}.app"


def windows_shortcut_paths():
    """Desktop and Start menu shortcut paths (asks Windows, so a OneDrive Desktop works)."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "[Environment]::GetFolderPath('Desktop'); [Environment]::GetFolderPath('Programs')"],
        capture_output=True, text=True, timeout=60).stdout.split("\n")
    folders = [Path(line.strip()) for line in out if line.strip()]
    return [f / f"{APP_NAME}.lnk" for f in folders]


def linux_desktop_path() -> Path:
    return Path.home() / ".local" / "share" / "applications" / f"{APP_NAME}.desktop"


def install_shortcut(home: Path):
    """Create the app icon. Returns the paths created."""
    script = ss.install_script_copy(home).with_name("savesync_app.py")
    src = icon_source()
    if src and src != home / "icon.png":
        shutil.copy2(src, home / "icon.png")
    (home / "savesync-icon.png").write_bytes(render_icon(256, 0.0, 0.2))   # for the window itself
    (home / "savesync-dock.png").write_bytes(render_icon(256, 0.1))        # Dock tile: same margin as other apps
    src = glove_source()
    if src and src != home / "glove.png":
        shutil.copy2(src, home / "glove.png")
    write_glove_files(home)
    created = []
    if IS_MAC:
        app = mac_app_path()
        if app.exists():
            shutil.rmtree(app)
        (app / "Contents" / "MacOS").mkdir(parents=True)
        (app / "Contents" / "Resources").mkdir()
        with open(app / "Contents" / "Info.plist", "wb") as f:
            plistlib.dump({
                "CFBundleName": APP_NAME, "CFBundleDisplayName": APP_NAME,
                "CFBundleIdentifier": "com.savesync.app", "CFBundleExecutable": APP_NAME,
                "CFBundleIconFile": APP_NAME, "CFBundlePackageType": "APPL",
                "CFBundleShortVersionString": str(ss.VERSION), "CFBundleVersion": str(ss.VERSION),
                "LSMinimumSystemVersion": "10.13", "NSHighResolutionCapable": True,
            }, f)
        launcher = app / "Contents" / "MacOS" / APP_NAME
        launcher.write_text("#!/bin/sh\n"
                            f"export SAVESYNC_HOME={shlex.quote(str(home))}\n"
                            f"exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n", "utf-8")
        launcher.chmod(0o755)
        (app / "Contents" / "Resources" / f"{APP_NAME}.icns").write_bytes(icns_bytes())
        lsregister = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
                      "LaunchServices.framework/Support/lsregister")
        if os.path.exists(lsregister):
            subprocess.run([lsregister, "-f", str(app)], capture_output=True)
        created.append(app)
    elif IS_WIN:
        ico = home / f"{APP_NAME}.ico"
        ico.write_bytes(ico_bytes())
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            pythonw = Path(sys.executable)
        for lnk in windows_shortcut_paths():
            ps = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut({lnk}); "
                  "$s.TargetPath = {target}; $s.Arguments = {args}; $s.WorkingDirectory = {cwd}; "
                  "$s.IconLocation = {icon}; $s.Description = 'Sync game saves between your devices'; "
                  "$s.Save()").format(
                lnk=_ps_str(lnk), target=_ps_str(pythonw),
                args=_ps_str(f'"{script}" --home "{home}"'), cwd=_ps_str(home), icon=_ps_str(f"{ico},0"))
            encoded = base64.b64encode(ps.encode("utf-16-le")).decode()
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                               capture_output=True, text=True, timeout=60)
            if r.returncode != 0 or not lnk.exists():
                raise ss.SyncError(f"Couldn't create {lnk}: {r.stderr.strip()}")
            created.append(lnk)
    else:
        icon = home / "savesync-icon.png"
        desktop = linux_desktop_path()
        desktop.parent.mkdir(parents=True, exist_ok=True)
        desktop.write_text("[Desktop Entry]\nType=Application\nName=savesync\n"
                           "Comment=Sync game saves between your devices\n"
                           f"Exec=env SAVESYNC_HOME={shlex.quote(str(home))} "
                           f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}\n"
                           f"Icon={icon}\nTerminal=false\nCategories=Utility;Game;\n", "utf-8")
        created.append(desktop)
    return created


def _ps_str(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def uninstall_shortcut():
    removed = []
    if IS_MAC:
        app = mac_app_path()
        if app.exists():
            shutil.rmtree(app)
            removed.append(app)
    elif IS_WIN:
        for lnk in windows_shortcut_paths():
            if lnk.exists():
                lnk.unlink()
                removed.append(lnk)
    else:
        if linux_desktop_path().exists():
            linux_desktop_path().unlink()
            removed.append(linux_desktop_path())
    return removed


# =========================================================================== window
# Styled after a certain 1997 RPG's menus: dark-blue-to-black gradient windows
# with a light double border, white text with a drop shadow, and a white glove
# that points at whatever is selected. The mouse pointer stays the normal one. Everything is
# drawn with explicit colours so it looks the same on Mac, Windows and Linux.

PAL = {
    "page": "#000008",                                  # behind the windows
    "win_top": "#2424A0", "win_bottom": "#04041C",      # window gradient
    "win_mid": "#14145E",                               # solid stand-in for widgets that can't gradient
    "border_out": "#E4E4EC", "border_in": "#6A6A80",    # the double border
    "text": "#FFFFFF", "muted": "#B4B4CC", "shadow": "#000000",
    "accent": "#8FE3FF",                                # light blue, like menu values
    "ok": "#9BF78F", "warn": "#FFE066", "bad": "#FF6B6B",
    "btn_top": "#3C3CB8", "btn_bottom": "#0C0C48",      # buttons are little windows
    "btn_hover_top": "#5A5AE0", "btn_hover_bottom": "#1C1C78",
    "danger_top": "#B02828", "danger_bottom": "#3A0808",
    "primary_top": "#5A5AE8", "primary_bottom": "#1C1CA8",   # the lit-up button
    "field": "#08082C", "select": "#3030B0",            # list / text boxes, selected row
    "heading_bg": "#1C1C70", "heading_fg": "#D8D8F4",
    "log_bg": "#000000", "log_fg": "#FFFFFF", "log_dim": "#8C8CAC",
    # names the dialogs use
    "card": "#14145E", "cyan": "#8FE3FF", "mint": "#9BF78F", "coral": "#FF6B6B", "cream": "#FFF3C4",
}


def multi_blend(stops, t):
    t = min(1.0, max(0.0, t)) * (len(stops) - 1)
    i = min(int(t), len(stops) - 2)
    return blend(stops[i], stops[i + 1], t - i)


def blend(a, b, t):
    a, b = [int(a[i:i + 2], 16) for i in (1, 3, 5)], [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def round_rect(canvas, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


def gradient_box(canvas, x1, y1, x2, y2, r, stops, vertical=True, tag="grad"):
    """A rounded rectangle filled with a gradient, drawn as 1px lines."""
    if vertical:
        for y in range(int(y1), int(y2)):
            inset = 0
            if y < y1 + r:
                d = y1 + r - y
                inset = r - math.sqrt(max(0, r * r - d * d))
            elif y > y2 - r:
                d = y - (y2 - r)
                inset = r - math.sqrt(max(0, r * r - d * d))
            canvas.create_line(x1 + inset, y, x2 - inset, y, fill=multi_blend(stops, (y - y1) / max(1, y2 - y1)), tags=tag)
    else:
        for x in range(int(x1), int(x2)):
            inset = 0
            if x < x1 + r:
                d = x1 + r - x
                inset = r - math.sqrt(max(0, r * r - d * d))
            elif x > x2 - r:
                d = x - (x2 - r)
                inset = r - math.sqrt(max(0, r * r - d * d))
            canvas.create_line(x, y1 + inset, x, y2 - inset, fill=multi_blend(stops, (x - x1) / max(1, x2 - x1)), tags=tag)


def shadow_text(canvas, x, y, text, font, fill=PAL["text"], anchor="w", tags=()):
    """White text with the black drop shadow the menus use. Returns (shadow item, text item)."""
    s = canvas.create_text(x + 2, y + 2, text=text, fill=PAL["shadow"], font=font, anchor=anchor, tags=tags)
    t = canvas.create_text(x, y, text=text, fill=fill, font=font, anchor=anchor, tags=tags)
    return s, t


class Button:
    """A small gradient window with a border; the glove appears on hover."""

    KINDS = {  # (gradient stops, hover stops, text colour, border, horizontal gradient?)
        "primary": ([PAL["primary_top"], PAL["primary_bottom"]], ["#7878FF", "#2C2CC8"], PAL["text"], "#FFFFFF", False),
        "secondary": ([PAL["btn_top"], PAL["btn_bottom"]], [PAL["btn_hover_top"], PAL["btn_hover_bottom"]],
                      PAL["text"], PAL["border_out"], False),
        "danger": ([PAL["danger_top"], PAL["danger_bottom"]], ["#D83C3C", "#5A1010"], PAL["text"], "#FFB4B4", False),
        "ghost": ([PAL["btn_top"], PAL["btn_bottom"]], [PAL["btn_hover_top"], PAL["btn_hover_bottom"]],
                  PAL["accent"], PAL["border_in"], False),
        "header": ([PAL["btn_top"], PAL["btn_bottom"]], [PAL["btn_hover_top"], PAL["btn_hover_bottom"]],
                   PAL["text"], "#FFFFFF", False),
    }

    def __init__(self, parent, text, command, kind="secondary", font=None, bg=None, small=False, glove=None):
        import tkinter as tk
        self.command = command
        self.font = font
        self.kind = kind
        self.stops, self.hover_stops, self.fg, self.border, self.horizontal = self.KINDS[kind]
        self.h = 26 if small else 32
        self.pad = 10 if small else 14
        self.glove = glove
        self.canvas = tk.Canvas(parent, height=self.h, highlightthickness=0, borderwidth=0,
                                bg=bg or parent.cget("bg"))
        self.text = text
        self.hovering = False
        self._draw()
        self.canvas.bind("<Enter>", lambda e: self._hover(True))
        self.canvas.bind("<Leave>", lambda e: self._hover(False))
        self.canvas.bind("<Button-1>", lambda e: self._click())

    def _click(self):
        play_sound("confirm")
        if self.command:
            self.command()

    def _draw(self):
        from tkinter import font as tkfont
        f = self.font or tkfont.nametofont("TkDefaultFont")
        gw = (self.glove.width() + 6) if self.glove is not None else 0
        w = f.measure(self.text) + 2 * self.pad + gw
        self.w = w
        self.canvas.configure(width=w)
        self.canvas.delete("all")
        r = 7
        gradient_box(self.canvas, 1, 1, w - 1, self.h - 1, r, self.hover_stops if self.hovering else self.stops,
                     vertical=not self.horizontal)
        round_rect(self.canvas, 1, 1, w - 1, self.h - 1, r, fill="", outline=self.border, width=1)
        round_rect(self.canvas, 3, 3, w - 3, self.h - 3, r - 2, fill="", outline=PAL["border_in"], width=1)
        cx = self.pad + gw + (w - 2 * self.pad - gw) / 2
        if self.fg == PAL["text"]:
            shadow_text(self.canvas, cx, self.h / 2, self.text, f, anchor="center")
        else:
            self.canvas.create_text(cx, self.h / 2, text=self.text, fill=self.fg, font=f, anchor="center")
        if self.glove is not None and self.hovering:
            self.canvas.create_image(self.pad - 6, self.h / 2, image=self.glove, anchor="w")

    def _hover(self, on):
        if on and not self.hovering:
            play_sound("cursor")
        self.hovering = on
        self._draw()

    def set_text(self, text):
        self.text = text
        self._draw()

    def pack(self, **kw):
        self.canvas.pack(**kw)
        return self

    def destroy(self):
        self.canvas.destroy()


class GloveList:
    """A list where the glove points at the selected row (a one-column Treeview)."""

    def __init__(self, app, parent, height, columns=None):
        ttk = app.ttk
        self.app = app
        self.frame = app.bordered(parent)
        self.frame.pack_target.pack(fill="x", pady=(8, 0))   # the outer border frame, not the content
        cols = [c[0] for c in columns] if columns else ["text"]
        self.tree = ttk.Treeview(self.frame, columns=cols, show="tree headings" if columns else "tree",
                                 height=height, selectmode="browse")
        gw = app.glove.width() + 12 if app.glove is not None else 0
        self.tree.column("#0", width=gw, minwidth=gw, stretch=False, anchor="center")
        if app.glove is not None:
            self.tree.configure(style="Glove.Treeview")
        if columns:
            self.tree.heading("#0", text="")
            for key, title, width in columns:
                self.tree.heading(key, text=title, anchor="w")
                self.tree.column(key, width=width, minwidth=50, anchor="w", stretch=key in ("folder", "games", "text", "details"))
        else:
            self.tree.column("text", anchor="w", stretch=True)
        self.tree.tag_configure("muted", foreground=PAL["muted"])
        self.tree.tag_configure("bad", foreground=PAL["bad"])
        self.tree.pack(side="left", fill="x", expand=True)
        sb = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<<TreeviewSelect>>", self._changed)
        self.on_select = None

    def _changed(self, event=None):
        sel = self.tree.selection()
        if sel != getattr(self, "_last_sel", None):
            if getattr(self, "_last_sel", None) is not None:
                play_sound("cursor")
            self._last_sel = sel
        self.point()
        if self.on_select:
            self.on_select()

    def point(self):
        """Put the glove next to the selected row."""
        sel = self.tree.selection()
        for iid in self.tree.get_children():
            self.tree.item(iid, image=self.app.glove if (iid in sel and self.app.glove is not None) else "")

    # Listbox-like helpers for the dialogs
    def clear(self):
        self.tree.delete(*self.tree.get_children())

    def add(self, text, iid=None, tags=(), values=None):
        return self.tree.insert("", "end", iid=iid, text=text, values=values or (), tags=tags)

    def select(self, index):
        items = self.tree.get_children()
        if items:
            self.tree.selection_set(items[min(index, len(items) - 1)])   # fires <<TreeviewSelect>>

    def current(self):
        items = list(self.tree.get_children())
        sel = self.tree.selection()
        return items.index(sel[0]) if sel and sel[0] in items else None


class QueueLogHandler(logging.Handler):
    def __init__(self, q):
        super().__init__()
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))

    def emit(self, record):
        self.q.put(("log", self.format(record)))


class App:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import font, ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        self.home = ss.savesync_home()
        self.q = queue.Queue()
        self.found = []          # devices seen on the network
        self.running = None
        self.revived = False     # tried restarting the background sync once this session
        self.windows = []        # (frame, top colour, bottom colour) to paint with gradients
        root.title("savesync")
        root.configure(bg=PAL["page"])
        root.geometry("920x800")

        self._icon = None
        for name in ("savesync-icon.png",):
            p = self.home / name
            if p.exists():
                try:
                    self._icon = tk.PhotoImage(file=str(p))
                except tk.TclError:
                    self._icon = None
        dock = self.home / "savesync-dock.png"
        try:
            self._dock = tk.PhotoImage(file=str(dock)) if dock.exists() else self._icon
            if self._dock is not None:
                root.iconphoto(True, self._dock)
        except tk.TclError:
            pass

        global SOUND
        SOUND = Sounds(self.home)

        # the glove: next to the selected row, and on the button under the mouse
        selector = self.home / "glove-selector.png"
        if not selector.exists():
            try:
                write_glove_files(self.home)
            except (OSError, ValueError):
                pass
        self.glove = None
        self._sprites = {}
        if selector.exists():
            try:
                self.glove = tk.PhotoImage(file=str(selector))
            except tk.TclError:
                self.glove = None

        base = font.nametofont("TkDefaultFont")
        if IS_WIN and base.cget("size") < 10:
            base.configure(size=10)
        size = base.cget("size")
        self.f_title = base.copy()
        self.f_title.configure(size=size + 10, weight="bold")
        self.f_h2 = base.copy()
        self.f_h2.configure(size=size + 2, weight="bold")
        self.f_bold = base.copy()
        self.f_bold.configure(weight="bold")
        self.f_small = base.copy()
        self.f_small.configure(size=max(8, size - 1))
        self.f_mono = font.nametofont("TkFixedFont").copy()
        self.f_mono.configure(size=size)
        self.f_code = font.nametofont("TkFixedFont").copy()
        self.f_code.configure(size=size + 1, weight="bold")

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Treeview", background=PAL["field"], fieldbackground=PAL["field"],
                        foreground=PAL["text"], rowheight=26, borderwidth=0, relief="flat")
        style.configure("Glove.Treeview", rowheight=max(26, (self.glove.height() + 6) if self.glove else 26))
        style.configure("Treeview.Heading", background=PAL["heading_bg"], foreground=PAL["heading_fg"],
                        relief="flat", font=self.f_small, padding=(6, 4))
        style.map("Treeview", background=[("selected", PAL["select"])], foreground=[("selected", PAL["text"])])
        style.map("Treeview.Heading", background=[("active", PAL["heading_bg"])])
        style.configure("Vertical.TScrollbar", background=PAL["win_mid"], troughcolor=PAL["field"],
                        bordercolor=PAL["field"], arrowcolor=PAL["muted"], lightcolor=PAL["win_mid"],
                        darkcolor=PAL["win_mid"])
        style.configure("TEntry", fieldbackground=PAL["field"], foreground=PAL["text"], insertcolor=PAL["text"],
                        bordercolor=PAL["border_in"], lightcolor=PAL["border_in"], darkcolor=PAL["border_in"],
                        padding=6)

        ss.log.setLevel(logging.INFO)
        ss.log.addHandler(QueueLogHandler(self.q))

        self.body = tk.Frame(root, bg=PAL["page"])
        self.body.pack(fill="both", expand=True)
        root.after(100, self._pump)
        self.show()

    # ------------------------------------------------------------- plumbing

    def bg(self, fn, done=None, fail=None):
        """Run fn in a worker thread; call done(result) or fail(error) back on the UI thread."""
        def worker():
            try:
                self.q.put(("done", done, fn()))
            except Exception as e:  # report every failure in the window
                self.q.put(("fail", fail, e))
        threading.Thread(target=worker, daemon=True).start()

    def _pump(self):
        try:
            while True:
                kind, a, b = (self.q.get_nowait() + (None,))[:3]
                if kind == "log":
                    self.log_line(a)
                elif kind == "done" and a:
                    a(b)
                elif kind == "fail":
                    if a:
                        a(b)
                    else:
                        self.log_line(f"Error: {b}")
                        self.error(str(b))
        except queue.Empty:
            pass
        self.root.after(100, self._pump)

    def error(self, message):
        from tkinter import messagebox
        messagebox.showerror("savesync", message, parent=self.root)

    def cli(self, fn, **kwargs):
        """Run one of savesync's commands, showing what it prints in the activity box."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fn(argparse.Namespace(**kwargs), self.home)
        for line in out.getvalue().splitlines():
            if line.strip():
                self.q.put(("log", line.strip()))

    def config(self):
        return ss.Config(self.home)

    def clear(self):
        for w in self.body.winfo_children():
            w.destroy()
        self.windows = []

    def show(self):
        self.clear()
        if (self.home / "config.json").exists():
            self.build_main()
        else:
            self.build_setup()

    # ------------------------------------------------------------- pieces

    def header(self, parent, title, subtitle):
        """The top band: blue gradient with the icon, a title and a status line. Returns (canvas, status item)."""
        tk = self.tk
        c = tk.Canvas(parent, height=104, highlightthickness=0, borderwidth=0, bg=PAL["page"])
        c.pack(fill="x")

        def paint(event=None):
            c.delete("grad")
            w = c.winfo_width() or 900
            gradient_box(c, 0, 0, w, 100, 0, [PAL["win_top"], PAL["win_bottom"]], vertical=True)
            c.create_line(0, 100, w, 100, fill=PAL["border_out"], width=2, tags="grad")
            c.create_line(0, 102, w, 102, fill=PAL["border_in"], width=1, tags="grad")
            c.tag_lower("grad")
        c.bind("<Configure>", paint)
        paint()
        x = 24
        if self._icon is not None:
            self._icon_small = self._icon.subsample(max(1, self._icon.width() // 56))
            c.create_image(x, 50, image=self._icon_small, anchor="w")
            x += 72
        shadow_text(c, x, 38, title, self.f_title)
        _, status = shadow_text(c, x, 70, subtitle, self.f_bold)
        return c, status

    def bordered(self, parent, bg=None):
        """A frame with the light-outside, dark-inside double border."""
        tk = self.tk
        outer = tk.Frame(parent, bg=PAL["border_out"], padx=2, pady=2)
        inner = tk.Frame(outer, bg=PAL["border_in"], padx=1, pady=1)
        inner.pack(fill="both", expand=True)
        content = tk.Frame(inner, bg=bg or PAL["win_mid"])
        content.pack(fill="both", expand=True)
        content.pack_target = outer
        return content

    def card(self, parent, title, accent=None, expand=False, icon=None):
        """A menu window: double border, gradient inside. Returns (content frame, button row)."""
        tk = self.tk
        content = self.bordered(parent)
        content.pack_target.pack(fill="both" if expand else "x", expand=expand, pady=(0, 10))
        content.configure(padx=12, pady=8)
        tk.Label(content, text=title, image=icon, compound="left" if icon else "none", padx=0,
                 bg=PAL["win_mid"], fg=PAL["text"], font=self.f_h2, anchor="w").pack(fill="x")
        row = tk.Frame(content, bg=PAL["win_mid"])
        row.pack(side="bottom", fill="x", pady=(8, 0))   # packed first, so it's never pushed off
        self.windows.append(content)
        return content, row

    def paint_windows(self):
        """Give each window its top-to-bottom gradient by tinting every flat widget inside it."""
        self.root.update_idletasks()
        for win in list(self.windows):
            if not win.winfo_exists():
                self.windows.remove(win)
                continue
            top, height = win.winfo_rooty(), max(1, win.winfo_height())
            stack = [win]
            while stack:
                w = stack.pop()
                cls = w.winfo_class()
                if cls in ("Frame", "Label", "Canvas"):
                    mid = w.winfo_rooty() - top + w.winfo_height() / 2
                    color = blend(PAL["win_top"], PAL["win_bottom"], mid / height)
                    try:
                        w.configure(bg=color)
                    except self.tk.TclError:
                        pass
                    if cls == "Frame":
                        stack.extend(w.winfo_children())

    def sprite(self, name, fallback, scale=2):
        """A card icon: the pixel-art PNG `name` next to the scripts (or in ~/.savesync),
        or the drawn `fallback` sprite if it's missing. Kept alive on the app, as Tk needs."""
        if name not in self._sprites:
            img = None
            for p in (HERE / name, ss.savesync_home() / name):
                if p.exists():
                    try:
                        img = self.tk.PhotoImage(file=str(p))
                        break
                    except self.tk.TclError:
                        pass
            if img is None:
                img = self.tk.PhotoImage(data=base64.b64encode(sprite_png(fallback, scale)))
            self._sprites[name] = img
        return self._sprites[name]

    def btn(self, parent, text, cmd, kind="secondary", font=None, small=False):
        return Button(parent, text, cmd, kind, font, small=small, glove=self.glove)

    def note(self, parent, text, fg=None):
        tk = self.tk
        lbl = tk.Label(parent, text=text, bg=PAL["win_mid"], fg=fg or PAL["muted"], justify="left",
                       anchor="w", wraplength=800)
        lbl.pack(fill="x", pady=(4, 0))
        return lbl

    # ------------------------------------------------------------- first run

    def build_setup(self):
        tk, ttk = self.tk, self.ttk
        self.header(self.body, "Welcome to savesync", "Your game saves, the same on every device in the house.")
        page = tk.Frame(self.body, bg=PAL["page"], padx=24, pady=20)
        page.pack(fill="both", expand=True)
        inner, row = self.card(page, "Set up this computer")
        self.note(inner, "Give this computer a name. Then paste the pairing code from a device you've "
                         "already set up, or leave it empty to start a new group and get a code.", PAL["text"])
        form = tk.Frame(inner, bg=PAL["win_mid"])
        form.pack(fill="x", pady=(12, 4))
        tk.Label(form, text="This computer's name", bg=PAL["win_mid"], fg=PAL["text"]).grid(row=0, column=0, sticky="w", pady=6)
        name = tk.StringVar(value=ss.default_device_name())
        ttk.Entry(form, textvariable=name, width=34).grid(row=0, column=1, sticky="w", padx=12)
        tk.Label(form, text="Pairing code", bg=PAL["win_mid"], fg=PAL["text"]).grid(row=1, column=0, sticky="w", pady=6)
        code = tk.StringVar()
        ttk.Entry(form, textvariable=code, width=34, font=self.f_code).grid(row=1, column=1, sticky="w", padx=12)
        tk.Label(form, text="looks like  H8NB-86K6-ZK4U-M8CC", bg=PAL["win_mid"], fg=PAL["muted"],
                 font=self.f_small).grid(row=2, column=1, sticky="w", padx=12)

        def go():
            try:
                new = ss.init_device(self.home, name.get().strip() or None, code.get().strip() or None)
            except ss.SyncError as e:
                return self.error(str(e))
            if not code.get().strip():
                from tkinter import messagebox
                messagebox.showinfo("savesync", f"Your pairing code is\n\n{new}\n\nEnter it on your other "
                                                f"devices. It's always shown at the bottom of the window.",
                                    parent=self.root)
            self.show()
            self.bg(lambda: self.cli(ss.cmd_install_autostart), lambda _: self.refresh_status())
        self.btn(row, "Set up and start syncing", go, "primary", self.f_bold).pack(side="left")
        self.paint_windows()

    # ------------------------------------------------------------- main window

    def build_main(self):
        tk = self.tk
        cfg = self.config()
        self.head, self.status_item = self.header(self.body, cfg.device_name, "Checking…")
        self.head_btn = Button(self.head, "…", self.toggle_running, "header", self.f_bold,
                               bg=blend(PAL["win_top"], PAL["win_bottom"], 0.5), glove=self.glove)
        self.head_btn_item = self.head.create_window(0, 50, window=self.head_btn.canvas, anchor="e")
        self.head.bind("<Configure>", lambda e: self.head.coords(self.head_btn_item, e.width - 24, 50), add="+")

        page = tk.Frame(self.body, bg=PAL["page"], padx=20, pady=16)
        page.pack(fill="both", expand=True)
        short = self.root.winfo_screenheight() < 900     # a small laptop: tighter lists, and the page scrolls

        # Bottom bar first, so it can never be pushed off the window.
        bar = tk.Frame(page, bg=PAL["page"])
        bar.pack(side="bottom", fill="x", pady=(2, 0))
        tk.Label(bar, text="Pairing code", bg=PAL["page"], fg=PAL["muted"]).pack(side="left")
        tk.Label(bar, text=cfg.code, bg=PAL["page"], fg=PAL["accent"], font=self.f_code).pack(side="left", padx=(8, 6))
        self.btn(bar, "Copy", self.copy_code, small=True).pack(side="left")
        self.btn(bar, "Open log file", self.open_log, "ghost").pack(side="right")
        self.btn(bar, "Sounds folder", lambda: open_path(SOUND.dir) if SOUND else None, "ghost",
                 small=True).pack(side="right", padx=(0, 8))
        self.sound_btn = self.btn(bar, self._sound_label(), self.toggle_sound, "ghost", small=True)
        self.sound_btn.pack(side="right", padx=(0, 8))
        self.btn(bar, "Sync now", self.sync_now, "primary", self.f_bold).pack(side="right", padx=(0, 8))

        if short:
            # The cards don't fit a 768-px screen, so they sit in a scrolling area (mouse wheel works).
            scroller = tk.Canvas(page, bg=PAL["page"], highlightthickness=0, borderwidth=0)
            sb = self.ttk.Scrollbar(page, orient="vertical", command=scroller.yview)
            scroller.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            scroller.pack(side="left", fill="both", expand=True)
            cards = tk.Frame(scroller, bg=PAL["page"])
            cards_item = scroller.create_window((0, 0), window=cards, anchor="nw")
            cards.bind("<Configure>", lambda e: scroller.configure(scrollregion=scroller.bbox("all")))
            scroller.bind("<Configure>", lambda e: scroller.itemconfigure(cards_item, width=e.width))

            def wheel(e):
                if scroller.winfo_exists():
                    scroller.yview_scroll(-1 if (e.delta > 0 or e.num == 4) else 1, "units")
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.root.bind_all(seq, wheel)
            page = cards

        # Games
        inner, row = self.card(page, "  Games being synced", icon=self.sprite("pad.png", SPRITE_PAD))
        self.btn(row, "Add game…", self.add_game, "primary", self.f_bold).pack(side="left")
        self.btn(row, "Open save folder", self.open_game_folder).pack(side="left", padx=(8, 0))
        self.btn(row, "Runs…", self.show_runs).pack(side="left", padx=8)
        self.btn(row, "Remove", self.remove_game, "danger").pack(side="left")
        self.games = GloveList(self, inner, 2 if short else 3, (("game", "Game", 150), ("folder", "Save folder", 400),
                                                ("files", "Saves", 60), ("changed", "Last changed", 130)))

        # Vault
        inner, self.vault_buttons = self.card(page, "\U0001F5C4  Save Vault")
        self.vault_text = self.note(inner, "", PAL["text"])

        # Devices
        inner, row = self.card(page, "  Other devices", icon=self.sprite("crt.png", SPRITE_CRT))
        self.btn(row, "Add a device…", self.add_device, "primary", self.f_bold).pack(side="left")
        self.btn(row, "Look again", self.refresh_devices).pack(side="left", padx=8)
        # Only shown when Windows Firewall would stop other devices from reaching this PC.
        self.fw_btn = self.btn(row, "Let devices connect…", self.fix_firewall, "danger")
        self.devices_note = tk.Label(row, text="", bg=PAL["win_mid"], fg=PAL["muted"], font=self.f_small)
        self.devices_note.pack(side="left", padx=4)
        if IS_WIN:
            self.bg(ss.windows_firewall_ok, self.show_firewall, lambda e: None)
        self.devices = GloveList(self, inner, 1 if short else 2, (("name", "Name", 170), ("kind", "Type", 80),
                                                  ("addr", "Address", 180), ("games", "Games", 300)))

        # Activity: the sync log, live.
        inner, _ = self.card(page, "✎  Activity", expand=True)
        box = self.bordered(inner, PAL["log_bg"])
        box.pack_target.pack(fill="both", expand=True, pady=(8, 0))
        self.activity = tk.Text(box, height=3 if short else 4, wrap="word", borderwidth=0, highlightthickness=0,
                                padx=10, pady=8, font=self.f_mono, bg=PAL["log_bg"], fg=PAL["log_fg"],
                                insertbackground=PAL["log_fg"], selectbackground=PAL["select"])
        for tag, color in (("dim", PAL["log_dim"]), ("time", PAL["log_dim"]), ("in", PAL["ok"]),
                           ("out", PAL["accent"]), ("del", PAL["warn"]), ("bad", PAL["bad"])):
            self.activity.tag_configure(tag, foreground=color)
        sb = self.ttk.Scrollbar(box, orient="vertical", command=self.activity.yview)
        self.activity.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.activity.pack(side="left", fill="both", expand=True)
        self._log_pos = None
        self._placeholder = True
        self.activity.insert("end", "Nothing yet. Saves you make will show up here as they sync.", "dim")
        self.activity.configure(state="disabled")

        self.refresh_games()
        self.refresh_vault()
        self.refresh_status()
        self.refresh_devices()
        self._tail_log()
        self._tick()
        self.paint_windows()
        self._resize_job = None
        self.root.bind("<Configure>", self._on_resize, add="+")

        # Never let the window be smaller than its contents.
        self.root.update_idletasks()
        w, h = self.body.winfo_reqwidth() + 8, self.body.winfo_reqheight() + 8
        w, h = min(w, self.root.winfo_screenwidth() - 40), min(h, self.root.winfo_screenheight() - 120)
        self.root.minsize(w, h)
        if self.root.winfo_width() < w or self.root.winfo_height() < h:
            self.root.geometry(f"{max(w, self.root.winfo_width())}x{max(h, self.root.winfo_height())}")

    def _on_resize(self, event):
        if event.widget is not self.root:
            return
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(150, self.paint_windows)

    def _tick(self):
        if not self.body.winfo_exists():
            return
        self._ticks = getattr(self, "_ticks", 0) + 1
        self._tail_log()
        if self._ticks % 3 == 0:
            self.refresh_status()
            self.refresh_games()
        if self._ticks % 15 == 0:
            self.refresh_devices()
        self.root.after(2000, self._tick)

    def _tail_log(self):
        """Show new lines from the background sync's log file as they're written."""
        path = self.home / "savesync.log"
        try:
            size = path.stat().st_size
        except OSError:
            return
        if self._log_pos is None:          # first look: show the last few lines
            self._log_pos = max(0, size - 3000)
        if size < self._log_pos:           # log was rotated
            self._log_pos = 0
        if size == self._log_pos:
            return
        try:
            with open(path, "rb") as f:
                f.seek(self._log_pos)
                data = f.read()
                self._log_pos = f.tell()
        except OSError:
            return
        lines = data.decode("utf-8", "replace").splitlines()
        if size > 3000 and self._log_pos - len(data) > 0 and lines:
            lines = lines[1:]              # drop a line we started reading halfway through
        for line in lines[-200:]:
            if line.strip():
                self.log_line(line.strip())

    def log_line(self, text):
        if not getattr(self, "activity", None) or not self.activity.winfo_exists():
            return
        when = ""
        if len(text) > 20 and text[4] == "-" and text[10] == " ":
            when, text = text[11:19], text[20:]    # "2026-11-29 09:03:52 msg" -> "09:03:52", "msg"
        low = text.lower()
        tag = ("bad" if low.startswith(("error", "warning", "rejected", "couldn't", "can't")) or "skipped" in low
               else "in" if "received" in low or ": get " in low
               else "out" if "send " in low or " sent" in low
               else "del" if "remov" in low or "delet" in low else "")
        self.activity.configure(state="normal")
        if self._placeholder:
            self.activity.delete("1.0", "end")
            self._placeholder = False
        if when:
            self.activity.insert("end", when + "  ", "time")
        self.activity.insert("end", text + "\n", tag)
        self.activity.see("end")
        self.activity.configure(state="disabled")

    # ------------------------------------------------------------- refreshers

    def refresh_games(self):
        gf = ss.load_gamefinder()
        cfg = self.config()
        tree = self.games.tree
        sel = tree.selection()
        self.games.clear()
        for name, folder in sorted(cfg.games.items()):
            if folder.root.is_dir():
                stats = [st for _, _, st in folder._walk()]
                newest = max((st.st_mtime for st in stats), default=0)
                self.games.add("", iid=name, values=(
                    name, gf.pretty(folder.root), len(stats), gf.ago(newest) if newest else "no saves yet"))
            else:
                self.games.add("", iid=name, tags=("bad",),
                               values=(name, gf.pretty(folder.root), "", "folder missing"))
        if not cfg.games:
            # (an empty iid would be the tree's root item: Tk refuses it and the rest of the
            # window never gets built, so the placeholder gets a name of its own)
            self.games.add("", iid="(none)", tags=("muted",),
                           values=("", "No games yet. Click Add game… and search for one.", "", ""))
        for iid in sel:
            if tree.exists(iid):
                tree.selection_set(iid)
        if not tree.selection() and len(cfg.games) == 1:
            tree.selection_set(next(iter(cfg.games)))   # one game: the buttons just work on it
        self.games.point()

    def refresh_status(self):
        def check():
            cfg = self.config()
            peer = ss.HttpPeer(cfg, "127.0.0.1", cfg.port)
            peer.timeout = 2
            try:
                peer.info()
                return True
            except (ss.PeerUnreachable, ss.SyncError):
                return False

        def show(running):
            if not self.head.winfo_exists():
                return
            self.running = running
            if running:
                self.set_status("●  Syncing in the background", PAL["ok"])
                self.head_btn.set_text("Turn off")
            elif not self.revived and ss.autostart_installed():
                # Syncing is turned on but the background copy isn't running (it stopped or
                # crashed): start it again instead of asking the user to.
                self.revived = True
                self.set_status("Starting…", PAL["text"])
                self.bg(lambda: ss.start_background(ss.savesync_home()),
                        lambda _: self.root.after(4000, self.refresh_status),
                        lambda e: self.root.after(4000, self.refresh_status))
            else:
                self.set_status("○  Not running — click Turn on", PAL["bad"])
                self.head_btn.set_text("Turn on")
        self.bg(check, show, lambda e: None)

    def set_status(self, text, color):
        self.head.itemconfigure(self.status_item, text=text, fill=color)
        self.head.itemconfigure(self.status_item - 1, text=text)   # its shadow

    def refresh_devices(self):
        def look():
            cfg = self.config()
            found = ss.Discovery(cfg, ss.DeviceStore(cfg), serving=False).probe(2.0)
            rows = []
            for peer in ss.collect_peers(cfg, found).values():
                if isinstance(peer, ss.LocalPeer):
                    continue
                peer.timeout = 4
                try:
                    info = peer.info()
                    rows.append(((info.get("device", peer.label), "vault" if info.get("vault") else "device",
                                  f"{peer.host}:{peer.port}", ", ".join(info.get("games", [])) or "none yet"), ""))
                except (ss.PeerUnreachable, ss.SyncError) as e:
                    rows.append(((peer.label, "?", f"{peer.host}:{peer.port}", str(e)[:80]), "bad"))
            return found, rows

        def show(result):
            if not self.devices.tree.winfo_exists():
                return
            self.found, rows = result
            self.devices.clear()
            for values, tag in rows:
                self.devices.add("", values=values, tags=(tag,) if tag else ())
            if not rows:
                self.devices.add("", tags=("muted",), values=(
                    "Nobody here yet", "", "", "Click Add a device… to set up your PC or another computer."))
            self.devices_note.configure(text=f"{len(rows)} found" if rows else "")
            self.refresh_vault()
        self.bg(look, show, lambda e: None)

    def refresh_vault(self):
        cfg = self.config()
        for w in self.vault_buttons.winfo_children():
            w.destroy()
        row = self.vault_buttons

        def btn(text, cmd, kind="secondary"):
            self.btn(row, text, cmd, kind, self.f_bold if kind == "primary" else None).pack(side="left", padx=(0, 8))
        if cfg.vault_mode == "host" and cfg.vault:
            self.vault_text.configure(text=f"The vault lives on this computer, in {cfg.vault.root}. "
                                           f"Your other devices sync through it, so keep this one on.")
            btn("Open vault folder", lambda: open_path(cfg.vault.root), "primary")
            btn("Stop keeping it here", self.vault_off, "danger")
        elif cfg.vault_mode == "connect":
            host, port = cfg.vault_host
            self.vault_text.configure(text=f"This computer syncs through the vault at {host}:{port}.")
            btn("Change address…", self.vault_connect)
            btn("Stop using it", self.vault_off, "danger")
        elif cfg.vault_mode == "use" and cfg.vault:
            ok = "connected" if cfg.vault.available() else "not reachable right now"
            self.vault_text.configure(text=f"Using the vault folder {cfg.vault.root} ({ok}).")
            btn("Open vault folder", lambda: open_path(cfg.vault.root), "primary")
            btn("Stop using it", self.vault_off, "danger")
        else:
            vaults = [p for p in self.found if p.get("vault")]
            if vaults:
                v = vaults[0]
                self.vault_text.configure(text=f"Using {v['name']} at {v['host']}, found on your network. "
                                               f"Every save goes there first, then on to your other devices.")
            else:
                self.vault_text.configure(text="No vault yet, so devices swap saves directly when both are on. "
                                               "A vault is a folder on a computer that's usually on (your PC, "
                                               "or a Raspberry Pi) that always holds the newest saves.")
            btn("Keep the vault on this computer", self.vault_host, "primary")
            btn("Connect to a vault by address…", self.vault_connect)
        self.root.after_idle(self.paint_windows)

    # ------------------------------------------------------------- actions

    def after_change(self):
        """Settings changed: restart the background sync so it picks them up."""
        self.refresh_games()
        self.refresh_vault()
        if ss.autostart_installed():
            self.bg(lambda: self.cli(ss.cmd_install_autostart), lambda _: self.refresh_status())

    def toggle_running(self):
        from tkinter import messagebox
        if self.running:
            if not messagebox.askyesno("savesync", "Turn off syncing on this computer? It also won't start "
                                                   "at login until you turn it back on.", parent=self.root):
                return
            self.bg(lambda: self.cli(ss.cmd_uninstall_autostart), lambda _: self.refresh_status())
        else:
            self.bg(lambda: self.cli(ss.cmd_install_autostart), lambda _: self.refresh_status())
        self.set_status("Working…", PAL["text"])

    def add_game(self):
        AddGameDialog(self)

    def add_device(self):
        AddDeviceDialog(self)

    def selected_game(self):
        games = self.config().games
        sel = [s for s in self.games.tree.selection() if s in games]
        return sel[0] if sel else None

    def remove_game(self):
        from tkinter import messagebox
        name = self.selected_game()
        if not name:
            return self.log_line("Pick a game in the list first.")
        if not messagebox.askyesno("savesync", f"Stop syncing {name}? Its save files stay where they are.",
                                   parent=self.root):
            return
        cfg = self.config()
        if name == cfg.openmw_game:
            self.cli(ss.cmd_openmw_mods, action="off")
        else:
            cfg.raw.get("games", {}).pop(name, None)
            ss.Config.write(self.home, cfg.raw)
            self.log_line(f"Stopped syncing {name}.")
        self.after_change()

    def _sound_label(self):
        return "Sound: on" if SOUND is None or SOUND.on else "Sound: off"

    def toggle_sound(self):
        if SOUND is not None:
            SOUND.set_on(not SOUND.on)
            self.sound_btn.set_text(self._sound_label())

    def show_firewall(self, ok):
        if not self.fw_btn.canvas.winfo_exists():
            return
        if ok is False:
            self.fw_btn.pack(side="left", padx=(0, 8), before=self.devices_note)
            self.log_line("Windows Firewall stops your other devices from reaching this PC. "
                          "Click “Let devices connect…” to allow it.")
        elif ok:
            self.fw_btn.canvas.pack_forget()

    def fix_firewall(self):
        from tkinter import messagebox
        if not messagebox.askokcancel("savesync", "Windows will ask for permission next. Click Yes to let "
                                                  "your other devices on your home network reach savesync "
                                                  "on this PC.", parent=self.root):
            return
        self.log_line("Waiting for Windows…")
        self.bg(ss.open_windows_firewall,
                lambda ok: (self.show_firewall(ok), self.log_line(
                    "Done: your other devices can reach this PC now." if ok else
                    "Windows didn't allow it (the prompt was cancelled?). Try again any time.")))

    def show_runs(self):
        name = self.selected_game()
        if not name:
            return self.log_line("Pick a game in the list first.")
        if name == self.config().openmw_game:
            return self.log_line(f"{name} holds mods, not saves. Pick the game whose saves you want to see.")
        RunsDialog(self, name)

    def open_game_folder(self):
        name = self.selected_game()
        if not name:
            return self.log_line("Pick a game in the list first.")
        folder = self.config().games[name].root
        if folder.is_dir():
            open_path(folder)

    def vault_host(self):
        from tkinter import messagebox
        default = Path.home() / "SaveVault"
        if not messagebox.askyesno("savesync", f"Keep the Save Vault on this computer?\n\nIt will be the folder "
                                               f"{default}. Your other devices will sync through it, so keep "
                                               f"this computer on and connected.", parent=self.root):
            return
        self.bg(lambda: self.cli(ss.cmd_vault, action="host", path=None, name=None, port=None),
                lambda _: self.after_change())

    def vault_connect(self):
        from tkinter import simpledialog
        host = simpledialog.askstring("savesync", "Address of the computer that keeps the vault\n"
                                                  "(for example 192.168.1.20 or gamepc.local):", parent=self.root)
        if host and host.strip():
            self.bg(lambda: self.cli(ss.cmd_vault, action="connect", host=host.strip()),
                    lambda _: self.after_change())

    def vault_off(self):
        from tkinter import messagebox
        if messagebox.askyesno("savesync", "Stop using the vault on this computer? The vault folder and "
                                           "its saves are left alone.", parent=self.root):
            self.bg(lambda: self.cli(ss.cmd_vault, action="off"), lambda _: self.after_change())

    def sync_now(self):
        def run():
            cfg = self.config()
            found = ss.Discovery(cfg, ss.DeviceStore(cfg), serving=False).probe(2.0)
            peers = ss.collect_peers(cfg, found)
            if not peers:
                return "No other devices or vault found."
            ss.openmw_mods_tick(cfg)
            r = ss.sync_all(cfg, list(peers.values()))
            ss.openmw_mods_tick(cfg)
            if not r.reached:
                return "Couldn't reach any other device or vault."
            return (f"Sync done: {r.pulled} received, {r.pushed} sent, "
                    f"{r.deleted_here + r.deleted_there} removed.")
        self.log_line("Syncing…")
        self.bg(run, lambda msg: (self.log_line(msg), self.refresh_games()))

    def open_log(self):
        path = self.home / "savesync.log"
        if path.exists():
            open_path(path)
        else:
            self.log_line("No log yet. It appears once background syncing has run.")

    def copy_code(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.config().code)
        self.log_line("Pairing code copied.")


class Dialog:
    """A themed pop-up window: top band plus a page area."""

    def __init__(self, app: App, title, subtitle, size):
        import tkinter as tk
        self.app, self.tk = app, tk
        w = self.win = tk.Toplevel(app.root, bg=PAL["page"])
        w.title(title)
        w.geometry(size)
        w.transient(app.root)
        app.header(w, title, subtitle)
        self.page = tk.Frame(w, bg=PAL["page"], padx=20, pady=16)
        self.page.pack(fill="both", expand=True)
        self.buttons = tk.Frame(self.page, bg=PAL["page"])
        self.buttons.pack(side="bottom", fill="x", pady=(12, 0))

    def label(self, parent, text, font=None, fg=None, pady=(8, 2)):
        lbl = self.tk.Label(parent, text=text, bg=parent.cget("bg"), fg=fg or PAL["text"], font=font,
                            justify="left", anchor="w", wraplength=760)
        lbl.pack(fill="x", pady=pady)
        return lbl

    def done(self):
        self.app.paint_windows()


def _when(t):
    import time as _t
    from datetime import datetime
    d = datetime.fromtimestamp(t)
    if _t.time() - t < 86400 and d.date() == datetime.now().date():
        return d.strftime("today %H:%M")
    return d.strftime("%Y-%m-%d %H:%M")


class RunsDialog(Dialog):
    """The playthroughs (characters) found in one game's saves, and the saves in each."""

    def __init__(self, app: App, game):
        super().__init__(app, f"Runs: {game}", "Each character or playthrough found in this game's saves.",
                         "900x720")
        self.game, self.runs = game, []
        inner, _ = app.card(self.page, "Runs")
        self.run_list = GloveList(app, inner, 4, (("run", "Character", 150), ("details", "Details", 420),
                                                  ("files", "Saves", 60), ("changed", "Last played", 130)))
        self.run_list.on_select = self.pick
        self.note = self.label(inner, "Reading the saves…", fg=PAL["muted"], pady=(6, 0))
        inner, _ = app.card(self.page, "Saves in this run", expand=True)
        self.save_list = GloveList(app, inner, 8, (("file", "File", 260), ("details", "Title / place", 330),
                                                   ("changed", "Saved", 130)))
        app.btn(self.buttons, "Done", self.win.destroy, "primary", app.f_bold).pack(side="right")
        app.btn(self.buttons, "Open save folder", app.open_game_folder).pack(side="right", padx=8)
        self.done()
        app.bg(lambda: ss.game_runs(app.config(), game), self.show,
               lambda e: self.note.configure(text=f"Couldn't read the saves: {e}"))

    def show(self, result):
        if not self.win.winfo_exists():
            return
        self.runs, others = result
        self.run_list.clear()
        names = [r.name.casefold() for r in self.runs]
        for i, r in enumerate(self.runs):
            label = r.name
            if names.count(r.name.casefold()) > 1 and r.folder and r.folder.casefold() != r.name.casefold():
                label += f" ({r.folder})"
            self.run_list.add("", iid=str(i), values=(label, r.details(), len(r.saves), _when(r.latest.mtime)))
        same = len(names) - len(set(names))
        bits = [f"{len(self.runs)} run{'s' if len(self.runs) != 1 else ''} found." if self.runs else "No saves yet."]
        if same:
            bits.append("Some runs share a name; their class, race or save folder tells them apart.")
        if others:
            bits.append(f"{others} other file{'s' if others != 1 else ''} in the folder "
                        f"{'are' if others != 1 else 'is'}n't a save.")
        self.note.configure(text=" ".join(bits))
        if self.runs:
            self.run_list.select(0)

    def pick(self):
        i = self.run_list.current()
        self.save_list.clear()
        if i is None or i >= len(self.runs):
            return
        for s in sorted(self.runs[i].saves, key=lambda s: s.mtime, reverse=True):
            what = " · ".join(b for b in (s.desc, s.place) if b)
            if s.desc and s.place and s.desc.endswith(s.place):
                what = s.desc
            self.save_list.add("", values=(s.rel.rsplit("/", 1)[-1], what, _when(s.mtime)))


class AddDeviceDialog(Dialog):
    def __init__(self, app: App):
        super().__init__(app, "Add a device", "Get your PC, laptop or Raspberry Pi syncing too.", "820x580")
        tk = self.tk
        code = app.config().code
        inner, row = app.card(self.page, "On the other computer")
        steps = [
            ("1.", f"Get savesync onto it: download it from {REPO_URL} (Code > Download ZIP), "
                   f"or copy this computer's copy from {app.home}."),
            ("2.", "Windows: install Python from python.org and tick “Add python.exe to PATH”. "
                   "Then double-click setup-windows.bat."),
            ("", "Mac or Linux: open a terminal in that folder and run\n"
                 f"    python3 savesync.py init --code {code}\n"
                 "    python3 savesync.py install-autostart\n"
                 "    python3 savesync.py install-shortcut"),
            ("3.", "Paste this pairing code when it asks:"),
        ]
        for n, text in steps:
            r = tk.Frame(inner, bg=PAL["win_mid"])
            r.pack(fill="x", pady=3)
            tk.Label(r, text=n, bg=PAL["win_mid"], fg=PAL["accent"], font=app.f_bold, width=3, anchor="nw").pack(side="left")
            tk.Label(r, text=text, bg=PAL["win_mid"], fg=PAL["text"], justify="left", anchor="w", wraplength=700).pack(side="left", fill="x")
        r = tk.Frame(inner, bg=PAL["win_mid"])
        r.pack(fill="x", pady=(6, 2), padx=(30, 0))
        tk.Label(r, text=code, bg=PAL["field"], fg=PAL["accent"], font=app.f_code, padx=12, pady=6).pack(side="left")
        app.btn(r, "Copy code", app.copy_code, "primary", app.f_bold).pack(side="left", padx=10)
        self.label(inner, "4.  Search for the same games there and keep the same names. Within a minute it "
                          "shows up in this window under Other devices.", pady=(10, 2))
        self.label(inner, "If it doesn't appear: both computers must be on the same wifi, and on Windows "
                          "the network must be set to Private. You can also use Connect to a vault by "
                          "address… with the other computer's IP address (its setup prints it).",
                   fg=PAL["muted"], pady=(6, 4))
        app.btn(row, "Show the savesync files", lambda: open_path(app.home)).pack(side="left")
        app.btn(self.buttons, "Done", self.win.destroy, "primary", app.f_bold).pack(side="right")
        self.done()


class AddGameDialog(Dialog):
    def __init__(self, app: App):
        super().__init__(app, "Add a game", "Search, pick the game, check its save folder, done.", "820x660")
        tk = self.tk
        self.gf = ss.load_gamefinder()
        self.games, self.cands, self.known = [], [], []
        self.chosen_folder = None
        self.picked, self.auto_name = None, None

        inner, _ = app.card(self.page, "\U0001F50D  Search for a game on this computer")
        srow = tk.Frame(inner, bg=PAL["win_mid"])
        srow.pack(fill="x", pady=(8, 0))
        self.term = tk.StringVar()
        entry = app.ttk.Entry(srow, textvariable=self.term, font=app.f_h2)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda e: self.search())
        entry.focus_set()
        app.btn(srow, "Search", self.search, "primary", app.f_bold).pack(side="left", padx=(8, 0))
        self.hint = self.label(inner, "Type part of the name, like “morrowind” or “stardew”.",
                               fg=PAL["muted"], pady=(6, 0))

        inner, _ = app.card(self.page, "1.  Pick the game")
        self.game_list = GloveList(app, inner, 4)
        self.game_list.on_select = self.pick_game

        inner, frow = app.card(self.page, "2.  Pick the folder with its saves")
        self.folder_list = GloveList(app, inner, 3)
        self.folder_list.on_select = lambda: setattr(self, "chosen_folder", None)
        self.folder_hint = self.label(inner, "", fg=PAL["muted"], pady=(6, 0))
        app.btn(frow, "Choose a folder myself…", self.choose_folder).pack(side="left")

        inner, _ = app.card(self.page, "3.  Name it")
        nrow = tk.Frame(inner, bg=PAL["win_mid"])
        nrow.pack(fill="x", pady=(8, 0))
        self.name = tk.StringVar()
        app.ttk.Entry(nrow, textvariable=self.name, width=28, font=app.f_bold).pack(side="left")
        self.known_label = tk.Label(nrow, text="Use the same name on every device so they sync together.",
                                    bg=PAL["win_mid"], fg=PAL["muted"], font=app.f_small)
        self.known_label.pack(side="left", padx=10)

        app.btn(self.buttons, "Add this game", self.add, "primary", app.f_bold).pack(side="right")
        app.btn(self.buttons, "Cancel", self.win.destroy).pack(side="right", padx=8)
        self.done()

        def got_known(names):
            self.known = names
            if names and self.known_label.winfo_exists():
                self.known_label.configure(text="Names your other devices use: " + ", ".join(names))
                # A game may have been picked before the names arrived: if its name is still the
                # automatic one, switch to the name the other devices use.
                if self.picked and self.name.get() == self.auto_name:
                    self.auto_name = ss.suggest_game_name(self.gf, self.picked, names)
                    self.name.set(self.auto_name)
        app.bg(lambda: ss.known_game_names(app.config()), got_known, lambda e: None)

    def search(self):
        term = self.term.get().strip()
        if len(self.gf.norm(term)) < 2:
            self.hint.configure(text="Type at least two letters of the game's name.")
            return
        self.game_list.clear()
        self.folder_list.clear()
        self.hint.configure(text="Searching…")

        def run():
            self.gf._INDEX = None   # look at the disk again
            return self.gf.search_games(term)

        def show(games):
            if not self.win.winfo_exists():
                return
            self.games = games
            for g in games:
                self.game_list.add(f"{g.name}    [{g.source}]")
            if games:
                self.hint.configure(text=f"{len(games)} match{'es' if len(games) != 1 else ''}.")
                self.game_list.select(0)
            else:
                self.hint.configure(text=f"No installed games match “{term}”. Try a shorter part of the "
                                         f"name, or choose the folder yourself below.")
        self.app.bg(run, show)

    def pick_game(self):
        idx = self.game_list.current()
        if idx is None or idx >= len(self.games):
            return
        game = self.games[idx]
        self.folder_list.clear()
        self.folder_hint.configure(text=f"Looking for {game.name}'s saves…")
        self.picked = game
        self.auto_name = ss.suggest_game_name(self.gf, game, self.known)
        self.name.set(self.auto_name)

        def show(cands):
            if not self.win.winfo_exists():
                return
            self.cands = cands
            self.chosen_folder = None
            for c in cands:
                self.folder_list.add(c.describe().replace("\n     ", "   —   "))
            if cands:
                self.folder_list.select(0)
                self.folder_hint.configure(text="The first one is the best match. Check that the number of "
                                                "saves and the date look right.")
            else:
                lines = [f"No saves for {game.name} on this computer yet. Play it and save once, then search again."]
                lines += [f"Steam says they go in a folder ending in {h}." for h in getattr(game, "cloud_hints", [])]
                self.folder_hint.configure(text=" ".join(lines))
        self.app.bg(lambda: self.gf.find_save_folders(game), show)

    def choose_folder(self):
        from tkinter import filedialog
        path = filedialog.askdirectory(parent=self.win, title="Choose the folder with the saves")
        if path:
            self.folder_list.clear()
            self.folder_list.add(self.gf.pretty(path) + "   —   chosen by you")
            self.folder_list.select(0)
            self.chosen_folder = Path(path)
            if not self.name.get():
                self.name.set(ss.slugify(Path(path).name))

    def add(self):
        from tkinter import messagebox
        name = self.name.get().strip()
        if not ss.GAME_NAME_RE.match(name):
            return messagebox.showerror("savesync", "Use letters, digits, '.', '_' or '-' in the name "
                                                    "(for example disco-elysium).", parent=self.win)
        if self.chosen_folder:
            folder = self.chosen_folder
        else:
            idx = self.folder_list.current()
            if idx is None or not self.cands:
                return messagebox.showerror("savesync", "Pick a save folder first.", parent=self.win)
            folder = self.cands[idx].path
        cfg = self.app.config()
        same = ss.synced_as(cfg, folder, except_name=name)
        if same:
            return messagebox.showerror("savesync", f"That folder already syncs as {same}. To use a "
                                                    f"different name, remove {same} first.", parent=self.win)
        old = cfg.raw.get("games", {}).get(name)
        if old and ss.expand_path(old) != folder:
            if not messagebox.askyesno("savesync", f"{name} already syncs {old}. Replace it?", parent=self.win):
                return
        cfg.raw.setdefault("games", {})[name] = str(folder)
        ss.Config.write(self.app.home, cfg.raw)
        self.app.log_line(f"Added {name}: {self.gf.pretty(folder)}")
        self.win.destroy()
        self.app.after_change()


def main():
    ap = argparse.ArgumentParser(description="The savesync window.")
    ap.add_argument("--home", help="savesync folder (default ~/.savesync)")
    args, _ = ap.parse_known_args()
    if args.home:
        os.environ["SAVESYNC_HOME"] = args.home
    import tkinter as tk
    root = tk.Tk()
    App(root)
    root.lift()
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.mainloop()


if __name__ == "__main__":
    main()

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
    """Decode an 8-bit, non-interlaced RGB/RGBA PNG. Returns (w, h, rows of RGBA bytes)."""
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, w = 8, [], None
    while pos < len(data):
        n, = struct.unpack(">I", data[pos:pos + 4])
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype not in (2, 6) or interlace:
                raise ValueError("icon.png must be an 8-bit RGB or RGBA PNG without interlacing")
        elif kind == b"IDAT":
            idat.append(body)
        pos += 12 + n
    bpp = 4 if ctype == 6 else 3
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
        if bpp == 3:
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
# Everything is drawn with explicit colours (not the OS theme) so it looks the
# same on Mac, Windows and Linux, and so it can actually have some colour:
# native macOS buttons, for instance, can't be tinted at all.

# Dark theme in the icon's colours: cyan, mint, coral and cream on near-black.
PAL = {
    "page": "#121416", "card": "#1B1F23", "border": "#2B3137", "text": "#F4ECD3", "muted": "#9AA4AE",
    "ink": "#121212", "cyan": "#2EE6E0", "cyan_dark": "#1FC9C3", "mint": "#7EE8A2", "coral": "#F2785A",
    "coral_dark": "#E0603F", "cream": "#F4ECD3",
    "soft": "#2A3036", "soft_dark": "#363D44", "select": "#1F3F42",
    "head_a": "#22E3DC", "head_b": "#7EE8A2",
    "log_bg": "#0B0D0F", "log_fg": "#F4ECD3", "log_dim": "#7F8A94",
}
PAL.update(blue=PAL["cyan"], blue_dark=PAL["cyan_dark"], indigo=PAL["head_a"], sky=PAL["head_a"],
           green=PAL["mint"], amber=PAL["coral"], red=PAL["coral"], purple=PAL["cream"])


def round_rect(canvas, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


def blend(a, b, t):
    a, b = [int(a[i:i + 2], 16) for i in (1, 3, 5)], [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


class Button:
    """A rounded, coloured button drawn on a canvas (Tk's own buttons can't be coloured on macOS)."""

    KINDS = {   # fill, hover fill, text
        "primary": (PAL["cyan"], PAL["cyan_dark"], PAL["ink"]),
        "secondary": (PAL["soft"], PAL["soft_dark"], PAL["cream"]),
        "danger": (PAL["coral"], PAL["coral_dark"], PAL["ink"]),
        "ghost": (PAL["card"], PAL["soft"], PAL["cyan"]),
        "header": (PAL["ink"], "#2C2C2C", PAL["cream"]),
    }

    def __init__(self, parent, text, command, kind="secondary", font=None, bg=None, small=False):
        import tkinter as tk
        self.command = command
        self.font = font
        self.fill, self.hover, self.fg = self.KINDS[kind]
        self.h = 26 if small else 32
        self.pad = 12 if small else 16
        self.canvas = tk.Canvas(parent, height=self.h, highlightthickness=0, borderwidth=0,
                                bg=bg or parent.cget("bg"), cursor="hand2")
        self.text = text
        self.shape = self.label = None
        self._draw()
        self.canvas.bind("<Enter>", lambda e: self.canvas.itemconfigure(self.shape, fill=self.hover))
        self.canvas.bind("<Leave>", lambda e: self.canvas.itemconfigure(self.shape, fill=self.fill))
        self.canvas.bind("<Button-1>", lambda e: self.command and self.command())

    def _draw(self):
        from tkinter import font as tkfont
        f = self.font or tkfont.nametofont("TkDefaultFont")
        w = f.measure(self.text) + 2 * self.pad
        self.canvas.configure(width=w)
        self.canvas.delete("all")
        self.shape = round_rect(self.canvas, 1, 1, w - 1, self.h - 1, self.h / 2, fill=self.fill, outline="")
        self.label = self.canvas.create_text(w / 2, self.h / 2, text=self.text, fill=self.fg, font=f)

    def set_text(self, text):
        self.text = text
        self._draw()

    def pack(self, **kw):
        self.canvas.pack(**kw)
        return self

    def grid(self, **kw):
        self.canvas.grid(**kw)
        return self

    def destroy(self):
        self.canvas.destroy()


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
        root.title("savesync")
        root.configure(bg=PAL["page"])
        root.geometry("920x800")
        self._icon = None
        icon = self.home / "savesync-icon.png"
        if icon.exists():
            try:
                self._icon = tk.PhotoImage(file=str(icon))
                root.iconphoto(True, self._icon)
            except tk.TclError:
                self._icon = None

        base = font.nametofont("TkDefaultFont")
        if IS_WIN and base.cget("size") < 10:
            base.configure(size=10)
        size = base.cget("size")
        self.f_title = base.copy()
        self.f_title.configure(size=size + 9, weight="bold")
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
        style.configure("Treeview", background=PAL["card"], fieldbackground=PAL["card"],
                        foreground=PAL["text"], rowheight=26, borderwidth=0, relief="flat")
        style.configure("Treeview.Heading", background="#22272C", foreground=PAL["muted"],
                        relief="flat", font=self.f_small, padding=(6, 4))
        style.map("Treeview", background=[("selected", PAL["select"])], foreground=[("selected", PAL["text"])])
        style.map("Treeview.Heading", background=[("active", "#22272C")])
        style.configure("Vertical.TScrollbar", background=PAL["soft"], troughcolor=PAL["card"],
                        bordercolor=PAL["card"], arrowcolor=PAL["muted"], lightcolor=PAL["soft"],
                        darkcolor=PAL["soft"])
        style.configure("TEntry", fieldbackground="#0F1113", foreground=PAL["text"], insertcolor=PAL["text"],
                        bordercolor=PAL["border"], lightcolor=PAL["border"], darkcolor=PAL["border"], padding=6)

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

    def show(self):
        self.clear()
        if (self.home / "config.json").exists():
            self.build_main()
        else:
            self.build_setup()

    # ------------------------------------------------------------- pieces

    def header(self, parent, title, subtitle):
        """Gradient band with the icon, a title and a status line. Returns (canvas, status_item)."""
        tk = self.tk
        c = tk.Canvas(parent, height=104, highlightthickness=0, borderwidth=0, bg=PAL["indigo"])
        c.pack(fill="x")

        def paint(event=None):
            c.delete("bg")
            w = c.winfo_width() or 900
            for x in range(0, w, 4):
                c.create_rectangle(x, 0, x + 4, 104, fill=blend(PAL["head_a"], PAL["head_b"], x / w),
                                   outline="", tags="bg")
            c.tag_lower("bg")
        c.bind("<Configure>", paint)
        paint()
        x = 24
        if self._icon is not None:
            self._icon_small = self._icon.subsample(max(1, self._icon.width() // 56))
            c.create_image(x, 52, image=self._icon_small, anchor="w")
            x += 72
        c.create_text(x, 40, text=title, fill=PAL["ink"], font=self.f_title, anchor="w")
        status = c.create_text(x, 70, text=subtitle, fill="#1F3A33", font=self.f_bold, anchor="w")
        return c, status

    def card(self, parent, title, accent, expand=False):
        """A white box with a coloured stripe. Returns (content frame, button row)."""
        tk = self.tk
        outer = tk.Frame(parent, bg=PAL["card"], highlightbackground=PAL["border"], highlightthickness=1)
        outer.pack(fill="both" if expand else "x", expand=expand, pady=(0, 10))
        tk.Frame(outer, bg=accent, width=5).pack(side="left", fill="y")
        inner = tk.Frame(outer, bg=PAL["card"], padx=14, pady=8)
        inner.pack(side="left", fill="both", expand=True)
        tk.Label(inner, text=title, bg=PAL["card"], fg=PAL["text"], font=self.f_h2, anchor="w").pack(fill="x")
        row = tk.Frame(inner, bg=PAL["card"])
        row.pack(side="bottom", fill="x", pady=(8, 0))   # packed first, so it's never pushed off
        return inner, row

    def _tree(self, parent, cols, height):
        tk, ttk = self.tk, self.ttk
        frame = tk.Frame(parent, bg=PAL["card"], highlightbackground=PAL["border"], highlightthickness=1)
        frame.pack(fill="x", pady=(8, 0))
        tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings", height=height,
                            selectmode="browse")
        for key, title, width in cols:
            tree.heading(key, text=title, anchor="w")
            tree.column(key, width=width, minwidth=50, anchor="w", stretch=key in ("folder", "games", "note"))
        tree.tag_configure("muted", foreground=PAL["muted"])
        tree.tag_configure("bad", foreground=PAL["coral"])
        tree.pack(side="left", fill="x", expand=True)
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)
        return tree

    def note(self, parent, text, fg=None):
        tk = self.tk
        lbl = tk.Label(parent, text=text, bg=PAL["card"], fg=fg or PAL["muted"], justify="left",
                       anchor="w", wraplength=800)
        lbl.pack(fill="x", pady=(4, 0))
        return lbl

    # ------------------------------------------------------------- first run

    def build_setup(self):
        tk, ttk = self.tk, self.ttk
        self.header(self.body, "Welcome to savesync",
                    "Your game saves, the same on every device in the house.")
        page = tk.Frame(self.body, bg=PAL["page"], padx=24, pady=20)
        page.pack(fill="both", expand=True)
        inner, row = self.card(page, "Set up this computer", PAL["blue"])
        self.note(inner, "Give this computer a name. Then paste the pairing code from a device you've "
                         "already set up, or leave it empty to start a new group and get a code.")
        form = tk.Frame(inner, bg=PAL["card"])
        form.pack(fill="x", pady=(12, 4))
        tk.Label(form, text="This computer's name", bg=PAL["card"], fg=PAL["text"]).grid(row=0, column=0, sticky="w", pady=6)
        name = tk.StringVar(value=ss.default_device_name())
        ttk.Entry(form, textvariable=name, width=34).grid(row=0, column=1, sticky="w", padx=12)
        tk.Label(form, text="Pairing code", bg=PAL["card"], fg=PAL["text"]).grid(row=1, column=0, sticky="w", pady=6)
        code = tk.StringVar()
        ttk.Entry(form, textvariable=code, width=34, font=self.f_code).grid(row=1, column=1, sticky="w", padx=12)
        tk.Label(form, text="looks like  H8NB-86K6-ZK4U-M8CC", bg=PAL["card"], fg=PAL["muted"],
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
        Button(row, "Set up and start syncing", go, "primary", self.f_bold).pack(side="left")

    # ------------------------------------------------------------- main window

    def build_main(self):
        tk = self.tk
        cfg = self.config()
        self.head, self.status_item = self.header(self.body, cfg.device_name, "Checking…")
        self.head_btn = Button(self.head, "…", self.toggle_running, "header", self.f_bold, bg=PAL["head_a"])
        self.head_btn_item = self.head.create_window(0, 52, window=self.head_btn.canvas, anchor="e")
        self.head.bind("<Configure>", lambda e: self.head.coords(self.head_btn_item, e.width - 24, 52), add="+")

        page = tk.Frame(self.body, bg=PAL["page"], padx=20, pady=16)
        page.pack(fill="both", expand=True)

        # Bottom bar first, so it can never be pushed off the window.
        bar = tk.Frame(page, bg=PAL["page"])
        bar.pack(side="bottom", fill="x", pady=(2, 0))
        tk.Label(bar, text="Pairing code", bg=PAL["page"], fg=PAL["muted"]).pack(side="left")
        tk.Label(bar, text=cfg.code, bg=PAL["page"], fg=PAL["cyan"], font=self.f_code).pack(side="left", padx=(8, 6))
        Button(bar, "Copy", self.copy_code, "secondary", small=True).pack(side="left")
        Button(bar, "Open log file", self.open_log, "ghost").pack(side="right")
        Button(bar, "Sync now", self.sync_now, "primary", self.f_bold).pack(side="right", padx=(0, 8))

        # Games
        inner, row = self.card(page, "\U0001F3AE  Games being synced", PAL["mint"])
        Button(row, "Add game…", self.add_game, "primary", self.f_bold).pack(side="left")
        Button(row, "Open save folder", self.open_game_folder).pack(side="left", padx=8)
        Button(row, "Remove", self.remove_game, "danger").pack(side="left")
        self.games = self._tree(inner, (("game", "Game", 150), ("folder", "Save folder", 430),
                                        ("files", "Saves", 60), ("changed", "Last changed", 130)), 3)

        # Vault
        inner, self.vault_buttons = self.card(page, "\U0001F5C4  Save Vault", PAL["coral"])
        self.vault_text = self.note(inner, "", PAL["text"])

        # Devices
        inner, row = self.card(page, "\U0001F4E1  Other devices", PAL["cyan"])
        Button(row, "Add a device…", self.add_device, "primary", self.f_bold).pack(side="left")
        Button(row, "Look again", self.refresh_devices).pack(side="left", padx=8)
        self.devices_note = tk.Label(row, text="", bg=PAL["card"], fg=PAL["muted"], font=self.f_small)
        self.devices_note.pack(side="left", padx=4)
        self.devices = self._tree(inner, (("name", "Name", 170), ("kind", "Type", 80),
                                          ("addr", "Address", 180), ("games", "Games", 330)), 2)

        # Activity: the sync log, live.
        inner, _ = self.card(page, "\U0001F4DD  Activity", PAL["cream"], expand=True)
        box = tk.Frame(inner, bg=PAL["log_bg"])
        box.pack(fill="both", expand=True, pady=(8, 0))
        self.activity = tk.Text(box, height=4, wrap="word", borderwidth=0, highlightthickness=0,
                                padx=10, pady=8, font=self.f_mono, bg=PAL["log_bg"], fg=PAL["log_fg"],
                                insertbackground=PAL["log_fg"], selectbackground=PAL["select"])
        for tag, color in (("dim", PAL["log_dim"]), ("time", PAL["log_dim"]), ("in", PAL["mint"]),
                           ("out", PAL["cyan"]), ("del", PAL["coral"]), ("bad", "#FF7A6B")):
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

        # Never let the window be smaller than its contents.
        self.root.update_idletasks()
        w, h = self.body.winfo_reqwidth() + 8, self.body.winfo_reqheight() + 8
        w, h = min(w, self.root.winfo_screenwidth() - 40), min(h, self.root.winfo_screenheight() - 120)
        self.root.minsize(w, h)
        if self.root.winfo_width() < w or self.root.winfo_height() < h:
            self.root.geometry(f"{max(w, self.root.winfo_width())}x{max(h, self.root.winfo_height())}")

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
        sel = self.games.selection()
        self.games.delete(*self.games.get_children())
        for name, folder in sorted(cfg.games.items()):
            if folder.root.is_dir():
                stats = [st for _, _, st in folder._walk()]
                newest = max((st.st_mtime for st in stats), default=0)
                self.games.insert("", "end", iid=name, values=(
                    name, gf.pretty(folder.root), len(stats), gf.ago(newest) if newest else "no saves yet"))
            else:
                self.games.insert("", "end", iid=name, tags=("bad",),
                                  values=(name, gf.pretty(folder.root), "", "folder missing"))
        if not cfg.games:
            self.games.insert("", "end", iid="", tags=("muted",),
                              values=("", "No games yet. Click Add game… and search for one.", "", ""))
        for iid in sel:
            if self.games.exists(iid):
                self.games.selection_set(iid)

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
                self.head.itemconfigure(self.status_item, text="●  Syncing in the background", fill="#0B4A33")
                self.head_btn.set_text("Turn off")
            else:
                self.head.itemconfigure(self.status_item, text="○  Not running — click Turn on", fill="#8A1E0C")
                self.head_btn.set_text("Turn on")
        self.bg(check, show, lambda e: None)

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
            if not self.devices.winfo_exists():
                return
            self.found, rows = result
            self.devices.delete(*self.devices.get_children())
            for values, tag in rows:
                self.devices.insert("", "end", values=values, tags=(tag,) if tag else ())
            if not rows:
                self.devices.insert("", "end", tags=("muted",), values=(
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
            Button(row, text, cmd, kind, self.f_bold if kind == "primary" else None).pack(side="left", padx=(0, 8))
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
        self.head.itemconfigure(self.status_item, text="Working…", fill="#1F3A33")

    def add_game(self):
        AddGameDialog(self)

    def add_device(self):
        AddDeviceDialog(self)

    def selected_game(self):
        sel = [s for s in self.games.selection() if s]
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
        cfg.raw.get("games", {}).pop(name, None)
        ss.Config.write(self.home, cfg.raw)
        self.log_line(f"Stopped syncing {name}.")
        self.after_change()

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
            r = ss.sync_all(cfg, list(peers.values()))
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
    """A themed pop-up window: header band plus a page area."""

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

    def listbox(self, parent, height):
        tk = self.tk
        frame = tk.Frame(parent, bg=PAL["card"], highlightbackground=PAL["border"], highlightthickness=1)
        frame.pack(fill="x")
        lb = tk.Listbox(frame, height=height, exportselection=False, bg=PAL["card"], fg=PAL["text"],
                        selectbackground=PAL["select"], selectforeground=PAL["text"], borderwidth=0,
                        highlightthickness=0, activestyle="none")
        lb.pack(fill="x", padx=6, pady=4)
        return lb


class AddDeviceDialog(Dialog):
    def __init__(self, app: App):
        super().__init__(app, "Add a device", "Get your PC, laptop or Raspberry Pi syncing too.", "820x560")
        tk = self.tk
        code = app.config().code
        inner, row = app.card(self.page, "On the other computer", PAL["blue"])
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
            r = tk.Frame(inner, bg=PAL["card"])
            r.pack(fill="x", pady=3)
            tk.Label(r, text=n, bg=PAL["card"], fg=PAL["cyan"], font=app.f_bold, width=3, anchor="nw").pack(side="left")
            tk.Label(r, text=text, bg=PAL["card"], fg=PAL["text"], justify="left", anchor="w", wraplength=700).pack(side="left", fill="x")
        r = tk.Frame(inner, bg=PAL["card"])
        r.pack(fill="x", pady=(6, 2), padx=(30, 0))
        tk.Label(r, text=code, bg=PAL["select"], fg=PAL["cyan"], font=app.f_code, padx=12, pady=6).pack(side="left")
        Button(r, "Copy code", app.copy_code, "primary", app.f_bold).pack(side="left", padx=10)
        self.label(inner, "4.  Search for the same games there and keep the same names. Within a minute it "
                          "shows up in this window under Other devices.", pady=(10, 2))
        self.label(inner, "If it doesn't appear: both computers must be on the same wifi, and on Windows "
                          "the network must be set to Private. You can also use Connect to a vault by "
                          "address… with the other computer's IP address (its setup prints it).",
                   fg=PAL["muted"], pady=(6, 4))
        Button(row, "Show the savesync files", lambda: open_path(app.home)).pack(side="left")
        Button(self.buttons, "Done", self.win.destroy, "primary", app.f_bold).pack(side="right")


class AddGameDialog(Dialog):
    def __init__(self, app: App):
        super().__init__(app, "Add a game", "Search, pick the game, check its save folder, done.", "820x640")
        tk = self.tk
        self.gf = ss.load_gamefinder()
        self.games, self.cands, self.known = [], [], []
        self.chosen_folder = None

        inner, _ = app.card(self.page, "\U0001F50D  Search for a game on this computer", PAL["blue"])
        srow = tk.Frame(inner, bg=PAL["card"])
        srow.pack(fill="x", pady=(8, 0))
        self.term = tk.StringVar()
        entry = app.ttk.Entry(srow, textvariable=self.term, font=app.f_h2)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda e: self.search())
        entry.focus_set()
        Button(srow, "Search", self.search, "primary", app.f_bold).pack(side="left", padx=(8, 0))
        self.hint = self.label(inner, "Type part of the name, like “morrowind” or “stardew”.",
                               fg=PAL["muted"], pady=(6, 0))

        inner, _ = app.card(self.page, "1.  Pick the game", PAL["green"])
        self.game_list = self.listbox(inner, 5)
        self.game_list.bind("<<ListboxSelect>>", lambda e: self.pick_game())

        inner, frow = app.card(self.page, "2.  Pick the folder with its saves", PAL["amber"])
        self.folder_list = self.listbox(inner, 4)
        self.folder_list.bind("<<ListboxSelect>>", lambda e: setattr(self, "chosen_folder", None))
        self.folder_hint = self.label(inner, "", fg=PAL["muted"], pady=(6, 0))
        Button(frow, "Choose a folder myself…", self.choose_folder).pack(side="left")

        inner, _ = app.card(self.page, "3.  Name it", PAL["purple"])
        nrow = tk.Frame(inner, bg=PAL["card"])
        nrow.pack(fill="x", pady=(8, 0))
        self.name = tk.StringVar()
        app.ttk.Entry(nrow, textvariable=self.name, width=28, font=app.f_bold).pack(side="left")
        self.known_label = tk.Label(nrow, text="Use the same name on every device so they sync together.",
                                    bg=PAL["card"], fg=PAL["muted"], font=app.f_small)
        self.known_label.pack(side="left", padx=10)

        Button(self.buttons, "Add this game", self.add, "primary", app.f_bold).pack(side="right")
        Button(self.buttons, "Cancel", self.win.destroy).pack(side="right", padx=8)

        def got_known(names):
            self.known = names
            if names and self.known_label.winfo_exists():
                self.known_label.configure(text="Names your other devices use: " + ", ".join(names))
        app.bg(lambda: ss.known_game_names(app.config()), got_known, lambda e: None)

    def search(self):
        term = self.term.get().strip()
        if len(self.gf.norm(term)) < 2:
            self.hint.configure(text="Type at least two letters of the game's name.")
            return
        self.game_list.delete(0, "end")
        self.folder_list.delete(0, "end")
        self.hint.configure(text="Searching…")

        def run():
            self.gf._INDEX = None   # look at the disk again
            return self.gf.search_games(term)

        def show(games):
            if not self.win.winfo_exists():
                return
            self.games = games
            for g in games:
                self.game_list.insert("end", f"  {g.name}    [{g.source}]")
            if games:
                self.hint.configure(text=f"{len(games)} match{'es' if len(games) != 1 else ''}.")
                self.game_list.selection_set(0)
                self.pick_game()
            else:
                self.hint.configure(text=f"No installed games match “{term}”. Try a shorter part of the "
                                         f"name, or choose the folder yourself below.")
        self.app.bg(run, show)

    def pick_game(self):
        sel = self.game_list.curselection()
        if not sel:
            return
        game = self.games[sel[0]]
        self.folder_list.delete(0, "end")
        self.folder_hint.configure(text=f"Looking for {game.name}'s saves…")
        suggestion = ss.slugify(game.name)
        for n in self.known:
            if self.gf.name_match(self.gf.norm(n), "", game.keys) or self.gf.norm(n) == self.gf.norm(suggestion):
                suggestion = n
                break
        self.name.set(suggestion)

        def show(cands):
            if not self.win.winfo_exists():
                return
            self.cands = cands
            self.chosen_folder = None
            for c in cands:
                self.folder_list.insert("end", "  " + c.describe().replace("\n     ", "   —   "))
            if cands:
                self.folder_list.selection_set(0)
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
            self.chosen_folder = Path(path)
            self.folder_list.delete(0, "end")
            self.folder_list.insert("end", "  " + self.gf.pretty(path) + "   —   chosen by you")
            self.folder_list.selection_set(0)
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
            sel = self.folder_list.curselection()
            if not sel or not self.cands:
                return messagebox.showerror("savesync", "Pick a save folder first.", parent=self.win)
            folder = self.cands[sel[0]].path
        cfg = self.app.config()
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

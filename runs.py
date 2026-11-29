"""Tell a game's playthroughs ("runs") apart from its save files.

Nothing here is tied to a game's name. Each reader recognizes a save *format* from the
first bytes of a file and pulls out what identifies the character (name, class or race)
plus a few details worth showing (level, place, in-game day, plugins):

  - TES3 files: OpenMW (.omwsave) and Morrowind (.ess) saves
  - Creation engine headers: Skyrim (LE/SE/AE) and Fallout 4 saves

Saves no reader understands are grouped by folder and by file name, with slot numbers,
dates and words like "autosave" taken out ("Slot 3", "Marie_2024-05-01" and "Marie_auto"
become "Marie"). Saves of the same character in the same folder are one run; a different
name, class/race or folder means a different run. That is a heuristic: two characters with
the same name and class in the same folder look like one run.
"""
from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

IGNORE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
IGNORE_PREFIXES = ("._", ".savesync-")
MAX_SUBRECORD = 4 << 20          # anything bigger isn't a header field we want


@dataclass
class Save:
    rel: str                     # path inside the save folder, with "/"
    mtime: float
    size: int
    name: str = ""               # character name ("" when unknown)
    kind: str = ""               # class or race: what tells two same-named characters apart
    level: int | None = None
    place: str = ""
    day: int | None = None       # in-game day
    desc: str = ""               # the save's own title, if it has one
    plugins: tuple = ()
    char_id: str = ""            # a per-character id the game puts in file names, if any
    known: bool = False          # a reader understood this file


@dataclass
class Run:
    key: tuple
    name: str
    saves: list = field(default_factory=list)

    @property
    def latest(self) -> Save:
        return max(self.saves, key=lambda s: s.mtime)

    @property
    def folder(self) -> str:
        return self.key[0]

    def details(self, sep=" · ") -> str:
        """One line: class, level, where the newest save is, in-game day."""
        s = self.latest
        bits = []
        if s.kind:
            bits.append(s.kind + (f", level {s.level}" if s.level else ""))
        elif s.level:
            bits.append(f"level {s.level}")
        if s.place:
            bits.append(s.place)
        if s.day:
            bits.append(f"day {s.day}")
        if s.char_id and not s.kind:
            bits.append(f"id {s.char_id}")
        return sep.join(bits)


# --------------------------------------------------------------------------- TES3 (OpenMW, Morrowind)

def _clean(text: str, limit=200) -> str:
    """Text read from a save file, headed for a list or the terminal: printable only, short."""
    return "".join(ch for ch in text[:limit] if ch.isprintable()).strip()


def _cstr(b: bytes) -> str:
    return _clean(b.split(b"\0", 1)[0].decode("cp1252", "replace"))


def read_tes3(f, save: Save) -> bool:
    """TES3 save: a TES3 record (masters; Morrowind .ess also has GMDT with the player name
    and cell), then for OpenMW a SAVE record with PLNA/PLCN/PLLE/PLCE/CDAY/DESC/DEPE."""
    if f.read(4) != b"TES3":
        return False
    f.seek(0)
    masters, depends, found = [], [], False
    for _ in range(64):                          # header records come first; stop well before the world data
        head = f.read(16)
        if len(head) < 16:
            break
        tag, size = head[:4], struct.unpack("<I", head[4:8])[0]
        end = f.tell() + size
        if tag not in (b"TES3", b"SAVE"):
            if found:
                break
            f.seek(end)
            continue
        while f.tell() + 8 <= end:
            sub, n = f.read(4), struct.unpack("<I", f.read(4))[0]
            if n > MAX_SUBRECORD or sub == b"SCRN":   # the screenshot: skip it without reading
                f.seek(f.tell() + n)
                continue
            d = f.read(n)
            if sub == b"MAST":
                masters.append(_cstr(d))
            elif sub == b"GMDT" and len(d) >= 124:    # Morrowind .ess
                save.place = save.place or _cstr(d[24:88])
                save.name = save.name or _cstr(d[92:124])
                found = True
            elif sub == b"PLNA":
                save.name, found = _cstr(d), True
            elif sub == b"PLCN":
                save.kind = _cstr(d)
            elif sub == b"PLLE" and len(d) >= 4:
                save.level = struct.unpack("<i", d[:4])[0]
            elif sub == b"PLCE":
                save.place = _cstr(d)
            elif sub == b"CDAY" and len(d) >= 4:
                save.day = struct.unpack("<i", d[:4])[0]
            elif sub == b"DESC":
                save.desc = _cstr(d)
            elif sub == b"DEPE":
                depends.append(_cstr(d))
        f.seek(end)
        if tag == b"SAVE":
            break
    save.plugins = tuple(depends or masters)
    return found


# --------------------------------------------------------------------------- Creation engine (Skyrim, Fallout 4)

CREATION_MAGIC = (b"TESV_SAVEGAME", b"FO4_SAVEGAME")


def read_creation(f, save: Save) -> bool:
    """Skyrim / Fallout 4 save header: magic, u32 header size, u32 version, u32 save number,
    then length-prefixed strings name, (u32 level), location, game date, race."""
    head = f.read(16)
    magic = next((m for m in CREATION_MAGIC if head.startswith(m)), None)
    if magic is None:
        return False
    f.seek(len(magic))

    def u32():
        return struct.unpack("<I", f.read(4))[0]

    def wstr():
        n = struct.unpack("<H", f.read(2))[0]
        return _clean(f.read(n).decode("utf-8", "replace"))
    try:
        u32(), u32(), u32()                      # header size, version, save number
        save.name = wstr()
        save.level = u32()
        save.place = wstr()
        date = wstr()
        race = wstr()
    except (struct.error, UnicodeDecodeError):
        return False
    m = re.search(r"(\d+)", date or "")
    save.day = int(m.group(1)) if m and "day" in date.lower() else None
    save.kind = re.sub(r"Race$", "", race)       # "DarkElfRace" -> "DarkElf"
    return bool(save.name)


READERS = (read_tes3, read_creation)


# --------------------------------------------------------------------------- file names

_NOISE = re.compile(r"(?i)(?:auto|quick|exit|manual|hard)?[\s_-]*(?:savegame|saved|save|slot)s?|"
                    r"\b(?:backup|bak|old|copy|auto|quick)\b|"
                    r"\d{4}[-_.]\d{1,2}[-_.]\d{1,2}|\d{1,2}[-_.:]\d{2}(?:[-_.:]\d{2})?|\d+")


def name_from_filename(stem: str) -> str:
    """'Marie_2024-05-01_12-30' -> 'Marie', 'Slot 3' -> '', 'Blue_quicksave2' -> 'Blue'."""
    s = _NOISE.sub(" ", stem.replace("_", " "))
    s = re.sub(r"[\s\-.()\[\]#]+", " ", s).strip()
    return s


_SAVE_ID = re.compile(r"(?i)^(?:auto|quick|exit)?save\d*_([0-9a-f]{8})_")


def _char_id(stem: str) -> str:
    """Skyrim SE / Fallout 4 file names carry the character's id: 'Save12_0A1B2C3D_0_4C79…'."""
    m = _SAVE_ID.match(stem)
    return m.group(1).upper() if m else ""


# --------------------------------------------------------------------------- grouping

def read_save(path: Path, rel: str, st=None) -> Save:
    st = st or path.stat()
    save = Save(rel=rel, mtime=st.st_mtime, size=st.st_size)
    stem = Path(rel).stem
    save.char_id = _char_id(stem)
    try:
        with open(path, "rb") as f:
            for reader in READERS:
                f.seek(0)
                try:
                    if reader(f, save):
                        save.known = True
                        break
                except (OSError, struct.error, ValueError):
                    pass
    except OSError:
        pass
    return save


def _walk(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".savesync", ".")))
        for fn in sorted(filenames):
            if fn in IGNORE_NAMES or fn.startswith(IGNORE_PREFIXES) or fn.startswith("."):
                continue
            p = Path(dirpath) / fn
            yield p, p.relative_to(root).as_posix()


def _display(folder_name: str) -> str:
    """Stardew-style 'Marie_123456789' folder -> 'Marie'."""
    return re.sub(r"[_\-\s]\d{5,}$", "", folder_name) or folder_name


def find_runs(root, entries=None) -> tuple[list[Run], int]:
    """Group the saves under `root` into runs, newest run first.
    `entries` optionally gives the files as (rel, path, stat) instead of walking `root`.
    Returns (runs, files not counted as saves): when some files are understood saves,
    the rest (screenshots, logs, mod-manager files) aren't counted as runs."""
    root = Path(root)
    if entries is None:
        entries = ((rel, p, None) for p, rel in _walk(root))
    saves = []
    for rel, p, st in entries:
        try:
            saves.append(read_save(Path(p), rel, st))
        except OSError:
            continue
    known = [s for s in saves if s.known]
    others = 0
    if known:
        others = len(saves) - len(known)
        saves = known
    runs: dict[tuple, Run] = {}
    for s in saves:
        parts = s.rel.split("/")
        folder = "/".join(parts[:-1])
        if s.known:
            name = s.name or _display(parts[-2] if len(parts) > 1 else "")
            key = (folder, name.casefold(), s.kind.casefold(), s.char_id)
        elif s.char_id:
            name = s.char_id
            key = (folder, "", "", s.char_id)
        elif len(parts) > 1:
            # a folder per character/slot is the most common layout; name it after the folder
            name = _display(parts[0])
            key = (parts[0], "", "", "")
        else:
            name = name_from_filename(Path(parts[-1]).stem)
            key = ("", name.casefold(), "", "")
        run = runs.setdefault(key, Run(key=key, name=name or "Unnamed"))
        run.saves.append(s)
    ordered = sorted(runs.values(), key=lambda r: r.latest.mtime, reverse=True)
    return ordered, others


def describe(root, entries=None) -> list[str]:
    """Plain-text lines for the command line."""
    from datetime import datetime
    runs, others = find_runs(root, entries)
    out = []
    for r in runs:
        when = datetime.fromtimestamp(r.latest.mtime).strftime("%Y-%m-%d %H:%M")
        where = f"  [{r.folder}]" if r.folder and r.folder.casefold() != r.name.casefold() else ""
        out.append(f"{r.name}{where}: {len(r.saves)} save{'s' if len(r.saves) != 1 else ''}, last {when}")
        if r.details():
            out.append(f"    {r.details(', ')}")
    if others:
        out.append(f"(and {others} other files that aren't saves)" if others > 1 else
                   "(and 1 other file that isn't a save)")
    return out

"""OpenMW mod sync for savesync.

The mods themselves are ordinary files, so savesync syncs the mods folder like a
game (only the mod folders the mod list uses). What can't be copied as a file is
the mod list in openmw.cfg: its data= lines are full paths, which differ between a
PC (C:/Users/you/...) and a Mac (/Users/you/...).

So each device turns its openmw.cfg mod list into a portable form, with mod folders
written relative to the mods folder and the base game's Data Files as "base",
and keeps it in MODLIST_NAME at the top of the mods folder. That file syncs like
any other. When a newer one arrives, the device writes it back into its own
openmw.cfg with its own paths, after keeping a backup of the old openmw.cfg.
Only the mod list lines (data=, fallback-archive=, content=, groundcover=)
are changed; everything else in openmw.cfg stays as it is.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

MODLIST_NAME = "savesync-openmw-modlist.json"
MANAGED_KEYS = ("data", "fallback-archive", "content", "groundcover")
STATE_NAME = "openmw-mods-state.json"
KEEP_CFG_BACKUPS = 10

log = logging.getLogger("savesync")


# --------------------------------------------------------------------------- openmw.cfg

def default_cfg_path() -> Path:
    if os.environ.get("SAVESYNC_OPENMW_CFG"):         # tests, or an unusual OpenMW install
        return Path(os.environ["SAVESYNC_OPENMW_CFG"])
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / "openmw" / "openmw.cfg"
    if os.name == "nt":
        return Path.home() / "Documents" / "My Games" / "OpenMW" / "openmw.cfg"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "openmw" / "openmw.cfg"


def unquote(value: str) -> str:
    """openmw.cfg paths are "quoted", with & escaping the next character."""
    value = value.strip()
    if not value.startswith('"'):
        return value
    out, i = [], 1
    while i < len(value):
        c = value[i]
        if c == "&" and i + 1 < len(value):
            out.append(value[i + 1])
            i += 2
            continue
        if c == '"':
            break
        out.append(c)
        i += 1
    return "".join(out)


def quote(path: str) -> str:
    return '"' + path.replace("&", "&&").replace('"', '&"') + '"'


def read_lines(path: Path):
    return path.read_text("utf-8", errors="surrogateescape").splitlines()


def split_line(line: str):
    """(key, value) for a key=value line, else (None, None)."""
    s = line.strip()
    if not s or s.startswith("#") or "=" not in s:
        return None, None
    key, value = s.split("=", 1)
    return key.strip(), value


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def is_base_game(path: Path) -> bool:
    """The base game's Data Files folder: the one holding Morrowind.esm."""
    try:
        return any(n.lower() == "morrowind.esm" for n in os.listdir(path))
    except OSError:
        return False


def data_dirs(lines):
    return [unquote(v) for k, v in map(split_line, lines) if k == "data"]


def portable(lines, mods_root: Path, base) -> dict:
    """The mod list in openmw.cfg, with paths that mean the same thing on every device."""
    out = {k: [] for k in MANAGED_KEYS}
    root = _norm(mods_root)
    for line in lines:
        key, value = split_line(line)
        if key not in MANAGED_KEYS:
            continue
        if key != "data":
            out[key].append(value.strip())
            continue
        raw = unquote(value)
        p = Path(raw)
        if raw.startswith("?") or not p.is_absolute():
            out["data"].append({"token": raw})        # ?userdata?... or relative: same text everywhere
        elif (base and _norm(p) == _norm(base)) or is_base_game(p):
            out["data"].append({"base": True})
        elif _norm(p) == root or _norm(p).startswith(root + os.sep):
            rel = os.path.relpath(os.path.normpath(raw), os.path.normpath(str(mods_root)))
            out["data"].append({"mods": Path(rel).as_posix()})
        else:
            out["data"].append({"path": raw})         # outside the mods folder: only kept where it exists
    return out


def list_hash(port) -> str:
    return hashlib.sha256(json.dumps(port, sort_keys=True).encode()).hexdigest()


def safe_value(value) -> bool:
    """A string from the shared list that may go into openmw.cfg as one value: no line breaks."""
    return isinstance(value, str) and value and not any(c in value for c in "\r\n\0")


def safe_rel(rel) -> bool:
    """A mod folder name from the shared list: a plain relative path inside the mods folder."""
    return (safe_value(rel) and "\\" not in rel and ":" not in rel
            and all(part not in ("", ".", "..") for part in rel.split("/")))


def local_lines(port, mods_root: Path, base):
    """Turn a portable mod list back into (key, value) lines for this device.
    Returns (lines, problems). Entries that could put something odd in openmw.cfg are left out."""
    lines, problems = [], []
    for e in port.get("data", []):
        if "mods" in e:
            if not safe_rel(e["mods"]):
                log.warning("OpenMW mods: leaving out a mod folder with an unsafe name: %r", str(e["mods"])[:80])
                continue
            lines.append(("data", quote(str(mods_root.joinpath(*e["mods"].split("/"))))))
        elif e.get("base"):
            if not base:
                problems.append("this device doesn't know where the base game's Data Files are")
                continue
            lines.append(("data", quote(str(base))))
        elif "token" in e:
            if safe_value(e["token"]):
                lines.append(("data", quote(e["token"])))
        elif "path" in e:
            if safe_value(e["path"]) and Path(e["path"]).is_dir():
                lines.append(("data", quote(e["path"])))
            else:
                log.warning("OpenMW mods: leaving out %s (it's outside the mods folder and isn't on "
                            "this device)", str(e.get("path"))[:80])
    for key in MANAGED_KEYS[1:]:
        lines += [(key, v) for v in port.get(key, []) if safe_value(v)]
    return lines, problems


def rewrite_cfg(cfg_path: Path, new_lines):
    """Replace the mod list lines in openmw.cfg, keeping everything else where it was.
    Returns the backup of the old file (or None if there was none)."""
    old = read_lines(cfg_path) if cfg_path.exists() else []
    by_key = {}
    for k, v in new_lines:
        by_key.setdefault(k, []).append(f"{k}={v}")
    out, placed = [], set()
    for line in old:
        key, _ = split_line(line)
        if key in MANAGED_KEYS:
            if key not in placed:
                out += by_key.get(key, [])
                placed.add(key)
            continue
        out.append(line)
    for key in MANAGED_KEYS:
        if key not in placed:
            out += by_key.get(key, [])
    backup = None
    if cfg_path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = cfg_path.with_name(f"{cfg_path.name}.savesync-{stamp}.bak")
        backup.write_bytes(cfg_path.read_bytes())
        olds = sorted(cfg_path.parent.glob(f"{cfg_path.name}.savesync-*.bak"))
        for p in olds[:-KEEP_CFG_BACKUPS]:
            p.unlink()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_name(cfg_path.name + ".savesync-tmp")
    tmp.write_text("\n".join(out) + "\n", "utf-8", errors="surrogateescape")
    os.replace(tmp, cfg_path)
    return backup


# --------------------------------------------------------------------------- the shared list file

def read_shared(mods_root: Path):
    try:
        data = json.loads((mods_root / MODLIST_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    port = data.get("list") if isinstance(data, dict) else None
    if not isinstance(port, dict) or not isinstance(port.get("data"), list):
        return None
    port["data"] = [e for e in port["data"] if isinstance(e, dict)]
    return data


def scope_from(mods_root: Path):
    """The mod folders the shared mod list uses (relative to the mods folder)."""
    data = read_shared(mods_root)
    if not data:
        return []
    return [e["mods"] for e in data["list"]["data"] if safe_rel(e.get("mods"))]


def count_files(path: Path) -> int:
    n = 0
    for _, _, files in os.walk(path):
        n += len(files)
    return n


def write_shared(mods_root: Path, port, device_name: str):
    counts = {e["mods"]: count_files(mods_root.joinpath(*e["mods"].split("/")))
              for e in port["data"] if "mods" in e}
    data = {"version": 1, "from": device_name, "updated": time.time(), "list": port, "files": counts}
    mods_root.mkdir(parents=True, exist_ok=True)
    tmp = mods_root / f".savesync-tmp-{MODLIST_NAME}"
    tmp.write_text(json.dumps(data, indent=1) + "\n", "utf-8")
    os.replace(tmp, mods_root / MODLIST_NAME)


# --------------------------------------------------------------------------- keeping them in step

class Settings:
    def __init__(self, cfg):
        o = cfg.openmw or {}
        self.game = o.get("game")
        self.cfg_path = Path(o["cfg"]).expanduser() if o.get("cfg") else default_cfg_path()
        self.mods_root = cfg.games[self.game].root if self.game in cfg.games else None
        self.base = Path(o["base"]).expanduser() if o.get("base") else None


def load_state(home: Path):
    try:
        return json.loads((home / STATE_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(home: Path, state):
    (home / STATE_NAME).write_text(json.dumps(state), "utf-8")


def missing_mods(port, mods_root: Path, counts):
    """Mod folders the list needs that haven't arrived yet. Folders that were empty on the
    device that made the list are just created."""
    missing = []
    for e in port["data"]:
        if "mods" not in e:
            continue
        p = mods_root.joinpath(*e["mods"].split("/"))
        if p.is_dir():
            continue
        if counts.get(e["mods"]) == 0:
            p.mkdir(parents=True, exist_ok=True)
            continue
        missing.append(e["mods"])
    return missing


def tick(cfg, device_name: str, _last=[None]):
    """Run often (every few seconds): pass mod list changes between openmw.cfg and the
    shared list file. Returns a short description of what it did, or None."""
    if not cfg.openmw:
        return None
    s = Settings(cfg)
    if s.mods_root is None or not s.cfg_path.exists():
        return None
    lines = read_lines(s.cfg_path)
    mine = portable(lines, s.mods_root, s.base)
    shared = read_shared(s.mods_root)
    state = load_state(cfg.home)
    lh = list_hash(mine)

    def remember(local_hash, shared_hash):
        save_state(cfg.home, {"local": local_hash, "shared": shared_hash, "follow": True})

    if shared is None:
        # Nothing shared yet. Only a device that already has mods starts the list, so a fresh
        # device can't replace the real list with its empty one.
        if state.get("follow") and any("mods" in e for e in mine["data"]):
            write_shared(s.mods_root, mine, device_name)
            remember(lh, lh)
            return f"shared this device's mod list ({len(mine['content'])} plugins)"
        return None

    sh = list_hash(shared["list"])
    if sh == lh:
        if state.get("local") != lh or state.get("shared") != sh or not state.get("follow"):
            remember(lh, sh)
        return None
    local_changed = state.get("local") != lh
    shared_changed = state.get("shared") != sh
    if not local_changed and not shared_changed:
        return None   # already applied; the rest (e.g. a folder this device lacks) can't map here
    if local_changed and state.get("follow") and not shared_changed:
        write_shared(s.mods_root, mine, device_name)
        remember(lh, lh)
        return f"shared a changed mod list ({len(mine['content'])} plugins)"
    if local_changed and shared_changed and state.get("follow"):
        # Changed on both sides since they last agreed: the newer one wins.
        if s.cfg_path.stat().st_mtime > (s.mods_root / MODLIST_NAME).stat().st_mtime:
            write_shared(s.mods_root, mine, device_name)
            remember(lh, lh)
            return "mod list changed on two devices; kept this device's newer one"

    missing = missing_mods(shared["list"], s.mods_root, shared.get("files") or {})
    if missing:
        msg = f"waiting for {len(missing)} mod folder(s) to arrive before updating openmw.cfg"
        if _last[0] != msg:
            log.info("OpenMW mods: %s (e.g. %s)", msg, missing[0])
            _last[0] = msg
        return None
    new_lines, problems = local_lines(shared["list"], s.mods_root, s.base)
    if problems:
        msg = "; ".join(problems)
        if _last[0] != msg:
            log.warning("OpenMW mods: can't update openmw.cfg: %s. Run `openmw-mods setup --base "
                        "\"<Morrowind Data Files folder>\"`", msg)
            _last[0] = msg
        return None
    backup = rewrite_cfg(s.cfg_path, new_lines)
    _last[0] = None
    remember(list_hash(portable(read_lines(s.cfg_path), s.mods_root, s.base)), sh)
    who = str(shared.get("from") or "another device")[:64]
    return (f"updated openmw.cfg with the mod list from {who} ({len(shared['list']['content'])} plugins)"
            + (f"; the old one is kept as {backup.name}" if backup else ""))


def guess_mods_root(lines, base):
    """The folder holding this device's mods: the common parent of its mod folders."""
    dirs = []
    for raw in data_dirs(lines):
        p = Path(raw)
        if raw.startswith("?") or not p.is_absolute():
            continue
        if (base and _norm(p) == _norm(base)) or is_base_game(p):
            continue
        dirs.append(os.path.normpath(raw))
    if not dirs:
        return None
    try:
        common = Path(os.path.commonpath(dirs))
    except ValueError:      # different drives
        return None
    if len(set(map(_norm, dirs))) == 1:
        common = common.parent          # one mod: its parent is the mods folder
    if _norm(common) in (_norm(Path.home()), _norm(Path(common.anchor))) or len(common.parts) < 3:
        return None
    return common


def guess_base(lines):
    for raw in data_dirs(lines):
        p = Path(raw)
        if p.is_absolute() and is_base_game(p):
            return p
    return None

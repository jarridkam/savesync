"""Find installed games and the folders where they keep their saves.

Nothing here knows about any particular game. It looks at what's installed
(apps, Steam and Epic libraries, Windows' list of installed programs, ~/Games),
then searches the places games usually write data (Application Support,
AppData, Documents, Saved Games, ~/.config, Steam Cloud folders, the game's
own folder) for folders that match the game's name and look like saves.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import sys
import time
from pathlib import Path

IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"

SAVE_EXTS = {".sav", ".save", ".savegame", ".sv", ".srm", ".state", ".omwsave", ".ess", ".fos",
             ".sl2", ".dsv", ".mcr", ".sgm", ".rsav", ".dat0"}
# folders that never hold saves, skipped while searching
JUNK = {"cache", "caches", "logs", "log", "crashes", "crashdumps", "crashreports", "shadercache",
        "gpucache", "codecache", "webcache", "cef", "temp", "tmp", "screenshots", "httpcache",
        "blobstorage", "localstorage", "indexeddb", "dawncache", "grshadercache", "graphitedawncache",
        "nodemodules", "frameworks", "plugins", "resources", "mods", "workshop", "shaders",
        "steamapps", "depotcache", "appcache", "htmlcache", "dumps", "telemetry", "analytics"}
# folder names too general to count as "this game's folder"
GENERIC = {"games", "game", "steam", "data", "save", "saves", "users", "user", "common", "documents",
           "mygames", "local", "roaming", "locallow", "appdata", "savedgames", "library", "config",
           "applicationsupport", "microsoft", "apple", "google", "default", "settings", "profiles",
           "profile", "backup", "backups", "app", "application", "launcher", "content", "home"}
STOPWORDS = {"the", "of", "and", "a", "an", "edition", "goty", "definitive", "complete", "enhanced",
             "remastered", "directors", "cut", "for", "mac", "macos", "windows", "pc"}
NON_GAMES = re.compile(r"redistributable|runtime|proton|steamworks|directx|vc\+\+|visual c|\.net|"
                       r"driver|sdk|update for|hotfix", re.I)
MAX_DIRS_PER_ROOT = 20000


# --------------------------------------------------------------------------- helpers

def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def words(s: str):
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)      # StardewValley -> Stardew Valley
    return [w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in STOPWORDS]


SAVE_DIR_RE = re.compile(r"[a-z0-9]{0,10}(save|saves|savegame|savegames|savedata|savefiles|saved|savedgames|sav)")


def is_save_word(n: str) -> bool:
    """Folder names like Saves, SaveGames, Saved Games, SaveData, PlayerSaves (normalized)."""
    return bool(SAVE_DIR_RE.fullmatch(n))


def pretty(path) -> str:
    p = str(path)
    home = str(Path.home())
    return "~" + p[len(home):] if p.startswith(home + os.sep) else p


def ago(ts: float) -> str:
    d = max(0, time.time() - ts)
    for unit, sec in (("year", 31536000), ("month", 2592000), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if d >= sec:
            n = int(d // sec)
            return f"{n} {unit}{'s' if n > 1 else ''} ago"
    return "just now"


def documents_dir() -> Path:
    """The real Documents folder (OneDrive often moves it on Windows)."""
    if IS_WIN:
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / "Documents"


def listdirs(path: Path):
    try:
        with os.scandir(path) as it:
            return [Path(e.path) for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


class Game:
    def __init__(self, name, source, install=None, bundle_id=None, steam_appid=None, is_game=False):
        self.name = name
        self.source = source
        self.install = Path(install) if install else None
        self.bundle_id = bundle_id
        self.steam_appid = steam_appid
        self.is_game = is_game
        self.keys = set()
        self._add_key(name)
        if self.install:
            self._add_key(self.install.stem)
        if bundle_id:
            parts = bundle_id.split(".")
            self._add_key(parts[-1])
            if len(parts) >= 2 and norm(parts[-2]) not in GENERIC and parts[-2] not in ("com", "org", "net", "io"):
                self.keys.add(norm(parts[-2]) + "|" + norm(parts[-1]))  # publisher|game, checked as a path

    def _add_key(self, text):
        n = norm(text)
        if len(n) >= 3 and n not in GENERIC:
            self.keys.add(n)
        w = words(text)
        if len(w) > 1:  # single words only count as an exact folder name: "Project Zomboid" -> "Zomboid"
            for word in w:
                if len(word) >= 6 and word not in GENERIC:
                    self.keys.add("=" + word)

    def __repr__(self):
        return f"Game({self.name!r}, {self.source})"


# --------------------------------------------------------------------------- installed games

def steam_roots():
    h = Path.home()
    roots = []
    if IS_MAC:
        roots.append(h / "Library" / "Application Support" / "Steam")
    elif IS_WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                roots.append(Path(winreg.QueryValueEx(k, "SteamPath")[0]))
        except OSError:
            pass
        roots.append(Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam")
    else:
        roots += [h / ".steam" / "steam", h / ".local" / "share" / "Steam",
                  h / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam"]
    seen, out = set(), []
    for r in roots:
        if r.is_dir() and os.path.realpath(r) not in seen:
            seen.add(os.path.realpath(r))
            out.append(r)
    return out


def _vdf_pairs(text):
    return re.findall(r'"([^"]+)"\s+"([^"]*)"', text)


def steam_games():
    games = []
    for root in steam_roots():
        libraries = {root}
        try:
            vdf = (root / "steamapps" / "libraryfolders.vdf").read_text("utf-8", "replace")
            libraries.update(Path(v.replace("\\\\", "\\")) for k, v in _vdf_pairs(vdf) if k == "path")
        except OSError:
            pass
        for lib in libraries:
            apps = lib / "steamapps"
            try:
                manifests = list(apps.glob("appmanifest_*.acf"))
            except OSError:
                continue
            for m in manifests:
                try:
                    kv = dict(_vdf_pairs(m.read_text("utf-8", "replace")))
                except OSError:
                    continue
                name = kv.get("name", "")
                if not name or NON_GAMES.search(name):
                    continue
                install = apps / "common" / kv.get("installdir", "") if kv.get("installdir") else None
                games.append(Game(name, "Steam", install, steam_appid=kv.get("appid"), is_game=True))
    return games


def mac_apps():
    games = []
    places = [Path("/Applications"), Path.home() / "Applications"]
    apps = []
    for place in places:
        for p in listdirs(place):
            if p.suffix == ".app":
                apps.append(p)
            else:  # one level of folders, e.g. /Applications/Games
                apps += [q for q in listdirs(p) if q.suffix == ".app"]
    for app in apps:
        info = {}
        try:
            with open(app / "Contents" / "Info.plist", "rb") as f:
                info = plistlib.load(f)
        except Exception:
            pass
        name = info.get("CFBundleDisplayName") or info.get("CFBundleName") or app.stem
        is_game = "games" in str(info.get("LSApplicationCategoryType", "")).lower()
        games.append(Game(app.stem if len(app.stem) >= len(str(name)) else str(name), "app", app,
                          bundle_id=info.get("CFBundleIdentifier"), is_game=is_game))
    return games


def windows_programs():
    games = []
    try:
        import winreg
    except ImportError:
        return games
    hives = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")]
    for hive, path in hives:
        try:
            root = winreg.OpenKey(hive, path)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as k:
                        vals = {}
                        for name in ("DisplayName", "InstallLocation", "SystemComponent", "ParentKeyName"):
                            try:
                                vals[name] = winreg.QueryValueEx(k, name)[0]
                            except OSError:
                                pass
                except OSError:
                    continue
                name = vals.get("DisplayName")
                if not name or vals.get("SystemComponent") == 1 or vals.get("ParentKeyName") or NON_GAMES.search(name):
                    continue
                games.append(Game(name, "installed", vals.get("InstallLocation") or None))
    return games


def epic_games():
    games = []
    base = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
    for item in base.glob("*.item") if base.is_dir() else []:
        try:
            d = json.loads(item.read_text("utf-8"))
            games.append(Game(d["DisplayName"], "Epic", d.get("InstallLocation"), is_game=True))
        except (OSError, ValueError, KeyError):
            continue
    return games


def linux_desktop_entries():
    games = []
    places = [Path.home() / ".local" / "share" / "applications", Path("/usr/share/applications"),
              Path("/var/lib/flatpak/exports/share/applications"),
              Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "applications"]
    for place in places:
        for f in place.glob("*.desktop") if place.is_dir() else []:
            try:
                text = f.read_text("utf-8", "replace")
            except OSError:
                continue
            m = re.search(r"^Name=(.+)$", text, re.M)
            if m:
                cats = re.search(r"^Categories=(.*)$", text, re.M)
                games.append(Game(m.group(1).strip(), "app", bundle_id=f.stem,
                                  is_game=bool(cats and "Game" in cats.group(1))))
    return games


def games_folders():
    return [Game(p.name, "folder", p) for p in listdirs(Path.home() / "Games") if not p.name.startswith(".")]


def installed_games():
    found = steam_games() + games_folders()
    if IS_MAC:
        found += mac_apps()
    elif IS_WIN:
        found += windows_programs() + epic_games()
    else:
        found += linux_desktop_entries()
    # merge duplicates (e.g. a Steam game that's also an .app)
    merged = {}
    for g in found:
        k = norm(g.name)
        if k in merged:
            m = merged[k]
            m.keys |= g.keys
            m.is_game = m.is_game or g.is_game
            m.steam_appid = m.steam_appid or g.steam_appid
            m.bundle_id = m.bundle_id or g.bundle_id
            m.install = m.install or g.install
            if g.source == "Steam":
                m.source = "Steam"
        else:
            merged[k] = g
    return list(merged.values())


# --------------------------------------------------------------------------- where games write data

def data_roots():
    """(folder, how deep to look) for the places games usually write saves."""
    h = Path.home()
    docs = documents_dir()
    roots = [(docs, 3), (docs / "My Games", 2), (h / "Saved Games", 2), (h, 1)]
    if IS_MAC:
        roots += [(h / "Library" / "Application Support", 3), (h / ".config", 2), (h / ".local" / "share", 2)]
    elif IS_WIN:
        for var in ("APPDATA", "LOCALAPPDATA"):
            if os.environ.get(var):
                roots.append((Path(os.environ[var]), 3))
        roots.append((h / "AppData" / "LocalLow", 3))
        if os.environ.get("PUBLIC"):
            roots.append((Path(os.environ["PUBLIC"]) / "Documents", 3))
    else:
        roots += [(h / ".local" / "share", 3), (h / ".config", 3), (h / ".var" / "app", 4)]
    seen, out = set(), []
    for path, depth in roots:
        real = os.path.realpath(path)
        if path.is_dir() and real not in seen:
            seen.add(real)
            out.append((path, depth))
    return out


_INDEX = None


def data_index():
    """Every folder under the data roots, as (path, normalized name, normalized parent name)."""
    global _INDEX
    if _INDEX is not None:
        return _INDEX
    index = []
    for root, depth in data_roots():
        stack = [(root, 0)]
        count = 0
        while stack and count < MAX_DIRS_PER_ROOT:
            path, d = stack.pop()
            if d >= depth:
                continue
            for sub in listdirs(path):
                n = norm(sub.name)
                if sub.name.startswith(".") or n in JUNK or not n:
                    continue
                count += 1
                index.append((sub, n, norm(path.name)))
                stack.append((sub, d + 1))
    _INDEX = index
    return index


def name_match(dir_norm: str, parent_norm: str, keys) -> int:
    """How well a folder name matches a game: 3 exact, 2 close, 0 not at all."""
    if dir_norm in GENERIC or len(dir_norm) < 3:
        return 0
    best = 0
    for k in keys:
        if "|" in k:  # publisher|game from a bundle id
            pub, game = k.split("|", 1)
            if dir_norm == game and parent_norm == pub:
                return 3
            continue
        if k.startswith("="):
            if dir_norm == k[1:]:
                best = max(best, 2)
            continue
        if dir_norm == k:
            return 3
        if (len(dir_norm) >= 5 and dir_norm in k) or (len(k) >= 5 and k in dir_norm):
            best = max(best, 2)
    return best


# --------------------------------------------------------------------------- finding saves

class Candidate:
    def __init__(self, path: Path, why: str, score: int):
        self.path, self.why, self.score = path, why, score
        self.files = 0
        self.size = 0
        self.newest = 0.0
        self.save_files = 0

    def measure(self, limit=5000):
        for dirpath, dirnames, filenames in os.walk(self.path):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if fn.startswith(".") or fn in ("Thumbs.db", "desktop.ini"):
                    continue
                try:
                    st = os.stat(os.path.join(dirpath, fn))
                except OSError:
                    continue
                self.files += 1
                self.size += st.st_size
                self.newest = max(self.newest, st.st_mtime)
                if Path(fn).suffix.lower() in SAVE_EXTS:
                    self.save_files += 1
                if self.files >= limit:
                    return

    def describe(self):
        size = self.size / 1e6
        size_s = f"{size:.1f} MB" if size >= 0.1 else f"{max(1, self.size // 1000)} KB"
        when = f", last changed {ago(self.newest)}" if self.newest else ""
        return f"{pretty(self.path)}\n     {self.files} files, {size_s}{when} ({self.why})"


def save_dirs_within(base: Path, max_depth=4, require_save_word=False):
    """Folders inside `base` that look like where saves go."""
    named = []
    save_file_dirs = []
    stack = [(base, 0)]
    visited = 0
    while stack and visited < 3000:
        path, d = stack.pop()
        visited += 1
        n = norm(path.name)
        if path != base and is_save_word(n):
            named.append(path)
            continue  # don't look for saves inside a saves folder
        try:
            entries = list(os.scandir(path))
        except OSError:
            continue
        if any(e.is_file() and Path(e.name).suffix.lower() in SAVE_EXTS for e in entries):
            save_file_dirs.append(path)
        if d < max_depth:
            for e in entries:
                if e.is_dir(follow_symlinks=False) and not e.name.startswith(".") and norm(e.name) not in JUNK:
                    stack.append((Path(e.path), d + 1))
    out = [(p, f"folder named '{p.name}'", 40) for p in named]
    if not named and save_file_dirs:
        common = Path(os.path.commonpath([str(p) for p in save_file_dirs]))
        exts = sorted({Path(f).suffix for p in save_file_dirs for f in os.listdir(p)
                       if Path(f).suffix.lower() in SAVE_EXTS})
        out.append((common, f"has {', '.join(exts)} files", 30))
    if not out and is_save_word(norm(base.name)):
        out.append((base, f"folder named '{base.name}'", 40))
    if not out and not require_save_word:
        out.append((base, "game's data folder", 5))
    return out


def steam_cloud_hints(appid: str):
    """Folders (relative to some base folder) that Steam Cloud says this game saves into.

    Steam keeps a list of every cloud-synced file in userdata/<user>/<appid>/remotecache.vdf.
    """
    hints = set()
    for root in steam_roots():
        for user in listdirs(root / "userdata"):
            try:
                text = (user / appid / "remotecache.vdf").read_text("utf-8", "replace")
            except OSError:
                continue
            files = [f for f in re.findall(r'^\s*"([^"]+/[^"]+)"\s*$', text, re.M)]
            dirs = {f.rsplit("/", 1)[0] for f in files}
            if not dirs:
                continue
            common = os.path.commonpath(list(dirs)).replace("\\", "/")
            parts = common.split("/")
            for i, part in enumerate(parts):       # cut at the saves folder: .../SaveData/<id> -> .../SaveData
                if is_save_word(norm(part)):
                    parts = parts[:i + 1]
                    break
            if parts and parts != [""]:
                hints.add("/".join(parts))
    return sorted(hints)


def hint_bases(game: Game):
    """Every folder a Steam Cloud path might be relative to on this OS."""
    h = Path.home()
    bases = [h, documents_dir()]
    if IS_MAC:
        bases += [h / "Library" / "Application Support", h / "Library" / "Caches", h / ".local" / "share", h / ".config"]
    elif IS_WIN:
        bases += [Path(os.environ[v]) for v in ("APPDATA", "LOCALAPPDATA", "ProgramData") if os.environ.get(v)]
        bases += [h / "AppData" / "LocalLow", h / "Saved Games"]
    else:
        bases += [h / ".local" / "share", h / ".config"]
    if game.install:
        bases.append(game.install)
    for root in steam_roots():
        bases += [user / game.steam_appid / "remote" for user in listdirs(root / "userdata")]
    return bases


def find_save_folders(game: Game, limit=8):
    """Likely save folders for `game`, best first.

    Also sets game.cloud_hints: where Steam says the saves go, even if none exist here yet.
    """
    found = {}
    game.cloud_hints = []

    def add(path, why, score):
        key = os.path.realpath(path)
        if key not in found or found[key].score < score:
            found[key] = Candidate(Path(path), why, score)

    # 1. folders in the usual data places named after the game
    for path, n, parent in data_index():
        match = name_match(n, parent, game.keys)
        if not match:
            continue
        for p, why, score in save_dirs_within(path):
            add(p, why, score + (20 if match == 3 else 10))

    # 2. Steam Cloud: the exact folder Steam syncs, and Steam's own copy of it
    if game.steam_appid:
        game.cloud_hints = steam_cloud_hints(game.steam_appid)
        for hint in game.cloud_hints:
            for base in hint_bases(game):
                p = base.joinpath(*hint.split("/"))
                if p.is_dir():
                    add(p, "the folder Steam Cloud syncs", 70)
        for root in steam_roots():
            for user in listdirs(root / "userdata"):
                remote = user / game.steam_appid / "remote"
                if remote.is_dir():
                    for p, why, score in save_dirs_within(remote):
                        add(p, "Steam Cloud" + ("" if score <= 5 else f", {why}"), max(score, 30) + 15)

    # 3. sandboxed Mac apps keep data in their container
    if IS_MAC and game.bundle_id:
        data = Path.home() / "Library" / "Containers" / game.bundle_id / "Data"
        for sub in (data / "Library" / "Application Support", data / "Documents"):
            if sub.is_dir():
                for p, why, score in save_dirs_within(sub, require_save_word=False):
                    add(p, why, score + 15)

    # 4. some games save inside their own install folder
    if game.install and game.install.is_dir() and game.install.suffix != ".app":
        for p, why, score in save_dirs_within(game.install, max_depth=3, require_save_word=True):
            add(p, why, score)

    cands = list(found.values())
    # a weak "data folder" guess isn't worth showing if a real save folder sits inside it
    strong = [c for c in cands if c.score > 25]
    cands = [c for c in cands if c.score > 25 or not any(
        os.path.realpath(s.path).startswith(os.path.realpath(c.path) + os.sep) for s in strong)]
    for c in cands:
        c.measure()
        if c.files == 0:
            c.score -= 50
        if c.save_files:
            c.score += 10
        if c.newest and time.time() - c.newest < 30 * 86400:
            c.score += 10
        if c.size > 500e6 or c.files >= 5000:
            c.score -= 40
    cands = [c for c in cands if c.files > 0 and c.score > 10]
    cands.sort(key=lambda c: (-c.score, -c.newest))
    # a folder and its subfolder holding exactly the same files are one choice, not two
    kept = []
    for c in cands:
        cp = os.path.realpath(c.path)
        if not any((c.files, c.size) == (k.files, k.size) and (
                cp.startswith(os.path.realpath(k.path) + os.sep) or
                os.path.realpath(k.path).startswith(cp + os.sep)) for k in kept):
            kept.append(c)
    return kept[:limit]


# --------------------------------------------------------------------------- searching

def search_games(term: str, limit=15):
    """Installed games whose name matches `term`, plus data folders matching it."""
    q = norm(term)
    qwords = words(term)
    if len(q) < 2:
        return []

    def score(name):
        n = norm(name)
        if n == q:
            return 100
        if n.startswith(q):
            return 80
        if q in n:
            return 60
        w = words(name)
        if qwords and all(any(x.startswith(qw) for x in w) for qw in qwords):
            return 50
        return 0

    results = []
    for g in installed_games():
        s = score(g.name)
        if s:
            results.append((s + (10 if g.is_game else 0), g))

    # data folders that match but don't belong to anything installed (e.g. an emulator's folder)
    covered = set()
    for _, g in results:
        covered |= g.keys
    for path, n, parent in data_index():
        if (len(q) >= 3 and len(n) >= 3 and n not in GENERIC and score(path.name) >= 60
                and not name_match(n, parent, covered | {"|"})          # part of a game already listed
                and save_dirs_within(path, max_depth=3, require_save_word=True)):  # and holds saves
            covered.add(n)
            results.append((score(path.name) - 20, Game(path.name, f"saves in {pretty(path.parent)}", path)))
    results.sort(key=lambda r: -r[0])
    return [g for _, g in results[:limit]]

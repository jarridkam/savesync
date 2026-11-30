#!/usr/bin/env python3
"""savesync: keep game save folders in sync between your devices over home wifi.

Run this same script on every device. Devices with the same pairing code find
each other on the local network and swap saves:

  * the newest copy of each file wins,
  * a save deleted on one device is deleted on the others,
  * anything overwritten or deleted is first copied to a backups folder.

Optionally one device hosts a Save Vault: an ordinary folder holding the newest
copy of every save (one subfolder per game) that all the other devices sync
through. The vault can also live on a NAS or shared network drive.

Standard library only, Python 3.8+. See README.md next to this file.

Commands:
  init                 set up this device (prints a pairing code; use --code on the others)
  serve                run in the background and sync whenever saves change
  sync                 sync once, then exit
  status               show this device's setup and the devices/vault it can see
  find [GAME]          search for an installed game, pick it, and sync its saves
  add-game NAME DIR    sync a folder by hand (use the same NAME on every device)
  remove-game NAME
  add-peer HOST        sync with a fixed address too (for when auto-discovery is blocked)
  vault host [DIR]     keep the Save Vault on this device and share it with the others
  vault use DIR        use a vault folder on a network drive / NAS
  vault connect HOST   always sync through the vault at HOST[:PORT] (no auto-discovery needed)
  vault off            stop hosting or using a vault
  openmw-mods setup    also sync OpenMW's mods and mod list (load order) between devices
  install-autostart    start `serve` automatically at login (macOS, Windows, Linux)
  install-shortcut     add a savesync app you can open from Applications / Desktop / Start menu
  uninstall-autostart
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import logging
import logging.handlers
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import openmw_mods  # noqa: E402  (OpenMW mod list sync; lives next to this file)
import runs  # noqa: E402  (tells playthroughs apart in a save folder)

VERSION = 3                # every device must run the same major version
HTTP_PORT = 47821          # TCP: file transfer
DISCOVERY_PORT = 47820     # UDP: finding other devices
MTIME_TOLERANCE = 2.0      # seconds; SD cards (FAT) only keep mtimes to 2 s
SETTLE_SECONDS = 10        # leave files alone while a game may still be writing them
MAX_CLOCK_SKEW = 300       # reject signed messages older or newer than this
MAX_BODY = 256 * 1024 * 1024
CHUNK = 16 * 1024 * 1024   # files bigger than this travel in pieces (needs the "chunks" feature)
FEATURES = ["chunks", "copy"]   # extras on top of VERSION; older devices just don't list them
MIN_CODE_LENGTH = 12       # pairing code characters (new codes have 16)
KDF_ITERATIONS = 100_000   # PBKDF2 rounds turning the pairing code into keys
AUTH_FAILS_PER_MINUTE = 10 # an address gets ignored for a minute after this many bad requests
ANNOUNCE_EVERY = 30
PEER_TIMEOUT = 120
POLL_EVERY = 5
FULL_SYNC_EVERY = 60
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
GAME_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
PEER_ID_RE = re.compile(r"^[0-9a-f-]{8,64}$")
IGNORE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
IGNORE_PREFIXES = ("._", ".savesync-")
LAUNCHD_LABEL = "com.savesync.agent"
VAULT_META = ".savesync-vault.json"
VAULT_README = """This is a savesync Save Vault.

It holds the newest copy of your game saves, one folder per game. Your devices
keep it up to date automatically:

  * a save made on any device shows up here within about 30 seconds,
  * putting a save file here sends it to every device that has that game,
  * deleting a save here deletes it on every device too.

Overwritten and deleted files are kept in the hidden .savesync-backups folder.
Don't rename the game folders; their names must match on every device.
"""

log = logging.getLogger("savesync")
FS_LOCK = threading.RLock()


class SyncError(Exception):
    """Something went wrong with one file or one command; safe to carry on."""


class PeerRefused(SyncError):
    def __init__(self, status, message):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


class PeerUnreachable(Exception):
    """The other device stopped answering (or doesn't trust us); stop syncing with it."""


class PeerBusy(PeerUnreachable):
    """The other device is still scanning a folder; ask again in a while."""


class Scanning(Exception):
    """A folder's first scan (hashing every file) is running in the background."""

    def __init__(self, done, total):
        super().__init__(f"scanning: {done:,} of {total:,} files")
        self.done, self.total = done, total


SLOW_SCAN_BYTES = 64 * 1024 * 1024   # more unhashed data than this: scan in the background


# --------------------------------------------------------------------------- helpers

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sign(key: bytes, *parts: str) -> str:
    return hmac.new(key, "\n".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


_KEY_CACHE = {}


def derive_keys(code: str):
    """Turn a pairing code into (signing key, encryption key).

    PBKDF2 makes guessing the code from captured traffic slow; the salt pins
    the result to this protocol version, so old devices can't half-talk to new ones.
    """
    code = normalize_code(code)
    keys = _KEY_CACHE.get(code)
    if keys is None:
        raw = hashlib.pbkdf2_hmac("sha256", code.encode(), f"savesync-v{VERSION}".encode(), KDF_ITERATIONS, 64)
        keys = _KEY_CACHE[code] = (raw[:32], raw[32:])
    return keys


def seal(enc_key: bytes, nonce: str, data: bytes) -> bytes:
    """Encrypt or decrypt `data` with a SHAKE256 keystream (same call both ways).

    `nonce` must never repeat for one key: callers use a fresh random value per
    message, and the nonce travels inside the signed fields so it can't be swapped.
    """
    if not data:
        return data
    out = bytearray()
    chunk = 4 << 20
    for i in range(0, len(data), chunk):
        piece = data[i:i + chunk]
        stream = hashlib.shake_256(enc_key + nonce.encode() + b"\0" + str(i).encode()).digest(len(piece))
        out += (int.from_bytes(piece, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(piece), "big")
    return bytes(out)


def address_allowed(host: str, allow_public=False) -> bool:
    """savesync only talks to addresses on home networks and VPNs unless told otherwise."""
    if allow_public:
        return True
    try:
        a = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    if isinstance(a, ipaddress.IPv4Address) and a in ipaddress.ip_network("100.64.0.0/10"):
        return True   # Tailscale and other carrier-grade NAT ranges
    return a.is_private or a.is_loopback or a.is_link_local


def clean_text(text, limit=64) -> str:
    """Peer-supplied text headed for the log or the screen: printable, short."""
    return "".join(ch for ch in str(text)[:limit] if ch.isprintable())


class SeenNonces:
    """Remembers message nonces for the clock-skew window so a captured message
    can't be replayed. Shared by the HTTP server and discovery."""

    def __init__(self):
        self.seen = {}
        self.lock = threading.Lock()

    def first_time(self, nonce: str) -> bool:
        now = time.time()
        with self.lock:
            if len(self.seen) > 50_000:
                self.seen = {k: t for k, t in self.seen.items() if t > now}
            if self.seen.get(nonce, 0) > now:
                return False
            self.seen[nonce] = now + 2 * MAX_CLOCK_SKEW
            return True


class FailCounter:
    """Per-address count of rejected requests; too many and the address is ignored for a while."""

    def __init__(self):
        self.fails = {}
        self.lock = threading.Lock()

    def blocked(self, host: str) -> bool:
        with self.lock:
            count, until = self.fails.get(host, (0, 0))
            return count >= AUTH_FAILS_PER_MINUTE and time.time() < until

    def record(self, host: str):
        now = time.time()
        with self.lock:
            if len(self.fails) > 10_000:
                self.fails = {h: v for h, v in self.fails.items() if v[1] > now}
            count, until = self.fails.get(host, (0, 0))
            if now >= until:
                count, until = 0, now + 60
            self.fails[host] = (count + 1, until)


NONCES = SeenNonces()
FAILS = FailCounter()


def rev_of(fingerprint) -> str:
    return sha256_hex(repr(fingerprint).encode())[:16]


def normalize_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())


def format_code(code: str) -> str:
    raw = normalize_code(code)
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def new_code() -> str:
    return format_code("".join(secrets.choice(CODE_ALPHABET) for _ in range(16)))


# Names Windows treats as devices (CON, NUL, COM1, "con.txt"...): opening one opens the
# device, so a peer must never be able to name a file like that. Refused on every OS, since
# such a file could never reach a Windows device anyway.
WIN_DEVICE_RE = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(\.[^/]*)?$")


def ignored(name: str) -> bool:
    return name in IGNORE_NAMES or name.startswith(IGNORE_PREFIXES)


def expand_path(path) -> Path:
    if isinstance(path, Path):
        return path
    return Path(os.path.expandvars(os.path.expanduser(path)))


def savesync_home() -> Path:
    env = os.environ.get("SAVESYNC_HOME")
    return Path(env).expanduser() if env else Path.home() / ".savesync"


def load_gamefinder():
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import gamefinder
    return gamefinder


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64]
    return slug if GAME_NAME_RE.match(slug or "") else "game"


def parse_host_port(text: str, default_port: int):
    """'host', 'host:port' or an IP address -> (host, port). Refuses what can't be an address."""
    text = text.strip()
    host, port = text, default_port
    if text.count(":") > 1 or text.startswith("["):
        raise SyncError(f"'{text}' looks like an IPv6 address; savesync talks IPv4 only. "
                        f"Use the device's IPv4 address (like 192.168.1.20) or its name")
    if text.count(":") == 1:
        host, port_text = text.rsplit(":", 1)
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise SyncError(f"'{port_text}' isn't a port number (1-65535)")
        port = int(port_text)
    if not host or not re.match(r"^[A-Za-z0-9.\-]+$|^[0-9A-Fa-f:.\[\]]+$", host):
        raise SyncError(f"'{text}' isn't an address. Use a name like mypc, or an IP like 192.168.1.20")
    if re.match(r"^[0-9.]+$", host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise SyncError(f"'{host}' isn't a valid IP address")
    return host, port


# --------------------------------------------------------------------------- config

class Config:
    def __init__(self, home: Path):
        self.home = home
        self.path = home / "config.json"
        if not self.path.exists():
            raise SyncError(f"This device isn't set up yet. Run: {Path(sys.argv[0]).name} init")
        data = json.loads(self.path.read_text("utf-8"))
        self.raw = data
        self.device_name = data["device_name"]
        self.device_id = data["device_id"]
        self.code = data["pairing_code"]
        if len(normalize_code(self.code)) < MIN_CODE_LENGTH:
            raise SyncError(f"The pairing code is too short (savesync {VERSION} needs {MIN_CODE_LENGTH}+ "
                            f"characters). Run `init --force` on every device with a new code.")
        self.key, self.enc_key = derive_keys(self.code)
        self.allow_public = bool(data.get("allow_public", False))
        self.port = int(data.get("port", HTTP_PORT))
        self.discovery_port = int(data.get("discovery_port", DISCOVERY_PORT))
        self.peers = list(data.get("peers", []))
        self.keep_backups = int(data.get("keep_backups", 30))
        self.no_backups = set(data.get("no_backups", []))   # games whose overwritten files aren't copied first
        self.openmw = data.get("openmw") or None             # OpenMW mod sync settings, see openmw_mods.py
        self.openmw_game = self.openmw.get("game") if self.openmw else None
        self.games = {}
        for name, path in data.get("games", {}).items():
            if not GAME_NAME_RE.match(name):
                raise SyncError(f"Game name {name!r} may only use letters, digits, '.', '_' and '-'")
            self.games[name] = Folder(name, expand_path(path), self, home / "backups")
        vault = data.get("vault")
        self.vault_mode = vault.get("mode") if vault else None   # "host", "use" or "connect"
        self.vault = Vault(self, vault["path"]) if vault and "path" in vault else None
        self.vault_host = None                                     # (host, port) for "connect"
        if vault and vault.get("mode") == "connect":
            self.vault_host = (vault["host"], int(vault.get("port", HTTP_PORT)))

    @staticmethod
    def write(home: Path, data: dict):
        home.mkdir(parents=True, exist_ok=True)
        path = home / "config.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
        os.replace(tmp, path)


# --------------------------------------------------------------------------- local folders

def real_path(p) -> str:
    """os.path.realpath without the \\\\?\\ prefix Windows leaves on when the file is being
    replaced at that very moment (two syncs writing one folder): with it, the path would
    look like it's on another drive than its own folder."""
    real = os.path.realpath(p)
    if os.name == "nt":
        if real.startswith("\\\\?\\UNC\\"):
            real = "\\" + real[7:]
        elif real.startswith("\\\\?\\"):
            real = real[4:]
    return real


def stage_copy(folder: "Folder", src, dest) -> None:
    """Put a copy of `src` (a file on this device) at `dest`, a temp path inside `folder`.
    Mods are hard-linked when both are on the same disk, so a vault kept on the gaming PC
    doesn't store its mods twice; anything else is copied, since games may rewrite saves
    in place."""
    if folder.game == folder.cfg.openmw_game:
        try:
            os.link(src, dest)
            return
        except OSError:
            pass
    shutil.copyfile(src, dest)


class Folder:
    """One game's save folder (on this device, or inside a vault)."""

    def __init__(self, game: str, root: Path, cfg: Config, backup_root: Path):
        self.game = game
        self.root = root
        self.cfg = cfg
        self.backup_root = backup_root
        self._hashes = None
        self._dirty = False
        self._scan_lock = threading.Lock()   # one scan at a time; others then reuse its hashes
        self.progress = None                 # (files hashed, files total) while a first scan runs
        self._fp = (0.0, None)               # (when, fingerprint): stat-walking 68k files isn't free

    # Hashing a big folder (several GB of mods) takes minutes, so hashes are kept on disk,
    # keyed by path, size and modification time, and only changed files are read again.
    def _cache_path(self) -> Path:
        tag = hashlib.sha256(os.path.normcase(str(self.root)).encode()).hexdigest()[:16]
        return self.cfg.home / "hashes" / f"{self.game}-{tag}.json"

    def _load_hashes(self):
        if self._hashes is not None:
            return
        self._hashes = {}
        try:
            data = json.loads(self._cache_path().read_text("utf-8"))
            for rel, (size, mtime_ns, digest) in data.items():
                self._hashes[(rel, int(size), int(mtime_ns))] = str(digest)
        except (OSError, ValueError, TypeError):
            pass

    def _save_hashes(self, entries):
        if not self._dirty:
            return
        self._dirty = False
        path = self._cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps({rel: [e["size"], e["mtime_ns"], e["sha256"]]
                                       for rel, e in entries.items()}), "utf-8")
            os.replace(tmp, path)
        except OSError as e:
            log.debug("couldn't save hash cache: %s", e)

    def reuse_dirs(self):
        """Folders outside this one that may hold copies of its files: an OpenMW device's
        mod folders from before mod sync was set up, and, for the vault kept on a device
        that plays the same game, that device's own folder (so a mod another device sends
        is linked from here instead of uploaded)."""
        if self.game != self.cfg.openmw_game:
            return []
        dirs = [Path(d) for d in (self.cfg.openmw or {}).get("reuse") or [] if Path(d).is_dir()]
        own = self.cfg.games.get(self.game)
        if own is not None and own.root.is_dir() and os.path.normcase(str(own.root)) != os.path.normcase(str(self.root)):
            dirs.append(own.root)
        return dirs

    def find_copy(self, sha, size, local=None):
        """A file on this device with exactly this content, to copy instead of downloading:
        another file in this folder (a rename) or one in reuse_dirs(). None if there's none."""
        if local is None:
            # No fresh scan (a peer is pushing): the hash cache knows this folder's files
            # without a walk; a stale entry is caught by the size check here and the sha after.
            self._load_hashes()
            # dict() copies in one step; a scan thread may be adding hashes right now
            local = {rel: {"sha256": d} for (rel, s_, _), d in dict(self._hashes).items() if s_ == size}
        for rel, e in local.items():
            if e["sha256"] == sha:
                try:
                    p = self.resolve(rel)
                    if os.stat(p).st_size == size:
                        return p
                except (OSError, SyncError):
                    pass
        dirs = self.reuse_dirs()
        if not dirs:
            return None
        if getattr(self, "_reuse_sizes", None) is None:
            sizes = {}
            for d in dirs:
                for dirpath, dirnames, filenames in os.walk(d):
                    for fn in filenames:
                        p = os.path.join(dirpath, fn)
                        try:
                            sizes.setdefault(os.stat(p).st_size, []).append(p)
                        except OSError:
                            pass
            self._reuse_sizes = sizes
            self._reuse_hashes = {}
        for p in self._reuse_sizes.get(size, []):
            try:
                st = os.stat(p)
                key = (p, st.st_size, st.st_mtime_ns)
                digest = self._reuse_hashes.get(key) or file_sha256(p)
            except OSError:
                continue
            self._reuse_hashes[key] = digest
            if digest == sha:
                return Path(p)
        return None

    def local_copy(self, sha, size, local=None):
        """A temp file (from temp_path) holding a copy of an identical file already on this
        device, ready for write(); None if there's none. Mods are hard-linked (no extra space);
        anything else is copied, since games may rewrite saves in place."""
        src = self.find_copy(sha, size, local) if size else None
        if src is None:
            return None
        tmp = self.temp_path()
        try:
            if self.game != self.cfg.openmw_game:
                raise OSError("copy")
            os.link(src, tmp)
        except OSError:
            try:
                shutil.copyfile(src, tmp)
            except OSError:
                return None
        if file_sha256(tmp) != sha:
            tmp.unlink()
            return None
        return tmp

    def scope(self):
        """None = sync the whole folder. Otherwise a list of the only paths in it that sync
        (an OpenMW mods folder syncs just the mods its mod list uses, plus the list itself)."""
        if self.game != self.cfg.openmw_game:
            return None
        out = [openmw_mods.MODLIST_NAME]
        for rel in openmw_mods.scope_from(self.root):
            try:
                self.resolve(rel)
            except SyncError:
                continue
            out.append(rel)
        return out

    def _walk(self):
        if not self.root.is_dir():
            return
        scope = self.scope()
        if scope is None:
            starts = [self.root]
        else:
            starts = []
            for rel in sorted(set(scope)):
                p = self.root.joinpath(*rel.split("/"))
                if any(rel.startswith(s + "/") for s in scope):
                    continue          # already inside another synced folder
                if p.is_file() and not ignored(p.name):
                    yield rel, str(p), os.stat(p)
                elif p.is_dir():
                    starts.append(p)
        for start in starts:
            yield from self._walk_dir(start)

    def _walk_dir(self, start):
        # scandir's own stat: one syscall per file, which matters on folders of 60k+ files
        try:
            entries = sorted(os.scandir(start), key=lambda e: e.name)
        except OSError:
            return
        root = str(self.root)
        for e in entries:
            if ignored(e.name):
                continue
            try:
                if e.is_dir():
                    yield from self._walk_dir(e.path)
                elif e.is_file():
                    st = e.stat()
                    yield os.path.relpath(e.path, root).replace(os.sep, "/"), e.path, st
            except OSError:
                continue

    def fingerprint(self):
        when, fp = self._fp
        if fp is not None and self.progress:
            return fp      # a first scan is hashing this folder; don't fight it for the disk
        if fp is None or time.time() - when > 3:
            fp = tuple((rel, st.st_size, st.st_mtime_ns) for rel, _, st in self._walk())
            self._fp = (time.time(), fp)
        return fp

    def _entry(self, rel, full, st):
        self._load_hashes()
        key = (rel, st.st_size, st.st_mtime_ns)
        digest = self._hashes.get(key)
        if digest is None:
            digest = file_sha256(full)
            self._hashes[key] = digest
            self._dirty = True
        return {
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha256": digest,
            "busy": abs(time.time() - st.st_mtime) < SETTLE_SECONDS,
        }

    def scan(self, wait=True) -> dict:
        """Every file with its hash. With wait=False (answering another device) a long first
        scan is started in the background instead and `Scanning` says how far it is, so the
        other side gets an answer right away rather than a hung connection."""
        if wait:
            with self._scan_lock:
                return self._scan()
        # A first scan in progress: answer at once with its progress. An ordinary re-scan
        # (hashes cached) takes a second or two, so wait for that one.
        if not self._scan_lock.acquire(timeout=0 if self.progress else 20):
            raise Scanning(*(self.progress or (0, 0)))
        try:
            items = list(self._walk())
            self._load_hashes()
            pending = sum(st.st_size for rel, _, st in items
                          if (rel, st.st_size, st.st_mtime_ns) not in self._hashes)
            if pending <= SLOW_SCAN_BYTES:
                return self._scan(items)
            self.progress = (0, len(items))
        finally:
            self._scan_lock.release()
        threading.Thread(target=self._scan_in_background, args=(items,), daemon=True).start()
        raise Scanning(0, len(items))

    def _scan_in_background(self, items):
        try:
            with self._scan_lock:
                self._scan(items)
        except Exception as e:  # noqa: BLE001 - keep serving
            self.progress = None
            log.warning("%s: background scan failed: %s", self.game, e)

    def _scan(self, items=None) -> dict:
        out, keep, last_save = {}, {}, time.time()
        items = list(self._walk()) if items is None else items
        started, last_said, hashed_before = time.time(), 0.0, self._dirty
        total = len(items)
        for i, (rel, full, st) in enumerate(items):
            try:
                out[rel] = self._entry(rel, full, st)
            except OSError:
                continue
            keep[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": out[rel]["sha256"]}
            now = time.time()
            if now - started > 5 and self._dirty:       # a slow first scan: say how far it is
                self.progress = (i + 1, total)
                if now - last_said > 30:
                    log.info("%s: first scan %d%% (%s of %s files)", self.game, 100 * (i + 1) // max(1, total),
                             f"{i + 1:,}", f"{total:,}")
                    last_said = now
            if self._dirty and now - last_save > 30:   # long first scan: save as we go
                self._save_hashes(dict(keep, **self._cached_rest(keep)))
                self._dirty, last_save = True, now
        if self.progress:
            log.info("%s: first scan done (%s files)", self.game, f"{total:,}")
        self.progress = None
        self._save_hashes(keep)
        return out

    def _cached_rest(self, seen):
        """Cache entries not reached yet in this scan (kept when saving part way through)."""
        return {rel: {"size": k_size, "mtime_ns": k_mt, "sha256": d}
                for (rel, k_size, k_mt), d in dict(self._hashes).items() if rel not in seen}

    def resolve(self, rel: str) -> Path:
        parts = rel.split("/")
        if (not rel or "\\" in rel or ":" in rel or "\x00" in rel
                or any(p in ("", ".", "..") or ignored(p) or WIN_DEVICE_RE.match(p) for p in parts)):
            raise SyncError(f"refusing unsafe path {rel!r}")
        target = self.root.joinpath(*parts)
        try:
            root_real = real_path(self.root)
            inside = os.path.commonpath([root_real, real_path(target)]) == root_real
        except ValueError:          # different drives: certainly not inside
            inside = False
        if not inside:
            raise SyncError(f"refusing path outside the save folder: {rel!r}")
        return target

    def info(self, rel: str):
        target = self.resolve(rel)
        try:
            st = os.stat(target)
        except FileNotFoundError:
            return None
        return self._entry(rel, str(target), st)

    def read(self, rel: str) -> bytes:
        return self.resolve(rel).read_bytes()

    def read_range(self, rel: str, offset: int, length: int) -> bytes:
        with open(self.resolve(rel), "rb") as f:
            f.seek(offset)
            return f.read(length)

    @property
    def backups(self) -> bool:
        """Keep a copy of files before overwriting them (off for big folders such as mods)."""
        return self.game not in self.cfg.no_backups

    def temp_path(self, kind="tmp", tag=None) -> Path:
        """A scratch file inside this folder (same disk, so it can be moved into place);
        names starting with .savesync- are never synced."""
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root / f".savesync-{kind}-{tag or uuid.uuid4().hex}"

    def clean_parts(self, max_age=86400):
        """Remove half-finished uploads left behind by a device that went away."""
        try:
            for p in self.root.glob(".savesync-part-*"):
                if time.time() - p.stat().st_mtime > max_age:
                    p.unlink()
        except OSError:
            pass

    def write(self, rel: str, src, mtime: float, expect_sha):
        """Atomically replace `rel` with `src`: bytes, or a temp file from temp_path(),
        which is moved into place. `expect_sha` is the sha we believe is there now
        (None = file shouldn't exist); if the game changed it meanwhile we back off."""
        if not math.isfinite(mtime):
            raise SyncError("bad modification time")
        target = self.resolve(rel)
        with FS_LOCK:
            cur = self.info(rel)
            if (cur["sha256"] if cur else None) != expect_sha:
                raise SyncError(f"{rel} changed during sync; will retry")
            target.parent.mkdir(parents=True, exist_ok=True)
            if cur and self.backups:
                self._backup(rel, target, move=False)
            if isinstance(src, (bytes, bytearray)):
                tmp = target.with_name(f".savesync-tmp-{uuid.uuid4().hex}")
            else:
                tmp = Path(src)
            try:
                if isinstance(src, (bytes, bytearray)):
                    with open(tmp, "wb") as f:
                        f.write(src)
                        f.flush()
                        os.fsync(f.fileno())
                if os.stat(tmp).st_nlink < 2:   # a hard link already carries its source's time
                    os.utime(tmp, (mtime, mtime))
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    tmp.unlink()

    def delete(self, rel: str, expect_sha: str):
        target = self.resolve(rel)
        with FS_LOCK:
            cur = self.info(rel)
            if cur is None:
                return
            if cur["sha256"] != expect_sha:
                raise SyncError(f"{rel} changed; not deleting it")
            self._backup(rel, target, move=True)

    def _backup(self, rel: str, path: Path, move: bool):
        base = self.backup_root / self.game
        dest = base / time.strftime("%Y%m%d-%H%M%S") / Path(*rel.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest = dest.with_name(f"{dest.name}.{uuid.uuid4().hex[:6]}")
        if move:
            shutil.move(str(path), str(dest))
        else:
            shutil.copy2(path, dest)
        stamps = sorted(p for p in base.iterdir() if p.is_dir())
        for old in stamps[:-self.cfg.keep_backups] if self.cfg.keep_backups > 0 else []:
            shutil.rmtree(old, ignore_errors=True)


# --------------------------------------------------------------------------- stores
# A store is a set of game folders that can be synced: this device's own save
# folders, or a vault. The HTTP server serves one store; LocalPeer wraps one.

class DeviceStore:
    is_vault = False

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.id = cfg.device_id
        self.name = cfg.device_name

    def games(self):
        return sorted(self.cfg.games)

    def folder(self, game):
        return self.cfg.games.get(game)

    def fingerprint(self):
        return tuple((n, f.fingerprint()) for n, f in sorted(self.cfg.games.items()))


class Vault:
    """A folder holding the newest copy of every save: <vault>/<game>/<files>.

    It accepts any game, so a game only one device has still gets kept here.
    """
    is_vault = True

    def __init__(self, cfg: Config, path):
        self.cfg = cfg
        self.root = expand_path(path)
        self.id = None
        self.name = None
        self._folders = {}

    def available(self) -> bool:
        meta = self.root / VAULT_META
        if self.id:
            return meta.exists()
        try:
            data = json.loads(meta.read_text("utf-8"))
        except (OSError, ValueError):
            return False
        vid = str(data.get("id", ""))
        if not PEER_ID_RE.match(vid):
            return False
        self.id, self.name = vid, str(data.get("name") or "Save Vault")
        return True

    def create(self, name: str):
        self.root.mkdir(parents=True, exist_ok=True)
        meta = self.root / VAULT_META
        if not meta.exists():
            meta.write_text(json.dumps({"id": str(uuid.uuid4()), "name": name, "version": VERSION}), "utf-8")
        readme = self.root / "README.txt"
        if not readme.exists():
            readme.write_text(VAULT_README, "utf-8")
        if not self.available():
            raise SyncError(f"Couldn't set up a vault in {self.root}")

    def games(self):
        try:
            return sorted(d.name for d in self.root.iterdir()
                          if d.is_dir() and GAME_NAME_RE.match(d.name) and not ignored(d.name))
        except OSError:
            return []

    def folder(self, game):
        if not GAME_NAME_RE.match(game or "") or ignored(game):
            return None
        f = self._folders.get(game)
        if f is None:
            f = self._folders[game] = Folder(game, self.root / game, self.cfg,
                                             self.root / ".savesync-backups")
        return f

    def fingerprint(self):
        return tuple((g, self.folder(g).fingerprint()) for g in self.games())


def store_info(store):
    return {"device": store.name, "id": store.id, "games": store.games(),
            "vault": store.is_vault, "rev": rev_of(store.fingerprint()), "version": VERSION,
            "features": FEATURES}


def apply_put(folder: Folder, rel, src, mtime: float, expect_sha=None) -> str:
    """Store an incoming file. `src` is bytes, or a temp file in `folder` that is moved
    into place (and removed if it isn't used). `expect_sha`, if given, is what the
    sender says the file's sha256 is."""
    try:
        sha = sha256_hex(src) if isinstance(src, (bytes, bytearray)) else file_sha256(src)
        if expect_sha is not None and sha != expect_sha:
            raise PeerRefused(409, "file changed while it was being sent")
        with FS_LOCK:
            cur = folder.info(rel)
            if cur and cur["sha256"] == sha:
                return "same"
            if cur and cur["busy"]:
                raise PeerRefused(409, "file is being written right now")
            if cur and cur["mtime"] > mtime + MTIME_TOLERANCE:
                raise PeerRefused(409, "this side has a newer copy")
            folder.write(rel, src, mtime, cur["sha256"] if cur else None)
        return "written"
    finally:
        if not isinstance(src, (bytes, bytearray)) and Path(src).exists():
            Path(src).unlink()


UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _int_param(q, name):
    try:
        value = int(q.get(name, ""))
    except ValueError:
        raise SyncError(f"bad {name}")
    if value < 0:
        raise SyncError(f"bad {name}")
    return value


def apply_delete(folder: Folder, rel, sha) -> str:
    with FS_LOCK:
        cur = folder.info(rel)
        if cur is None:
            return "gone"
        if cur["sha256"] != sha:
            raise PeerRefused(409, "this side has a different copy")
        folder.delete(rel, cur["sha256"])
    return "deleted"


# --------------------------------------------------------------------------- server

class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"   # on Windows this would let two servers share the port

    def __init__(self, cfg: Config, store):
        self.cfg = cfg
        self.store = store
        super().__init__(("", cfg.port), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"savesync/{VERSION}"
    sys_version = ""           # don't advertise the Python version
    timeout = 30               # drop connections that stall

    def log_message(self, fmt, *args):
        log.debug("http %s " + fmt, self.client_address[0], *args)

    def handle(self):
        # Decide on the address before reading a single header line.
        if not address_allowed(self.client_address[0], self.server.cfg.allow_public):
            log.warning("Ignored a connection from %s: not a home-network address "
                        "(set \"allow_public\": true in config.json to allow it)", self.client_address[0])
            return
        if FAILS.blocked(self.client_address[0]):
            return
        super().handle()

    def do_GET(self):
        self._handle("GET")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def _reject(self, status, why):
        """Unauthenticated reply: nothing about this device, and the connection is dropped
        without reading the body."""
        FAILS.record(self.client_address[0])
        log.warning("Rejected a request from %s: %s", self.client_address[0], why)
        self.close_connection = True
        self._reply(status, {"error": "unauthorized"}, None)

    def _handle(self, method):
        cfg = self.server.cfg
        h = self.headers
        ts, nonce = h.get("X-Savesync-Time", ""), h.get("X-Savesync-Nonce", "")
        body_hash, req_sig = h.get("X-Savesync-Hash", ""), h.get("X-Savesync-Sig", "")
        try:
            length = int(h.get("Content-Length") or 0)
        except ValueError:
            length = -1
        # Everything is checked against the headers alone, before any body is read,
        # so an unknown device can't make us buffer a large upload.
        if not 0 <= length <= MAX_BODY or len(self.path) > 4096:
            return self._reject(413, "too large")
        expected = sign(cfg.key, "req", method, self.path, ts, nonce, body_hash)
        if not ts.isdigit() or abs(time.time() - int(ts)) > MAX_CLOCK_SKEW:
            return self._reject(401, f"its clock is off, or it runs another savesync version "
                                     f"(theirs: {clean_text(h.get('X-Savesync-Version', '?'))}, ours: {VERSION})")
        if not hmac.compare_digest(expected, req_sig):
            theirs = clean_text(h.get("X-Savesync-Version", "?"))
            return self._reject(401, "different pairing code" if theirs == str(VERSION) else
                                f"different pairing code or savesync version (theirs: {theirs}, ours: {VERSION})")
        if len(nonce) < 16 or not NONCES.first_time(nonce):
            return self._reject(401, "repeated request")
        try:
            body = self.rfile.read(length) if length else b""
            if not hmac.compare_digest(sha256_hex(body), body_hash):
                raise SyncError("body doesn't match its signature")
            body = seal(cfg.enc_key, "req" + nonce, body)
            url = urllib.parse.urlsplit(self.path)
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query, keep_blank_values=True).items()}
            sender = clean_text(urllib.parse.unquote(h.get("X-Savesync-From", ""))) or self.client_address[0]
            status, payload, headers = dispatch(self.server.store, method, url.path, query, body, sender)
        except PeerRefused as e:
            status, payload, headers = e.status, {"error": e.message}, {}
        except SyncError as e:
            status, payload, headers = 400, {"error": str(e)}, {}
        except Exception:  # keep serving whatever happens; details stay in our log
            log.exception("error handling %s %s", method, self.path)
            status, payload, headers = 500, {"error": "internal error"}, {}
        self._reply(status, payload, req_sig, headers)

    def _reply(self, status, payload, req_sig, headers=None):
        """Signed (and encrypted) reply to an authenticated request; plain otherwise."""
        is_bytes = isinstance(payload, bytes)
        data = payload if is_bytes else json.dumps(payload).encode()
        headers = dict(headers or {})
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream" if is_bytes else "application/json")
        self.send_header("X-Savesync-Version", str(VERSION))
        if req_sig:
            nonce = secrets.token_hex(16)
            data = seal(self.server.cfg.enc_key, "resp" + nonce, data)
            self.send_header("X-Savesync-Nonce", nonce)
            self.send_header("X-Savesync-Sig", sign(self.server.cfg.key, "resp", req_sig, nonce, str(status),
                                                    sha256_hex(data), headers.get("X-Savesync-Mtime", "")))
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)


def dispatch(store, method, path, q, body, sender):
    if method == "GET" and path == "/v1/info":
        return 200, store_info(store), {}
    folder = store.folder(q.get("game", ""))
    if folder is None:
        return 404, {"error": "unknown game"}, {}
    if method == "GET" and path == "/v1/manifest":
        try:
            files = folder.scan(wait=False)
        except Scanning as s:
            return 503, {"error": "scanning", "done": s.done, "total": s.total}, {"Retry-After": "30"}
        return 200, {"files": files, "scope": folder.scope()}, {}
    rel = q.get("path", "")
    where = "vault" if store.is_vault else folder.game

    if method == "PUT" and path == "/v1/part":
        # One piece of a big upload, appended to a hidden part file. The last step is a
        # PUT /v1/file naming the upload, which checks the whole file and moves it in place.
        folder.resolve(rel)
        upload = q.get("upload", "")
        if not UPLOAD_ID_RE.match(upload):
            raise SyncError("bad upload id")
        offset = _int_param(q, "offset")
        part = folder.temp_path("part", upload)
        with FS_LOCK:
            if offset == 0:
                folder.clean_parts()
                part.write_bytes(b"")
            have = part.stat().st_size if part.exists() else -1
            if have != offset:
                raise PeerRefused(409, f"upload out of order (have {have} bytes)")
            with open(part, "ab") as f:
                f.write(body)
        return 200, {"result": "ok"}, {}

    if path != "/v1/file":
        return 404, {"error": "not found"}, {}

    if method == "GET":
        cur = folder.info(rel)
        if cur is None:
            return 404, {"error": "no such file"}, {}
        headers = {"X-Savesync-Mtime": repr(cur["mtime"])}
        if "offset" in q:
            length = min(_int_param(q, "length"), CHUNK)
            return 200, folder.read_range(rel, _int_param(q, "offset"), length), headers
        if cur["size"] > MAX_BODY:
            raise SyncError("file too big to send in one piece; update savesync on both devices")
        return 200, folder.read(rel), headers

    if method == "PUT":
        try:
            mtime = float(q.get("mtime", ""))
        except ValueError:
            raise SyncError("bad modification time")
        upload = q.get("upload")
        if q.get("copy") == "1":
            # "You may already have this file": use an identical local copy if there is one.
            folder.resolve(rel)
            try:
                size = int(q.get("size", ""))
            except ValueError:
                raise SyncError("bad size")
            tmp = folder.local_copy(q.get("sha256", ""), size)
            if tmp is None:
                return 200, {"result": "need"}, {}
            result = apply_put(folder, rel, tmp, mtime, q.get("sha256", ""))
            if result == "written":
                log.info("%s: received %s/%s from %s (copied from a file already here)", where,
                         folder.game, rel, sender)
            return 200, {"result": result}, {}
        if upload is not None:
            folder.resolve(rel)
            if not UPLOAD_ID_RE.match(upload):
                raise SyncError("bad upload id")
            part = folder.temp_path("part", upload)
            if not part.exists():
                raise PeerRefused(409, "upload not found; will retry")
            result = apply_put(folder, rel, part, mtime, q.get("sha256", ""))
        else:
            result = apply_put(folder, rel, body, mtime)
        if result == "written":
            log.info("%s: received %s/%s from %s", where, folder.game, rel, sender)
        return 200, {"result": result}, {}

    if method == "DELETE":
        result = apply_delete(folder, rel, q.get("sha256"))
        if result == "deleted":
            log.info("%s: removed %s/%s (deleted on %s; copy kept in backups)", where, folder.game, rel, sender)
        return 200, {"result": result}, {}

    return 405, {"error": "method not allowed"}, {}


# --------------------------------------------------------------------------- peers
# The sync engine only needs `key`, `label`, `rev`, `is_vault` and info(),
# manifest(), get(), put(), delete(), so other kinds of device (an FTP server on
# a 3DS or Vita, say) can be added as new peer classes.

class HttpPeer:
    """Another device running `savesync.py serve` (possibly hosting a vault)."""

    def __init__(self, cfg: Config, host: str, port: int, name=None, is_vault=False, rev=None):
        self.cfg, self.host, self.port, self.name = cfg, host, port, name
        self.is_vault, self.rev = is_vault, rev
        self.key = (host, port)
        self.timeout = 30

    @property
    def label(self):
        return self.name or f"{self.host}:{self.port}"

    def _request(self, method, path, params=None, body=b""):
        target = path + ("?" + urllib.parse.urlencode(params) if params else "")
        ts, nonce = str(int(time.time())), secrets.token_hex(16)
        body = seal(self.cfg.enc_key, "req" + nonce, body)
        body_hash = sha256_hex(body)
        sig = sign(self.cfg.key, "req", method, target, ts, nonce, body_hash)
        headers = {
            "X-Savesync-Time": ts,
            "X-Savesync-Nonce": nonce,
            "X-Savesync-Hash": body_hash,
            "X-Savesync-Sig": sig,
            "X-Savesync-Version": str(VERSION),
            "X-Savesync-From": urllib.parse.quote(self.cfg.device_name),
            "Content-Length": str(len(body)),
        }
        conn = None
        try:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            conn.request(method, target, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise PeerUnreachable(f"can't reach {self.label}: {e}") from e
        finally:
            if conn is not None:
                conn.close()
        if resp.status in (401, 413):
            theirs = clean_text(resp.getheader("X-Savesync-Version", "") or "?")
            if theirs != str(VERSION):
                raise PeerUnreachable(f"{self.label} runs savesync {theirs}, this device runs {VERSION}: "
                                      f"update both to the same version")
            raise PeerUnreachable(f"{self.label} rejected us: check both devices use the same "
                                  f"pairing code and have the right time set")
        resp_nonce = resp.getheader("X-Savesync-Nonce", "") or ""
        expected = sign(self.cfg.key, "resp", sig, resp_nonce, str(resp.status), sha256_hex(data),
                        resp.getheader("X-Savesync-Mtime", "") or "")
        if len(resp_nonce) < 16 or not hmac.compare_digest(resp.getheader("X-Savesync-Sig", "") or "", expected):
            raise PeerUnreachable(f"{self.label}'s reply failed verification (different pairing code?)")
        data = seal(self.cfg.enc_key, "resp" + resp_nonce, data)
        if resp.status >= 400:
            try:
                err = json.loads(data)
                message = err.get("error", "")
            except ValueError:
                err, message = {}, data[:200].decode("utf-8", "replace")
            if resp.status == 503 and message == "scanning":
                done, total = int(err.get("done", 0)), int(err.get("total", 0))
                game = params.get("game", "a folder")
                raise PeerBusy(f"{self.label} is still scanning {game} for the first time "
                               f"({done:,} of {total:,} files); will try again later" if total else
                               f"{self.label} is busy scanning {game}; will try again later")
            raise PeerRefused(resp.status, message)
        return resp, data

    def info(self):
        info = json.loads(self._request("GET", "/v1/info")[1])
        self.name = self.name or info.get("device")
        self.features = set(info.get("features") or [])
        return info

    def manifest(self, game):
        """(files, scope): scope is None, or the only paths the other side syncs for this game."""
        data = json.loads(self._request("GET", "/v1/manifest", {"game": game})[1])
        good = {}
        for rel, e in (data.get("files") or {}).items():
            if (isinstance(e, dict) and isinstance(e.get("sha256"), str)
                    and isinstance(e.get("size"), int)
                    and isinstance(e.get("mtime"), (int, float)) and math.isfinite(e["mtime"])):
                good[rel] = e
        scope = data.get("scope")
        if scope is not None and not (isinstance(scope, list) and all(isinstance(s, str) for s in scope)):
            scope = []
        return good, scope

    def _chunked(self, size):
        if size <= CHUNK:
            return False
        if "chunks" in getattr(self, "features", ()):
            return True
        if size > MAX_BODY:
            raise SyncError(f"too big for {self.label}'s savesync version; update it")
        return False

    def fetch(self, game, rel, entry, dest: Path) -> str:
        """Download a file into `dest`; returns its sha256."""
        h = hashlib.sha256()
        with open(dest, "wb") as f:
            if self._chunked(entry["size"]):
                offset = 0
                while offset < entry["size"]:
                    piece = self._request("GET", "/v1/file", {"game": game, "path": rel, "offset": offset,
                                                             "length": CHUNK})[1]
                    if not piece:
                        raise SyncError(f"{rel} got shorter on {self.label} mid-sync; will retry")
                    f.write(piece)
                    h.update(piece)
                    offset += len(piece)
            else:
                data = self._request("GET", "/v1/file", {"game": game, "path": rel})[1]
                f.write(data)
                h.update(data)
        return h.hexdigest()

    def send(self, game, rel, src: Path, entry):
        """Upload a local file whose manifest entry is `entry`."""
        params = {"game": game, "path": rel, "mtime": repr(entry["mtime"])}
        if "copy" in getattr(self, "features", ()) and entry["size"] >= 4096:
            reply = json.loads(self._request("PUT", "/v1/file", dict(params, copy="1", size=entry["size"],
                                                                     sha256=entry["sha256"]))[1])
            if reply.get("result") != "need":
                return
        if not self._chunked(entry["size"]):
            data = src.read_bytes()
            if sha256_hex(data) != entry["sha256"]:
                raise SyncError(f"{rel} changed on this device mid-sync; will retry")
            self._request("PUT", "/v1/file", params, data)
            return
        upload, offset = secrets.token_hex(16), 0
        with open(src, "rb") as f:
            for piece in iter(lambda: f.read(CHUNK), b""):
                self._request("PUT", "/v1/part", {"game": game, "path": rel, "upload": upload,
                                                  "offset": offset}, piece)
                offset += len(piece)
        self._request("PUT", "/v1/file", dict(params, upload=upload, sha256=entry["sha256"]))

    def delete(self, game, rel, sha):
        self._request("DELETE", "/v1/file", {"game": game, "path": rel, "sha256": sha})


class LocalPeer:
    """A store this process can reach as a plain folder: a vault on this disk or a mounted share."""

    def __init__(self, store):
        self.store = store
        self.is_vault = store.is_vault
        self.key = ("local", str(getattr(store, "root", store.id)))

    @property
    def label(self):
        return self.store.name

    @property
    def rev(self):
        return rev_of(self.store.fingerprint())

    def info(self):
        return store_info(self.store)

    def _folder(self, game):
        f = self.store.folder(game)
        if f is None:
            raise SyncError(f"unknown game {game!r}")
        return f

    def manifest(self, game):
        f = self._folder(game)
        return f.scan(), f.scope()

    def fetch(self, game, rel, entry, dest: Path) -> str:
        f = self._folder(game)
        stage_copy(f, f.resolve(rel), dest)
        return file_sha256(dest)

    def send(self, game, rel, src: Path, entry):
        f = self._folder(game)
        tmp = f.temp_path()
        stage_copy(f, src, tmp)
        apply_put(f, rel, tmp, entry["mtime"], entry["sha256"])

    def delete(self, game, rel, sha):
        apply_delete(self._folder(game), rel, sha)


# --------------------------------------------------------------------------- discovery

def local_ipv4s():
    ips = set()
    try:
        ips.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:  # finds the address of the main network interface; sends nothing
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.254.254.254", 1))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return {ip for ip in ips if not ip.startswith("127.")}


def broadcast_addresses():
    addrs = {"255.255.255.255"}
    addrs.update(ip.rsplit(".", 1)[0] + ".255" for ip in local_ipv4s())  # assumes a /24 home network
    return addrs


class Discovery:
    """Finds other savesync devices with signed UDP broadcasts.

    Announcements carry a short `rev` of what the sender serves, so others can
    tell right away when there's something new to fetch.
    """

    def __init__(self, cfg: Config, store, serving: bool):
        self.cfg, self.store, self.serving = cfg, store, serving
        self.rev = ""
        self.peers = {}
        self.lock = threading.Lock()
        self.sock = None
        self.own_ids = {cfg.device_id, store.id}

    def _sig(self, kind, id_, name, port, serving, vault, rev, ts, nonce, ips):
        return sign(self.cfg.key, "disc", kind, id_, name, str(port), str(serving), str(vault), rev, ts,
                    nonce, ",".join(ips))

    def message(self, kind):
        s = self.store
        ts, nonce = str(int(time.time())), secrets.token_hex(16)
        ips = sorted(local_ipv4s())
        msg = {"app": "savesync", "v": VERSION, "type": kind, "id": s.id, "name": s.name,
               "port": self.cfg.port, "serving": self.serving, "vault": s.is_vault,
               "rev": self.rev, "ts": ts, "nonce": nonce, "ips": ips}
        msg["sig"] = self._sig(kind, s.id, s.name, self.cfg.port, self.serving, s.is_vault, self.rev, ts, nonce, ips)
        return json.dumps(msg).encode()

    def parse(self, data, host):
        """A message counts only if it's signed with our code, fresh, never seen before,
        and really came from the address it claims (so nobody can point us at their machine)."""
        if not address_allowed(host, self.cfg.allow_public):
            return None
        try:
            m = json.loads(data)
            if m.get("app") != "savesync" or m.get("id") in self.own_ids:
                return None
            ips, nonce = m["ips"], m["nonce"]
            if (not isinstance(ips, list) or not all(isinstance(ip, str) for ip in ips)
                    or not isinstance(nonce, str) or len(nonce) < 16):
                return None
            expected = self._sig(m["type"], m["id"], m["name"], m["port"], m["serving"],
                                 m["vault"], m["rev"], m["ts"], nonce, ips)
            if not hmac.compare_digest(expected, m["sig"]) or abs(time.time() - int(m["ts"])) > MAX_CLOCK_SKEW:
                return None
            if host not in ips or not PEER_ID_RE.match(str(m["id"])) or not 0 < int(m["port"]) < 65536:
                return None
            if not NONCES.first_time("disc:" + nonce):
                return None
            return m
        except (ValueError, KeyError, TypeError):
            return None

    def _remember(self, m, host):
        if m.get("serving"):
            with self.lock:
                self.peers[m["id"]] = {"id": m["id"], "name": clean_text(m["name"]), "host": host,
                                       "port": int(m["port"]), "vault": bool(m["vault"]),
                                       "rev": clean_text(m["rev"], 32), "seen": time.time()}

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", self.cfg.discovery_port))
        self.sock = sock
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                time.sleep(1)
                continue
            m = self.parse(data, addr[0])
            if not m:
                continue
            self._remember(m, addr[0])
            if m["type"] == "probe":
                try:
                    self.sock.sendto(self.message("announce"), addr)
                except OSError:
                    pass

    def broadcast(self, kind, sock=None):
        sock = sock or self.sock
        data = self.message(kind)
        for addr in broadcast_addresses():
            try:
                sock.sendto(data, (addr, self.cfg.discovery_port))
            except OSError as e:
                log.debug("broadcast to %s failed: %s", addr, e)

    def probe(self, wait=2.0):
        """One-off search: ask everyone to answer, collect replies for `wait` seconds."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("", 0))
            self.broadcast("probe", sock)
            deadline = time.time() + wait
            while time.time() < deadline:
                sock.settimeout(max(0.05, deadline - time.time()))
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    break
                except OSError:
                    continue
                m = self.parse(data, addr[0])
                if m:
                    self._remember(m, addr[0])
        return self.current()

    def current(self):
        now = time.time()
        with self.lock:
            return [dict(p) for p in self.peers.values() if now - p["seen"] < PEER_TIMEOUT]


def collect_peers(cfg: Config, found, extra=()):
    """Everything this device should sync with right now, keyed by peer.key.

    When a vault is around (reachable as a folder, or announced on the network)
    devices only sync with the vault, so every save goes through one place.
    """
    peers = {}
    if cfg.vault and cfg.vault.available():
        lp = LocalPeer(cfg.vault)
        peers[lp.key] = lp
    if cfg.vault_host:
        host, port = cfg.vault_host
        hp = HttpPeer(cfg, host, port, is_vault=True)
        peers[hp.key] = hp
    have_vault = bool(peers) or any(p["vault"] for p in found)
    for p in found:
        if have_vault and not p["vault"]:
            continue
        hp = HttpPeer(cfg, p["host"], p["port"], p["name"], p["vault"], p["rev"])
        peers[hp.key] = hp
    fixed = [] if have_vault else list(cfg.peers)   # with a vault, every save goes through it alone
    for text in fixed + list(extra):
        host, port = parse_host_port(text, HTTP_PORT)
        peers.setdefault((host, port), HttpPeer(cfg, host, port))
    return peers


# --------------------------------------------------------------------------- sync engine

class Result:
    def __init__(self):
        self.pulled = self.pushed = self.deleted_here = self.deleted_there = 0
        self.reused = 0      # of the pulled files, how many were copied from this device
        self.busy = False
        self.reached = 0

    def changed(self):
        return self.pulled + self.pushed + self.deleted_here + self.deleted_there


def state_path(cfg, peer_id):
    return cfg.home / "state" / f"{peer_id}.json"


def load_state(cfg, peer_id):
    try:
        return json.loads(state_path(cfg, peer_id).read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(cfg, peer_id, state):
    path = state_path(cfg, peer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), "utf-8")
    os.replace(tmp, path)


def sync_all(cfg: Config, peers, dry_run=False) -> Result:
    result = Result()
    done_ids = set()
    for peer in peers:
        try:
            info = peer.info()
            peer_id = str(info.get("id", ""))
            if not PEER_ID_RE.match(peer_id) or peer_id == cfg.device_id or peer_id in done_ids:
                continue
            done_ids.add(peer_id)
            result.reached += 1
            if info.get("vault"):
                shared = sorted(cfg.games)          # a vault takes every game
            else:
                shared = sorted(set(cfg.games) & set(info.get("games", [])))
                if not shared:
                    log.info("%s has no games in common with this device", peer.label)
            state = load_state(cfg, peer_id)
            for game in shared:
                try:
                    state[game] = sync_game(cfg.games[game], peer, state.get(game, {}), result, dry_run)
                except PeerBusy as e:      # that folder isn't ready over there yet; the others may be
                    log.info("%s", e)
                    result.busy = True
                    continue
                if not dry_run:
                    save_state(cfg, peer_id, state)
        except PeerUnreachable as e:
            log.warning("%s", e)
        except (SyncError, ValueError) as e:
            log.warning("%s: %s", peer.label, e)
    return result


def sync_game(folder: Folder, peer, base: dict, result: Result, dry_run: bool, again=True) -> dict:
    """Two-way sync of one game with one peer.

    `base` maps each file to the sha256 both sides agreed on last time. It is what
    tells "deleted over there" apart from "new over here".
    """
    game = folder.game
    local = folder.scan()
    remote, remote_scope = peer.manifest(game)
    new_base = {}
    note = "would " if dry_run else ""

    # A folder synced only in part (OpenMW mods: just the mods in the mod list) only
    # compares paths both sides sync. A mod that one side dropped from its list is then
    # left alone on the other side instead of being taken as deleted.
    local_scope = folder.scope()
    if local_scope is not None or remote_scope is not None:
        def inside(rel, scope):
            return scope is None or any(rel == s or rel.startswith(s + "/") for s in scope)
        both = lambda rel: inside(rel, local_scope) and inside(rel, remote_scope)  # noqa: E731
        local = {k: v for k, v in local.items() if both(k)}
        remote = {k: v for k, v in remote.items() if both(k)}
        new_base = {k: v for k, v in base.items() if not both(k)}   # keep what we didn't look at

    for rel in sorted(set(local) | set(remote)):
        l, r = local.get(rel), remote.get(rel)
        if (l and l["busy"]) or (r and r.get("busy")):
            result.busy = True
            if rel in base:
                new_base[rel] = base[rel]
            continue

        if l and r and l["sha256"] == r["sha256"]:
            new_base[rel] = l["sha256"]
            continue

        if l and r:
            if r["mtime"] > l["mtime"] + MTIME_TOLERANCE:
                action = "pull"
            elif l["mtime"] > r["mtime"] + MTIME_TOLERANCE:
                action = "push"
            else:
                log.warning("%s: %s differs on %s but was saved at the same moment; leaving both alone",
                            game, rel, peer.label)
                if rel in base:
                    new_base[rel] = base[rel]
                continue
        elif l:
            action = "delete_here" if base.get(rel) == l["sha256"] else "push"
        else:
            action = "delete_there" if base.get(rel) == r["sha256"] else "pull"

        try:
            if action == "pull":
                log.info("%s: %sget %s from %s", game, note, rel, peer.label)
                if not dry_run:
                    copy = folder.local_copy(r["sha256"], r.get("size"), local)
                    tmp = copy or folder.temp_path()
                    try:
                        if copy is not None:
                            result.reused += 1
                            log.info("%s: (%s was already on this device; copied it locally)", game, rel)
                        if copy is None and peer.fetch(game, rel, r, tmp) != r["sha256"]:
                            raise SyncError(f"{rel} changed on {peer.label} mid-sync; will retry")
                        folder.write(rel, tmp, r["mtime"], l["sha256"] if l else None)
                    finally:
                        if tmp.exists():
                            tmp.unlink()
                    result.pulled += 1
                new_base[rel] = r["sha256"]
            elif action == "push":
                log.info("%s: %ssend %s to %s", game, note, rel, peer.label)
                if not dry_run:
                    peer.send(game, rel, folder.resolve(rel), l)
                    result.pushed += 1
                new_base[rel] = l["sha256"]
            elif action == "delete_here":
                log.info("%s: %sremove %s (deleted on %s; copy kept in backups)",
                         game, note, rel, peer.label)
                if not dry_run:
                    folder.delete(rel, l["sha256"])
                    result.deleted_here += 1
            elif action == "delete_there":
                log.info("%s: %sremove %s from %s (deleted here)", game, note, rel, peer.label)
                if not dry_run:
                    peer.delete(game, rel, r["sha256"])
                    result.deleted_there += 1
        except (SyncError, OSError) as e:
            log.warning("%s: skipped %s: %s", game, rel, e)
            if isinstance(e, PeerRefused) and e.status == 409:
                result.busy = True  # try again shortly
            if rel in base:
                new_base[rel] = base[rel]
    if dry_run:
        return base
    if again and local_scope is not None and new_base.get(openmw_mods.MODLIST_NAME) != base.get(
            openmw_mods.MODLIST_NAME):
        # The mod list just moved one way or the other: sync again so the mods it names go too.
        return sync_game(folder, peer, new_base, result, dry_run, again=False)
    return new_base


# --------------------------------------------------------------------------- commands

def autostart_installed() -> bool:
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist").exists()
    if os.name == "nt":
        return (Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu"
                / "Programs" / "Startup" / "savesync.cmd").exists()
    return SYSTEMD_UNIT.exists()


def restart_hint():
    if autostart_installed():
        print("Run `install-autostart` again to restart savesync with the new settings.")
    else:
        print("Restart `serve` if it's running.")


def default_device_name():
    return socket.gethostname().split(".")[0] or "device"


def init_device(home: Path, name=None, code=None, force=False) -> str:
    """Create this device's config. Returns the pairing code (new one if `code` is empty)."""
    path = home / "config.json"
    if path.exists() and not force:
        raise SyncError(f"Already set up ({path}). Use --force to start over.")
    code = format_code(code) if code else new_code()
    if len(normalize_code(code)) < MIN_CODE_LENGTH:
        raise SyncError(f"Pairing code is too short (needs at least {MIN_CODE_LENGTH} letters and digits)")
    Config.write(home, {
        "device_name": name or default_device_name(),
        "device_id": str(uuid.uuid4()),
        "pairing_code": code,
        "port": HTTP_PORT,
        "discovery_port": DISCOVERY_PORT,
        "games": {},
        "peers": [],
        "keep_backups": 30,
    })
    return code


def cmd_init(args, home):
    name = args.name or default_device_name()
    code = init_device(home, name, args.code, args.force)
    print(f"Set up {name!r}. Config: {home / 'config.json'}")
    if not args.code:
        print("\nPairing code for your other devices (keep it private):\n")
        print(f"    {code}\n")
        print(f"On each other device run:  python savesync.py init --code {code}")
    if sys.stdin is not None and sys.stdin.isatty():
        print("\nNow pick the games to sync.")
        find_loop(home)
    else:
        print("\nNext, pick the games to sync:  python savesync.py find")


# --------------------------------------------------------------------------- picking games

def ask(prompt, default=""):
    try:
        answer = input(prompt).strip()
    except EOFError:
        raise SyncError("Cancelled.")
    return answer or default


def choose(count, prompt):
    while True:
        answer = ask(f"{prompt} [1-{count}, Enter = 1, q = skip]: ", "1")
        if answer.lower() in ("q", "quit", "skip"):
            return None
        if answer.isdigit() and 1 <= int(answer) <= count:
            return int(answer) - 1
        print("  Type a number from the list.")


def known_game_names(cfg):
    """Game names the vault and other devices already use, so this device can match them."""
    names = set()
    if cfg.vault and cfg.vault.available():
        names.update(cfg.vault.games())
    try:
        found = Discovery(cfg, DeviceStore(cfg), serving=False).probe(1.5)
    except OSError:
        found = []
    for peer in collect_peers(cfg, found).values():
        try:
            names.update(peer.info().get("games", []))
        except (PeerUnreachable, SyncError):
            pass
    return sorted(names)


def suggest_game_name(gf, game, known=()):
    """A name for a found game: one another device already uses for it, else its name without
    a version number ("OpenMW 0.51.0" -> "openmw"), so every device lands on the same name."""
    base = re.sub(r"(\s+v?\d+(\.\d+)+[a-z0-9-]*)+\s*$", "", game.name, flags=re.I) or game.name
    suggestion = slugify(base)
    for n in known:
        if gf.name_match(gf.norm(n), "", game.keys) or gf.norm(n) == gf.norm(suggestion):
            return n
    return suggestion


def synced_as(cfg, folder, except_name=None):
    """The game name that already syncs this folder, if any (one folder under two names would
    sync the same files twice under different names)."""
    target = os.path.normcase(str(expand_path(folder).resolve()))
    for name, path in cfg.raw.get("games", {}).items():
        if name != except_name and os.path.normcase(str(expand_path(path).resolve())) == target:
            return name
    return None


def pick_game(home, gf, term):
    """Search -> pick a game -> pick its save folder -> name it. True if a game was added."""
    cfg = Config(home)
    if len(gf.norm(term)) < 2:
        print("Type at least two letters of the game's name.")
        return False
    games = gf.search_games(term)
    if not games:
        print(f"No installed games match {term!r}. Try a shorter part of the name.")
        return False
    if len(games) == 1:
        game = games[0]
        print(f"Found {game.name} [{game.source}]")
    else:
        for i, g in enumerate(games, 1):
            print(f"  {i}) {g.name}  [{g.source}]")
        idx = choose(len(games), "Which game?")
        if idx is None:
            return False
        game = games[idx]

    print(f"Looking for {game.name}'s saves...")
    cands = gf.find_save_folders(game)
    if not cands:
        print(f"Couldn't find any saves for {game.name} on this device.")
        for hint in getattr(game, "cloud_hints", []):
            print(f"  Steam says they go in a folder ending in: {hint}")
        print("Play it and save once, then search again, or add the folder yourself with add-game NAME FOLDER.")
        return False
    for i, c in enumerate(cands, 1):
        print(f"  {i}) {c.describe()}")
    idx = choose(len(cands), "Which folder holds the saves?")
    if idx is None:
        return False
    folder = cands[idx].path

    same = synced_as(cfg, folder)
    if same:
        print(f"That folder already syncs as '{same}'.")
        return False

    known = known_game_names(cfg)
    suggestion = suggest_game_name(gf, game, known)
    if known:
        print(f"Names your other devices use: {', '.join(known)}  (same name = synced together)")
    while True:
        name = ask(f"Name for this game [{suggestion}]: ", suggestion)
        if GAME_NAME_RE.match(name):
            break
        print("  Use letters, digits, '.', '_' or '-' (e.g. disco-elysium).")
    old = cfg.raw.get("games", {}).get(name)
    if old and expand_path(old) != folder:
        if ask(f"'{name}' already syncs {old}. Replace it? [y/N]: ", "n").lower() not in ("y", "yes"):
            return False
    cfg.raw.setdefault("games", {})[name] = str(folder)
    Config.write(home, cfg.raw)
    print(f"Added: '{name}' syncs {gf.pretty(folder)}")
    return True


def find_loop(home, term=None):
    gf = load_gamefinder()
    added = False
    while True:
        try:
            term = term or ask("Search for a game (part of its name, Enter when done): ")
        except SyncError:  # input closed
            print()
            term = ""
        if not term:
            break
        added = pick_game(home, gf, term) or added
        term = None
        print()
    cfg = Config(home)
    if cfg.games:
        print("Syncing: " + ", ".join(f"{n} ({gf.pretty(f.root)})" for n, f in sorted(cfg.games.items())))
    return added


def cmd_find(args, home):
    Config(home)  # must be set up first
    if args.list:  # just show what would be found
        gf = load_gamefinder()
        if len(gf.norm(args.term or "")) < 2:
            raise SyncError("Give at least two letters of the game's name, e.g. `find --list stardew`")
        games = gf.search_games(args.term)
        if not games:
            print(f"No installed games match '{args.term}'. Try a shorter part of the name, or sync a folder "
                  f"by hand: add-game NAME FOLDER")
        for game in games:
            print(f"{game.name}  [{game.source}]")
            cands = gf.find_save_folders(game)
            for c in cands[:3]:
                print(f"  - {c.describe()}")
            if not cands:
                print("  - no saves found" + "".join(f"; Steam expects .../{h}" for h in game.cloud_hints))
        return 0
    if find_loop(home, args.term):
        restart_hint()
    return 0


def cmd_add_game(args, home):
    if not GAME_NAME_RE.match(args.name):
        raise SyncError("Game name may only use letters, digits, '.', '_' and '-' (not starting with '.' or '-')")
    cfg = Config(home)
    same = synced_as(cfg, args.path, except_name=args.name)
    if same:
        raise SyncError(f"That folder already syncs as '{same}'. Run `remove-game {same}` first "
                        f"to use a different name.")
    cfg.raw.setdefault("games", {})[args.name] = args.path
    Config.write(home, cfg.raw)
    root = Config(home).games[args.name].root
    print(f"Syncing {args.name!r} from {root}" + ("" if root.is_dir() else "  (folder doesn't exist yet)"))
    print("Use the same name on your other devices.")
    restart_hint()


def openmw_mods_tick(cfg):
    try:
        did = openmw_mods.tick(cfg, cfg.device_name)
    except (OSError, ValueError, KeyError) as e:
        log.warning("OpenMW mods: %s", e)
        return None
    if did:
        log.info("OpenMW mods: %s", did)
    return did


def setup_openmw_mods(home, mods=None, cfg_file=None, base=None, name="openmw-mods", role="auto"):
    """Sync OpenMW's mods folder and mod list. Returns a list of lines describing the result.

    role: "lead" shares this device's mod list, "follow" takes the other devices' list,
    "auto" leads only if this device has mods and no shared list is in the folder yet."""
    cfg = Config(home)
    if not GAME_NAME_RE.match(name):
        raise SyncError("Game name may only use letters, digits, '.', '_' and '-'")
    cfg_path = expand_path(cfg_file) if cfg_file else openmw_mods.default_cfg_path()
    if not cfg_path.exists():
        raise SyncError(f"Couldn't find OpenMW's settings at {cfg_path}. Start OpenMW once, or pass "
                        f"--cfg with the path to your openmw.cfg.")
    lines = openmw_mods.read_lines(cfg_path)
    base_path = expand_path(base) if base else openmw_mods.guess_base(lines)
    if mods:
        root = expand_path(mods)
    else:
        root = openmw_mods.guess_mods_root(lines, base_path)
        if root is None:
            root = Path.home() / "Games" / "OpenMW-Morrowind" / "mods"
    same = synced_as(cfg, root, except_name=name)
    if same:
        raise SyncError(f"{root} already syncs as '{same}'.")
    root.mkdir(parents=True, exist_ok=True)

    # The mod folders this device uses now: when another device's list names the same mods
    # under other folder names, their files are copied from here instead of downloaded.
    reuse = sorted({os.path.normpath(d) for d in openmw_mods.data_dirs(lines)
                    if Path(d).is_absolute() and Path(d).is_dir() and not openmw_mods.is_base_game(Path(d))})
    cfg.raw["openmw"] = {"game": name, "cfg": str(cfg_path), "base": str(base_path) if base_path else None,
                         "reuse": reuse}
    cfg.raw.setdefault("games", {})[name] = str(root)
    cfg.raw["no_backups"] = sorted(set(cfg.raw.get("no_backups", [])) | {name})
    cfg.raw.pop("openmw_off", None)
    Config.write(home, cfg.raw)

    cfg = Config(home)
    mine = openmw_mods.portable(lines, root, base_path)
    n_mods = sum(1 for e in mine["data"] if "mods" in e)
    shared = openmw_mods.read_shared(root)
    out = [f"OpenMW mods sync as '{name}' from {root}", f"Mod list: {cfg_path}"]
    out.append(f"Base game Data Files: {base_path}" if base_path else
               "Base game Data Files: not found. Run setup again with --base \"<Morrowind Data Files folder>\".")
    lead = role == "lead" or (role == "auto" and shared is None and n_mods)
    if lead and not n_mods:
        raise SyncError(f"This device has no mods in {root} to share.")
    if lead:
        openmw_mods.save_state(home, {"follow": True})
        openmw_mods.tick(cfg, cfg.device_name)
        out.append(f"This device's mod list ({n_mods} mod folders, {len(mine['content'])} plugins) "
                   f"is now shared with your other devices.")
    else:
        openmw_mods.save_state(home, {"local": openmw_mods.list_hash(mine), "shared": None, "follow": False})
        out.append("This device will take the mod list from your other devices; openmw.cfg is "
                   "updated once their mods have arrived (the old one is kept as a .bak file).")
    others = [e["path"] for e in mine["data"] if "path" in e]
    if others and n_mods:
        shown = "; ".join(others[:3]) + (f" and {len(others) - 3} more" if len(others) > 3 else "")
        out.append(f"Not synced (outside the mods folder): {shown}")
    elif others:
        out.append(f"This device's current {len(others)} mod folder(s) are outside {root}; they'll be "
                   f"replaced by the shared mod list's folders in openmw.cfg once those arrive.")
    n_files, n_bytes = folder_size(root)
    if n_bytes > SLOW_SCAN_BYTES:
        out.append(f"The first scan of {n_files:,} files ({n_bytes / 1e9:.1f} GB) runs in the background and "
                   f"can take a few minutes; mods start syncing when it's done (progress shows in the log "
                   f"and the app's Activity panel).")
    return out


def openmw_saves_dirs():
    """Where OpenMW keeps saves on this OS (its user data folder + /saves)."""
    home = Path.home()
    if sys.platform == "darwin":
        return [home / "Library" / "Application Support" / "openmw" / "saves"]
    if os.name == "nt":
        return [home / "Documents" / "My Games" / "OpenMW" / "saves"]
    return [Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "openmw" / "saves"]


def syncs_openmw(cfg) -> bool:
    """Is one of the synced games OpenMW (by name, or by being OpenMW's saves folder)?"""
    saves = {os.path.normcase(os.path.normpath(str(p))) for p in openmw_saves_dirs()}
    for name, folder in cfg.games.items():
        if name == cfg.openmw_game:
            continue
        if "openmw" in name.lower() or os.path.normcase(os.path.normpath(str(folder.root))) in saves:
            return True
    return False


_AUTO_OPENMW = {"next": 0.0}


def auto_openmw_mods(cfg, peers) -> bool:
    """Turn on OpenMW mod sync by itself once OpenMW's saves are synced: follow the mod list
    if another device (or the vault) already shares one, otherwise share this device's mods.
    Returns True if it changed the settings (the caller reloads cfg)."""
    if cfg.openmw or cfg.raw.get("openmw_off") or time.time() < _AUTO_OPENMW["next"]:
        return False
    _AUTO_OPENMW["next"] = time.time() + 60
    if not syncs_openmw(cfg) or not openmw_mods.default_cfg_path().exists():
        return False
    sharing = False
    for p in peers.values():
        old_timeout = getattr(p, "timeout", None)
        try:
            if old_timeout is not None:
                p.timeout = 5
            info = p.info()
        except (PeerUnreachable, SyncError, OSError, ValueError):
            continue
        finally:
            if old_timeout is not None:
                p.timeout = old_timeout
        if "openmw-mods" in (info.get("games") or []):
            sharing = True
            break
    if not sharing and cfg.vault and cfg.vault.available() and "openmw-mods" in cfg.vault.games():
        sharing = True
    lines = openmw_mods.read_lines(openmw_mods.default_cfg_path())
    base = openmw_mods.guess_base(lines)
    has_mods = openmw_mods.guess_mods_root(lines, base) is not None
    if not sharing and not has_mods:
        return False      # nothing to share and nobody to follow yet; look again in a minute
    try:
        out = setup_openmw_mods(cfg.home, role="follow" if sharing else "lead")
    except SyncError as e:
        log.warning("OpenMW mods: couldn't turn on mod sync by itself: %s", e)
        return False
    log.info("OpenMW mods: turned on by itself (%s). %s", "following your other devices' mod list"
             if sharing else "sharing this device's mod list", " ".join(out[:1]))
    return True


def folder_size(root: Path):
    """(files, bytes) under `root`, quickly (no hashing)."""
    n = total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not ignored(d)]
        for fn in filenames:
            if ignored(fn):
                continue
            try:
                total += os.stat(os.path.join(dirpath, fn)).st_size
                n += 1
            except OSError:
                pass
    return n, total


def cmd_openmw_mods(args, home):
    if args.action == "setup":
        for line in setup_openmw_mods(home, args.mods, args.cfg, args.base, args.name):
            print(line)
        restart_hint()
    elif args.action == "off":
        cfg = Config(home)
        name = (cfg.openmw or {}).get("game")
        cfg.raw.pop("openmw", None)
        cfg.raw["openmw_off"] = True        # don't turn it back on by itself
        if name:
            cfg.raw.get("games", {}).pop(name, None)
            cfg.raw["no_backups"] = [g for g in cfg.raw.get("no_backups", []) if g != name]
        Config.write(home, cfg.raw)
        if name:
            print("Stopped syncing OpenMW mods (files and openmw.cfg are left as they are).")
            restart_hint()
        else:
            print("OpenMW mod sync wasn't on. It now stays off until you run: openmw-mods setup")
    else:
        cfg = Config(home)
        if not cfg.openmw:
            print("OpenMW mod sync is off. Turn it on with: openmw-mods setup")
            return
        s = openmw_mods.Settings(cfg)
        shared = openmw_mods.read_shared(s.mods_root) if s.mods_root else None
        print(f"Mods folder:  {s.mods_root}  (synced as '{s.game}')")
        print(f"openmw.cfg:   {s.cfg_path}")
        print(f"Base game:    {s.base or 'not set'}")
        if shared:
            port = shared["list"]
            print(f"Shared list:  {sum(1 for e in port['data'] if 'mods' in e)} mod folders, "
                  f"{len(port['content'])} plugins, from {clean_text(shared.get('from', '?'))}, "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(shared.get('updated', 0)))}")
            missing = openmw_mods.missing_mods(port, s.mods_root, {})
            if missing:
                print(f"Still arriving: {len(missing)} mod folder(s), e.g. {missing[0]}")
            mine = openmw_mods.portable(openmw_mods.read_lines(s.cfg_path), s.mods_root, s.base) \
                if s.cfg_path.exists() else None
            print("openmw.cfg matches the shared list." if mine and openmw_mods.list_hash(mine) ==
                  openmw_mods.list_hash(port) else "openmw.cfg differs from the shared list (sync will settle it).")
        else:
            print("Shared list:  none yet")


def cmd_remove_game(args, home):
    cfg = Config(home)
    if cfg.raw.get("games", {}).pop(args.name, None) is None:
        raise SyncError(f"No game called {args.name!r}")
    Config.write(home, cfg.raw)
    print(f"Stopped syncing {args.name!r} (files left as they are).")
    restart_hint()


def cmd_add_peer(args, home):
    cfg = Config(home)
    parse_host_port(args.host, HTTP_PORT)     # just checks it looks like an address
    if args.host not in cfg.raw.setdefault("peers", []):
        cfg.raw["peers"].append(args.host)
    Config.write(home, cfg.raw)
    print(f"Will also sync with {args.host}")
    restart_hint()


def cmd_vault(args, home):
    cfg = Config(home)
    if args.action == "off":
        cfg.raw.pop("vault", None)
        Config.write(home, cfg.raw)
        print("This device no longer hosts or uses a vault (the vault folder itself is left alone).")
        restart_hint()
        return
    if args.action == "host":
        path = expand_path(args.path or str(Path.home() / "SaveVault"))
        vault = Vault(cfg, path)
        vault.create(args.name or f"{cfg.device_name} vault")
        cfg.raw["vault"] = {"mode": "host", "path": str(path)}
        if args.port:
            cfg.raw["port"] = args.port
        Config.write(home, cfg.raw)
        port = cfg.raw.get("port", HTTP_PORT)
        addrs = sorted(local_ipv4s())
        print(f"This device now hosts the Save Vault at {path}")
        print("Devices on the same wifi find it automatically. To point a device at it by address:")
        for a in addrs or ["<this device's IP>"]:
            print(f"  python savesync.py vault connect {a}" + (f":{port}" if port != HTTP_PORT else ""))
        print("To browse it from other computers, share that folder:")
        print("  Mac:     System Settings > General > Sharing > File Sharing > (i) > add the folder")
        print("  Windows: right-click the folder > Properties > Sharing > Share")
    elif args.action == "connect":
        host, port = parse_host_port(args.host, HTTP_PORT)
        peer = HttpPeer(cfg, host, port)
        peer.timeout = 8
        try:
            info = peer.info()
            if not info.get("vault"):
                raise SyncError(f"{host}:{port} is a savesync device but doesn't host a vault. "
                                f"Run `vault host` there first.")
            print(f"Connected to {info.get('device')} at {host}:{port}.")
        except PeerUnreachable as e:
            print(f"Couldn't check the host right now ({e}). Saved anyway; it'll be used once it's reachable.")
        cfg.raw["vault"] = {"mode": "connect", "host": host, "port": port}
        Config.write(home, cfg.raw)
        print(f"This device will always sync through the vault at {host}:{port}.")
    else:  # use
        path = expand_path(args.path)
        if not path.is_dir():
            raise SyncError(f"{path} isn't reachable. Connect the network drive first.")
        vault = Vault(cfg, path)
        if not vault.available():
            vault.create(args.name or "Save Vault")
            print(f"Created a new vault in {path}")
        cfg.raw["vault"] = {"mode": "use", "path": str(path)}
        Config.write(home, cfg.raw)
        print(f"This device will sync with the vault at {path} whenever it's reachable.")
    restart_hint()


def game_runs(cfg, name):
    """The runs (playthroughs) in a synced game's folder: (runs, other files). Empty for the mods."""
    f = cfg.games[name]
    if name == cfg.openmw_game or not f.root.is_dir():
        return [], 0
    return runs.find_runs(f.root, f._walk())


def cmd_runs(args, home):
    cfg = Config(home)
    names = [args.game] if args.game else sorted(cfg.games)
    if not names:
        print("No games yet. Find one with: savesync.py find")
    for name in names:
        if name not in cfg.games:
            raise SyncError(f"No game called {name!r}. Games: {', '.join(sorted(cfg.games)) or 'none'}")
        if name == cfg.openmw_game:
            continue
        f = cfg.games[name]
        print(f"{name}  ({f.root})")
        lines = runs.describe(f.root, f._walk())
        for line in lines or ["no saves yet"]:
            print("  " + line)


def cmd_status(args, home):
    cfg = Config(home)
    print(f"Device:       {cfg.device_name}")
    print(f"Config:       {cfg.path}")
    print(f"Pairing code: {cfg.code}")
    print(f"This device's addresses: {', '.join(sorted(local_ipv4s())) or 'unknown'} (port {cfg.port})")
    print("Games:")
    for name, f in sorted(cfg.games.items()):
        if f.root.is_dir():
            print(f"  {name:12} {len(list(f._walk())):4} files  {f.root}")
        else:
            print(f"  {name:12}  missing  {f.root}")
    if not cfg.games:
        print("  none yet (run: savesync.py find)")
    if cfg.vault_host:
        print(f"Vault host: {cfg.vault_host[0]}:{cfg.vault_host[1]} (set by hand)")
    if cfg.vault:
        how = "hosted here" if cfg.vault_mode == "host" else "network folder"
        state = "ok" if cfg.vault.available() else "NOT REACHABLE"
        print(f"Vault ({how}, {state}): {cfg.vault.root}")
        if cfg.vault.available():
            for g in cfg.vault.games():
                print(f"  {g:12} {len(list(cfg.vault.folder(g)._walk())):4} files")
    print("Syncing with:")
    found = Discovery(cfg, DeviceStore(cfg), serving=False).probe(2.5)
    peers = collect_peers(cfg, found)
    if not peers:
        print("  nothing found (is `serve` running on the other devices? see README for firewall tips)")
    for peer in peers.values():
        try:
            info = peer.info()
            where = f"{peer.host}:{peer.port}" if isinstance(peer, HttpPeer) else "folder"
            kind = "vault" if info.get("vault") else "device"
            print(f"  {info.get('device')} ({kind}, {where})  games: {', '.join(info.get('games', [])) or 'none yet'}")
        except (PeerUnreachable, SyncError) as e:
            print(f"  {peer.label}: {e}")


def cmd_sync(args, home):
    cfg = Config(home)
    found = Discovery(cfg, DeviceStore(cfg), serving=False).probe(2.5)
    peers = collect_peers(cfg, found, args.peer or [])
    if not peers:
        print("No other devices or vault found. Run `serve` on them, or use --peer ADDRESS.")
        return 1
    if not args.dry_run:
        openmw_mods_tick(cfg)
    result = sync_all(cfg, list(peers.values()), args.dry_run)
    if not args.dry_run:
        openmw_mods_tick(cfg)
    if not result.reached:
        print("Couldn't reach any other device or vault.")
        return 1
    if not args.dry_run:
        print(f"Done: {result.pulled} received, {result.pushed} sent, "
              f"{result.deleted_here + result.deleted_there} removed.")
    if result.busy:
        print(f"Some files were just written and were skipped; run sync again in {SETTLE_SECONDS}s.")
    return 0


def cmd_serve(args, home):
    cfg = Config(home)
    device = DeviceStore(cfg)
    hosting = cfg.vault is not None and cfg.vault_mode == "host"
    if hosting:
        cfg.vault.create(f"{cfg.device_name} vault")
    served = cfg.vault if hosting else device   # what other devices see when they connect here

    try:
        httpd = Server(cfg, served)
    except OSError as e:
        print(f"Can't listen on port {cfg.port} ({e}). Is savesync already running?", file=sys.stderr)
        return 0  # exit cleanly so launchd doesn't keep restarting us
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    disc = Discovery(cfg, served, serving=True)
    disc.rev = rev_of(served.fingerprint())
    try:
        disc.start()
        disc.broadcast("probe")
    except OSError as e:
        log.warning("Auto-discovery is off (%s); only fixed peers and the vault folder will be used", e)
        disc = None

    log.info("savesync running as %r on port %d. Syncing: %s", cfg.device_name, cfg.port,
             ", ".join(f"{n} ({f.root})" for n, f in sorted(cfg.games.items())))
    if hosting:
        log.info("Hosting the Save Vault at %s", cfg.vault.root)
    if not cfg.games:
        log.warning("No games picked yet. Run `savesync.py find` to choose some.")
    for name, f in cfg.games.items():
        if not f.root.is_dir():
            log.warning("%s: folder doesn't exist yet: %s", name, f.root)

    synced = {}          # peer key -> that peer's rev when we last synced with it
    poll_backoff = {}    # peer key -> don't poll before this time
    last_fp, last_full, last_announce, retry_at = None, 0.0, time.time(), None
    vault_up = None
    try:
        while True:
            now = time.time()
            if cfg.vault and not hosting:
                up = cfg.vault.available()
                if up != vault_up:
                    log.info("Vault %s %s", cfg.vault.root,
                             "connected" if up else "not reachable (is the network drive connected?)")
                    vault_up = up

            peers = collect_peers(cfg, disc.current() if disc else [])
            for k, p in peers.items():
                if isinstance(p, HttpPeer) and p.rev is None and now >= poll_backoff.get(k, 0):
                    p.timeout = 5
                    try:
                        p.rev = str(p.info().get("rev") or "") or None
                    except (PeerUnreachable, SyncError):
                        poll_backoff[k] = now + 60   # host is off; check again in a minute
                    p.timeout = 30
            synced = {k: v for k, v in synced.items() if k in peers}
            if auto_openmw_mods(cfg, peers):
                cfg.__init__(home)   # reload in place: the server and stores share this object
                last_fp = None
            openmw_mods_tick(cfg)
            fp = device.fingerprint()
            full = (fp != last_fp or now - last_full > FULL_SYNC_EVERY
                    or (retry_at is not None and now >= retry_at))
            if full:
                targets = list(peers.values())
                last_full = now
            else:  # only peers that are new or announced a change
                targets = [p for k, p in peers.items()
                           if k not in synced or (p.rev is not None and p.rev != synced[k])]

            if targets:
                log.debug("syncing with %s", ", ".join(p.label for p in targets))
                result = sync_all(cfg, targets)
                if result.changed():
                    log.info("Sync done: %d received, %d sent, %d removed", result.pulled,
                             result.pushed, result.deleted_here + result.deleted_there)
                retry_at = time.time() + SETTLE_SECONDS + 1 if result.busy else None
                for p in targets:
                    synced[p.key] = p.rev
            last_fp = device.fingerprint()

            if disc:
                rev = rev_of(served.fingerprint())
                if rev != disc.rev or now - last_announce > ANNOUNCE_EVERY:
                    disc.rev = rev
                    disc.broadcast("announce")
                    last_announce = now
            time.sleep(POLL_EVERY)
    except KeyboardInterrupt:
        log.info("Stopped.")
    return 0


def install_script_copy(home: Path) -> Path:
    """Copy this script into ~/.savesync so autostart doesn't depend on a USB stick."""
    home.mkdir(parents=True, exist_ok=True)
    src_dir = Path(__file__).resolve().parent
    for name in ("savesync.py", "gamefinder.py", "openmw_mods.py", "runs.py", "savesync_app.py", "icon.png", "glove.png",
                 "pad.png", "crt.png"):
        src, dest = src_dir / name, home / name
        if src.exists() and src.resolve() != dest.resolve():
            shutil.copy2(src, dest)
    script = home / "savesync.py"
    # The background copy must start on its own: a module missing from the list above
    # would otherwise only show up as a silent crash at login.
    check = subprocess.run([sys.executable, str(script), "--help"], cwd=str(home), capture_output=True,
                           text=True, stdin=subprocess.DEVNULL)
    if check.returncode != 0:
        last = (check.stderr.strip().splitlines() or ["(no output)"])[-1]
        raise SyncError(f"The copy of savesync in {home} doesn't start: {last}")
    return script


def cmd_install_autostart(args, home):
    Config(home)  # must be set up first
    script = install_script_copy(home)
    if sys.platform == "darwin":
        import plistlib
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        with open(plist_path, "wb") as f:
            plistlib.dump({
                "Label": LAUNCHD_LABEL,
                "ProgramArguments": [sys.executable, str(script), "serve"],
                "EnvironmentVariables": {"SAVESYNC_HOME": str(home)},
                "RunAtLoad": True,
                "KeepAlive": {"SuccessfulExit": False},
                "ProcessType": "Background",
                "StandardErrorPath": str(home / "launchd.log"),
            }, f)
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", domain, str(plist_path)], capture_output=True)
        time.sleep(1)
        subprocess.run(["launchctl", "bootstrap", domain, str(plist_path)], check=True)
        print(f"savesync now starts at login and is running. Log: {home / 'savesync.log'}")
    elif os.name == "nt":
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            pythonw = Path(sys.executable)
        startup = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        startup.mkdir(parents=True, exist_ok=True)
        (startup / "savesync.cmd").write_text(
            "@echo off\r\nchcp 65001 >nul\r\n"
            f'set "SAVESYNC_HOME={home}"\r\n'
            f'start "" "{pythonw}" "{script}" serve\r\n', "utf-8")
        stop_running_windows()  # so the new settings take effect
        time.sleep(1)
        start_background(home)
        print("savesync now starts when you sign in, and is running.")
        print("If Windows Firewall asks, allow Python on PRIVATE networks.")
        print(f"Log: {home / 'savesync.log'}")
    elif shutil.which("systemctl"):
        install_systemd(home, script)
    else:
        raise SyncError(f"Autostart isn't set up for this OS yet; add `{script} serve` to your startup apps.")


def start_background(home: Path):
    """Start the installed background `serve` now, without changing the start-at-login setup."""
    script = home / "savesync.py"
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], capture_output=True)
    elif os.name == "nt":
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            pythonw = Path(sys.executable)
        env = dict(os.environ, SAVESYNC_HOME=str(home))
        subprocess.Popen([str(pythonw), str(script), "serve"], env=env, close_fds=True,
                         creationflags=0x00000008 | 0x00000200)  # detached, own process group
    else:
        subprocess.run(["systemctl", "--user", "start", "savesync.service"], capture_output=True)


def _pythonw() -> Path:
    p = Path(sys.executable).with_name("pythonw.exe")
    return p if p.exists() else Path(sys.executable)


def windows_firewall_ok():
    """Can other devices reach savesync through Windows Firewall? True, False, or None if
    it can't tell. Either our own rule or the one Windows adds when you allow Python counts."""
    if os.name != "nt":
        return True
    exe = str(_pythonw()).replace("'", "''")
    ps = ("$exe = '" + exe + "'; "
          "$ok = Get-NetFirewallRule -Direction Inbound -Enabled True -Action Allow -ErrorAction SilentlyContinue | "
          "Where-Object { $_.DisplayName -eq 'savesync' -or (($_ | Get-NetFirewallApplicationFilter).Program "
          "-ieq $exe) } | Where-Object { $_.Profile -match 'Private|Any' }; "
          "if ($ok) { 'yes' } else { 'no' }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip().lower()
    return True if out.endswith("yes") else False if out.endswith("no") else None


def open_windows_firewall() -> bool:
    """Ask Windows (one admin prompt) to let other devices on private networks reach savesync."""
    exe = str(_pythonw())
    rules = (f'netsh advfirewall firewall delete rule name=savesync >nul & '
             f'netsh advfirewall firewall add rule name=savesync dir=in action=allow protocol=TCP '
             f'localport={HTTP_PORT} profile=private,domain program="{exe}" & '
             f'netsh advfirewall firewall add rule name=savesync dir=in action=allow protocol=UDP '
             f'localport={DISCOVERY_PORT} profile=private,domain program="{exe}"')
    ps = ("try { Start-Process cmd -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '/c "
          + rules.replace("'", "''") + "'; 'done' } catch { 'cancelled' }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return False
    return windows_firewall_ok() is True


def stop_running_windows():
    """End a background `serve` started earlier (wmic is gone from Windows 11, so use PowerShell)."""
    ps = ("Get-CimInstance Win32_Process -Filter 'Name like ''python%''' | "
          "Where-Object { $_.CommandLine -like '*savesync.py*serve*' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        print("Couldn't stop the running copy; sign out and back in to restart it.")


SYSTEMD_UNIT = Path.home() / ".config" / "systemd" / "user" / "savesync.service"


def install_systemd(home: Path, script: Path):
    """Linux (e.g. a Raspberry Pi): a systemd user service that also runs with nobody logged in."""
    SYSTEMD_UNIT.parent.mkdir(parents=True, exist_ok=True)
    SYSTEMD_UNIT.write_text(
        "[Unit]\n"
        "Description=savesync game save sync\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        f'Environment="SAVESYNC_HOME={home}"\n'
        f'ExecStart="{sys.executable}" "{script}" serve\n'
        "Restart=on-failure\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n", "utf-8")
    for cmd in (["daemon-reload"], ["enable", "savesync.service"], ["restart", "savesync.service"]):
        r = subprocess.run(["systemctl", "--user", *cmd], capture_output=True, text=True)
        if r.returncode != 0:
            raise SyncError(f"systemctl --user {' '.join(cmd)} failed: {r.stderr.strip()}")
    user = os.environ.get("USER") or Path.home().name
    if not Path(f"/var/lib/systemd/linger/{user}").exists():
        subprocess.run(["loginctl", "enable-linger", user], capture_output=True)
    print(f"savesync is running and starts at boot. Log: {home / 'savesync.log'}")
    if not Path(f"/var/lib/systemd/linger/{user}").exists():
        print(f"To keep it running when nobody is logged in, run:  sudo loginctl enable-linger {user}")


def load_app():
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import savesync_app
    return savesync_app


def cmd_install_shortcut(args, home):
    Config(home)
    for path in load_app().install_shortcut(home):
        print(f"Created {path}")


def cmd_uninstall_shortcut(args, home):
    removed = load_app().uninstall_shortcut()
    print("\n".join(f"Removed {p}" for p in removed) or "No shortcut found.")


def cmd_uninstall_autostart(args, home):
    if sys.platform == "darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path)], capture_output=True)
        if plist_path.exists():
            plist_path.unlink()
        print("Autostart removed and savesync stopped.")
    elif os.name == "nt":
        cmd = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "savesync.cmd"
        if cmd.exists():
            cmd.unlink()
        stop_running_windows()
        print("Autostart removed and savesync stopped.")
    elif SYSTEMD_UNIT.exists():
        subprocess.run(["systemctl", "--user", "disable", "--now", "savesync.service"], capture_output=True)
        SYSTEMD_UNIT.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        print("Autostart removed and savesync stopped.")
    else:
        print("Nothing to remove on this OS.")


# --------------------------------------------------------------------------- main

def setup_logging(home: Path, verbose: bool, to_file: bool):
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    if sys.stderr is not None:  # pythonw has no console
        h = logging.StreamHandler()
        h.setFormatter(fmt)
        log.addHandler(h)
    if to_file:
        home.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(home / "savesync.log", maxBytes=1_000_000,
                                                  backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="savesync", description="Sync game saves between devices on your home network.")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="set up this device")
    p.add_argument("--name", help="what to call this device (default: computer name)")
    p.add_argument("--code", help="pairing code from your first device")
    p.add_argument("--force", action="store_true", help="overwrite existing setup")
    p.set_defaults(fn=cmd_init)

    sub.add_parser("serve", help="run and sync continuously").set_defaults(fn=cmd_serve)

    p = sub.add_parser("sync", help="sync once and exit")
    p.add_argument("--dry-run", action="store_true", help="show what would change")
    p.add_argument("--peer", action="append", help="also sync with HOST[:PORT]")
    p.set_defaults(fn=cmd_sync)

    sub.add_parser("status", help="show setup and visible devices").set_defaults(fn=cmd_status)

    p = sub.add_parser("runs", help="list each game's playthroughs (characters) found in its saves")
    p.add_argument("game", nargs="?", help="only this game")
    p.set_defaults(fn=cmd_runs)

    p = sub.add_parser("find", help="search for a game on this device and sync its saves")
    p.add_argument("term", nargs="?", help="part of the game's name")
    p.add_argument("--list", action="store_true", help="only show what's found, don't add anything")
    p.set_defaults(fn=cmd_find)

    p = sub.add_parser("add-game", help="sync another save folder")
    p.add_argument("name")
    p.add_argument("path")
    p.set_defaults(fn=cmd_add_game)

    p = sub.add_parser("remove-game", help="stop syncing a save folder")
    p.add_argument("name")
    p.set_defaults(fn=cmd_remove_game)

    p = sub.add_parser("openmw-mods", help="sync OpenMW's mods and mod list between devices")
    osub = p.add_subparsers(dest="action", required=True)
    op = osub.add_parser("setup", help="start syncing OpenMW mods (on every device)")
    op.add_argument("--mods", help="folder holding your mod folders (default: found from openmw.cfg, "
                                   "or ~/Documents/Morrowind-Mods)")
    op.add_argument("--cfg", help="your openmw.cfg (default: OpenMW's usual place)")
    op.add_argument("--base", help="the base game's Data Files folder (default: found from openmw.cfg)")
    op.add_argument("--name", default="openmw-mods", help="name to sync under (same on every device)")
    osub.add_parser("status", help="show the mod list and what's still arriving")
    osub.add_parser("off", help="stop syncing OpenMW mods")
    p.set_defaults(fn=cmd_openmw_mods)

    p = sub.add_parser("add-peer", help="always sync with HOST[:PORT]")
    p.add_argument("host")
    p.set_defaults(fn=cmd_add_peer)

    p = sub.add_parser("vault", help="host or use a shared Save Vault folder")
    vsub = p.add_subparsers(dest="action", required=True)
    vp = vsub.add_parser("host", help="keep the vault on this device (default ~/SaveVault)")
    vp.add_argument("path", nargs="?")
    vp.add_argument("--name", help="name other devices see")
    vp.add_argument("--port", type=int, help=f"TCP port to listen on (default {HTTP_PORT})")
    vp = vsub.add_parser("connect", help="always sync through the vault at HOST[:PORT]")
    vp.add_argument("host", help="IP address or name, e.g. 192.168.1.20 or savepi.local")
    vp = vsub.add_parser("use", help="use a vault on a network drive or NAS")
    vp.add_argument("path")
    vp.add_argument("--name", help="name for a newly created vault")
    vsub.add_parser("off", help="stop hosting or using a vault")
    p.set_defaults(fn=cmd_vault)

    sub.add_parser("install-autostart", help="start at login").set_defaults(fn=cmd_install_autostart)
    sub.add_parser("install-shortcut", help="add a savesync app icon (Applications / Desktop / Start menu)"
                   ).set_defaults(fn=cmd_install_shortcut)
    sub.add_parser("uninstall-shortcut", help="remove the app icon").set_defaults(fn=cmd_uninstall_shortcut)
    sub.add_parser("uninstall-autostart", help="stop starting at login").set_defaults(fn=cmd_uninstall_autostart)

    args = ap.parse_args(argv)
    home = savesync_home()
    setup_logging(home, args.verbose, to_file=args.cmd == "serve")
    try:
        return args.fn(args, home) or 0
    except SyncError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

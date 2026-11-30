# savesync: share game saves between your devices over home wifi

A small Python tool (no extra installs) that keeps your game saves the same on
every device. You pick games by name, it finds their save folders, and from then
on any save you make reaches your other devices within about 30 seconds.

- **Save Vault.** One device can keep a normal folder (`~/SaveVault`) holding the
  newest copy of every save, one subfolder per game. Every device syncs through it,
  and you can open it in Finder or Explorer to grab, add or delete saves by hand.
- **Newest copy wins.** If you saved on the PC last, the Mac gets that version.
- **Deletes follow too.** Delete an old save in one place and it's removed everywhere.
- **Nothing is lost.** Before a file is overwritten or deleted, a copy goes to
  `~/.savesync/backups/` (and `SaveVault/.savesync-backups/` for the vault).
- **Private to your devices.** Devices only talk to others with the same pairing code;
  every message is signed and encrypted with it, and anything from outside your home
  network or VPN is ignored. See [Security](#security).

OpenMW saves only load if both devices have the same mod list, so savesync can sync
OpenMW's mods and mod list too. See [OpenMW mods](#openmw-mods).

## Get it

Download the latest version from https://github.com/jarridkam/savesync (green **Code**
button > **Download ZIP**), or `git clone https://github.com/jarridkam/savesync.git`.
Unzip it anywhere; setup copies what it needs into `~/.savesync`.

## Setup

You need Python 3.8 or newer on each device.
- **Mac:** already installed if `python3 --version` works in Terminal; otherwise get it from python.org.
- **Windows:** install from python.org (tick **"Add python.exe to PATH"**), or run `winget install Python.Python.3.13`.

On Windows, type `python` wherever this guide says `python3`.

### 1. First device

```bash
python3 savesync.py init
```

This prints a pairing code like `H8NB-86K6-ZK4U-M8CC` (keep it private), then asks
which games to sync:

```
Search for a game (part of its name, Enter when done): openmw
  1) OpenMW  [app]
  2) OpenMW-Morrowind  [folder]
Which game? [1-2, Enter = 1, q = skip]:
Looking for OpenMW's saves...
  1) ~/Library/Application Support/openmw/saves
     6 files, 9.8 MB, last changed 30 minutes ago (folder named 'saves')
Which folder holds the saves? [1-1, Enter = 1, q = skip]:
Name for this game [openmw]:
Added: 'openmw' syncs ~/Library/Application Support/openmw/saves
```

### 2. Choose where the Save Vault lives

Pick the device that's on and connected most often, usually a desktop PC:

```bash
python3 savesync.py vault host
```

That creates `~/SaveVault` on that device. The other devices find it on their own.
To browse the vault from your other computers too, share that folder:
- **Mac:** System Settings > General > Sharing > File Sharing > (i) > add `SaveVault`.
- **Windows:** right-click `SaveVault` > Properties > Sharing > Share.

With a vault, every device syncs with the vault alone: a save made on one device lands
in the vault, and the next device picks it up from there, so the two devices never
have to be on at the same time (only the host does). The host's own saves go into the
vault on its own disk. When the host also plays with OpenMW mod sync, the mods in the
vault are hard links to its mods folder, so they take no extra space. (A file you edit
in place in that mods folder, say an `.ini`, changes in the vault at the same moment,
since both names point at the same file; savesync notices on its next scan and sends
the change on like any other.)

The vault is optional. Without one, devices sync directly with each other whenever
both are on.

On a **Windows PC** you can do all of the setup in one go: double-click
**`setup-windows.bat`**. It pairs the PC, lets you search for games, offers to keep
the vault there, opens Windows Firewall for savesync (click Yes on the prompt),
warns you if the network is set to Public, starts savesync in the background and
adds the savesync icon to the Desktop and Start menu.

### 3. Every other device

```bash
python savesync.py init --code H8NB-86K6-ZK4U-M8CC
```

Devices on the same wifi find the vault host on their own. If they don't (some
routers block it), or the host is somewhere else, set it by hand:

```bash
python3 savesync.py vault connect 192.168.1.20
```

The host's address can be an IP or a name such as `gamepc.local` or `savepi.local`, plus
`:PORT` if you changed the port. `vault host` prints the exact command to use.

Search for the same games. When it asks for a name, it lists the names your other
devices already use. Pick the same name so they sync together.

### 4. Start it on each device

```bash
python3 savesync.py install-autostart
```

From then on it runs in the background and starts at login.

- **Windows:** if a Windows Firewall popup appears, allow Python on **Private networks**.
  If you missed it, the app shows a **Let devices connect…** button under Other devices:
  click it and say Yes to Windows.
- **Mac:** if a popup asks to let Python find devices on your local network, click **Allow**.

Run `install-autostart` again whenever you change settings (add a game, set up a vault)
to restart it.

### 5. Add the savesync app icon

```bash
python3 savesync.py install-shortcut
```

- **Mac:** adds **savesync** to Applications (find it with Spotlight or Launchpad, or drag it to the Dock).
- **Windows:** adds a savesync icon to the Desktop and the Start menu (`setup-windows.bat` does this for you).
- **Linux / Raspberry Pi:** adds it to the applications menu.

The app shows whether syncing is running, your games and when they last changed,
the vault, and the other devices on your network. From there you can add games
(search, pick, done), sync right now, set up or connect to a vault, copy your
pairing code, and turn syncing on or off. Everything it does is also available
from the commands below. On a computer that isn't set up yet, the app walks you
through setup instead.

### Check it's working

Open the app, or run:

```bash
python3 savesync.py status
```

## How the game search works

It doesn't contain a list of games or save paths. It:

1. lists what's installed on this device: apps, Steam and Epic games, Windows'
   installed programs, and folders in `~/Games`;
2. for Steam games, reads Steam Cloud's own list of save files, which names the
   exact save folder;
3. otherwise looks in the places games usually write data (Application Support,
   AppData, Documents, My Games, Saved Games, `~/.config`, the game's own folder) for
   folders named after the game that look like saves (`Saves`, `SaveGames`, save files);
4. shows the best matches with file count, size and when they last changed, so you
   can see which one is really in use.

If a game has never saved on this device it can't find anything yet. Play and save
once, then search again. You can always add a folder by hand:
`add-game NAME "/path/to/saves"`.

## Everyday use

Nothing to do. Play on the Mac, save, go to the PC, and the save is there.
Play on one device at a time; if you save on both before they reconnect, the
newest save wins and the other is kept in backups.

The OpenMW save list only refreshes when you open the Load menu. If a save just
arrived and you don't see it, back out of the menu and open it again.

| Command | What it does |
|---|---|
| `find [NAME]` | Search for a game and start syncing its saves |
| `find --list NAME` | Only show what the search finds |
| `status` | Show games, the vault, and the other devices this one can see |
| `runs [GAME]` | List each game's runs (characters / playthroughs), see [Runs](#runs) |
| `sync` | Sync once right now (add `--dry-run` to only preview) |
| `serve` | Run in the foreground and show what's happening (Ctrl+C to stop) |
| `vault host [FOLDER]` | Keep the Save Vault on this device (default `~/SaveVault`) |
| `vault host --port 50000` | Same, listening on a different port |
| `vault connect HOST[:PORT]` | Always sync through the vault at that address |
| `vault use FOLDER` | Use a vault on a NAS or network drive, e.g. `/Volumes/Saves` or `\\NAS\Saves` |
| `vault off` | Stop hosting or using a vault |
| `add-game NAME FOLDER` | Sync a folder by hand |
| `remove-game NAME` | Stop syncing a game (its files are left alone) |
| `add-peer 192.168.1.20` | Always try this address too, for networks that block auto-discovery |
| `openmw-mods setup` / `status` / `off` | Sync OpenMW's mods and mod list too (see [OpenMW mods](#openmw-mods)) |
| `uninstall-autostart` | Stop starting at login |
| `install-shortcut` / `uninstall-shortcut` | Add or remove the savesync app icon |

Log file: `~/.savesync/savesync.log` (Windows: `C:\Users\<you>\.savesync\savesync.log`).

### Vault on a NAS or network drive

If you have a NAS or a router with a USB drive, the vault can live there instead
and no device has to stay on. Make a shared folder, connect to it on each device
(Mac: Finder > Go > Connect to Server, tick "Remember password", and add it to
Login Items so it reconnects; Windows: map it as a drive), then on each device run:

```bash
python3 savesync.py vault use "/Volumes/Saves"
```

### Vault on a Raspberry Pi

A Pi makes a good vault host: it's always on and uses very little power, and a Pi 3
is plenty for save files. Use Raspberry Pi OS, which already has Python. Copy this
folder to the Pi, then:

```bash
python3 savesync.py init --name savepi --code H8NB-86K6-ZK4U-M8CC
python3 savesync.py vault host
python3 savesync.py install-autostart
```

Press Enter when it asks for games; the Pi doesn't play any. `install-autostart` sets
up a systemd service that starts at boot, even when nobody is logged in. If it prints
a `sudo loginctl enable-linger` command, run that once. Give the Pi a fixed address in
your router, or use its name (`savepi.local`), and run `vault connect savepi.local` on
any device that doesn't find it automatically.

**Moving the vault** (e.g. from the PC to the Pi): stop savesync on the old host, copy
its whole `SaveVault` folder to the new host, including the hidden
`.savesync-vault.json`, run `vault host <that folder>` there, and run `vault off` on
the old host. The vault keeps its identity, so nothing is re-synced or lost. (If you
start with an empty vault instead, the devices just fill it up again.)

## Runs

Pick a game and click **Runs…** to see its playthroughs: each character, with
class or race, level, where the newest save is, the in-game day, how many saves it
has and when it was last played. Pick a run to see its saves. On the command line:
`python3 savesync.py runs`.

savesync reads this from the saves themselves, recognizing the file format rather
than the game:

- **TES3 saves** (OpenMW `.omwsave`, Morrowind `.ess`): name, class, level, place, day.
- **Creation engine saves** (Skyrim, Fallout 4): name, race, level, place, plus the
  character id in the file name.
- **Anything else**: one run per character folder (`Marie_123456789/`), or by file name
  with slot numbers, dates and words like "autosave" removed (`Rex_2024-05-01.sav` and
  `Rex_autosave.sav` are both "Rex").

Saves of the same name and class (or race) in the same folder count as one run, so
two characters both named "Blue" are told apart when their class differs, but not when
everything matches. This only shows what's there; every save still syncs.

## OpenMW mods

OpenMW saves only load with the same mods in the same order, so savesync can keep the
mods and the mod list the same on every device too. There's nothing to set up: once
OpenMW's saves are synced, savesync turns mod sync on by itself. If another device (or the
vault) already shares a mod list, this device follows it; otherwise a device that has mods
shares its own. To pick which device's mods win, start savesync on that one first.

- **The mods** are synced like a game named `openmw-mods`: the folder holding your mod
  folders (found from your `openmw.cfg`, e.g. `Documents\Morrowind-Mods`). Only the mod
  folders your mod list uses are synced, so old copies and downloaded archives stay put.
  Overwritten mod files aren't copied to backups first (they'd fill the disk).
- **The mod list** (`data=`, `content=`, `fallback-archive=` and `groundcover=` in
  `openmw.cfg`) can't be copied as a file, because its paths differ between a PC and a
  Mac. savesync writes it to `savesync-openmw-modlist.json` in the mods folder with
  paths relative to it, and the base game's `Data Files` as "the base game". When a
  newer list arrives, savesync rewrites that device's `openmw.cfg` with its own paths,
  once the mods it needs have arrived. Everything else in `openmw.cfg` is left alone,
  and the old file is kept as `openmw.cfg.savesync-<date-time>.bak`.
- **Change mods on either device.** Edit the mod list in the OpenMW launcher (or by
  hand) and the other devices follow. A mod you take out of the list stops syncing but
  isn't deleted anywhere.
- **The base game isn't synced.** Each device needs its own Morrowind (Steam, GOG...).
  If savesync can't find its `Data Files`, run
  `openmw-mods setup --base "/path/to/Morrowind/Data Files"`.
- **Mods you already have aren't downloaded again**, even if your folders are named
  differently from the other device's: savesync looks for an identical file in the mod
  folders your `openmw.cfg` used before and links or copies it locally.
- The first sync of mods you don't have yet can be several GB; it runs in the
  background, and saves keep syncing first.

Check on it with `python3 savesync.py openmw-mods status`. To stop, remove `openmw-mods`
from the app's game list (or run `openmw-mods off`); it then stays off. `openmw-mods setup`
turns it on by hand (`--mods FOLDER`, `--base FOLDER`).
Large files (over 16 MB, such as `.bsa` archives) travel in pieces, which needs this
savesync version on both devices.

## Sharing savesync with other people

Nothing in savesync is tied to this setup. There are no built-in game paths,
addresses or names, so you can give the `savesync` folder to anyone:

- Each household runs `init` once and gets its own pairing code. Devices only ever
  talk to devices with the same code, so several households can use savesync on one
  network without seeing each other's saves.
- Each household picks its own vault host: any always-on computer or Pi, with
  `vault host`, then `vault connect <address>` wherever discovery doesn't reach.

savesync is made for home networks, and by default it refuses anything that doesn't
come from one (see below). To reach a vault from outside the house, put the devices on
a private VPN such as Tailscale or WireGuard, then use the host's VPN address with
`vault connect`. Don't forward its ports on your router.

## Security

savesync listens on your network, so it's built so that a stranger on the same wifi,
a device that got hacked, or a bot scanning the internet can't read your saves, change
them, or use the port as a way in. In short:

- **Nothing happens without the pairing code.** Every request and reply carries a
  signature (HMAC-SHA256) made with keys derived from the code (PBKDF2, 100,000 rounds).
  A request that isn't signed correctly is rejected from its headers alone: the body is
  never read, nothing is stored, and the reply says only "unauthorized" (plus savesync's
  version number, so a device running an older version can tell you to update). The listing of
  games, the device name and the version are only given to devices that have the code.
- **Saves are encrypted in transit.** Request and reply bodies (save files, file lists)
  are encrypted with a per-message key, so someone recording your wifi traffic sees
  only noise. Headers only carry the signature, a timestamp and random nonces.
- **Replays don't work.** Every message has a one-time nonce and a timestamp; a captured
  message can't be sent again, and messages more than 5 minutes old are refused. Replies
  are bound to the request they answer, so they can't be swapped or altered.
- **Only home-network addresses are accepted.** Connections and discovery packets from
  public internet addresses are dropped before any data is read, even if a port got
  forwarded by mistake. Private ranges (10.x, 172.16-31.x, 192.168.x), link-local and
  VPN ranges such as Tailscale's 100.64.x are allowed. If you really need to accept
  public addresses, set `"allow_public": true` in `~/.savesync/config.json`.
- **Brute force is slow.** New pairing codes have 16 characters (80 bits), codes under
  12 characters are refused, deriving the keys is deliberately slow, and an address that
  sends 10 bad requests within a minute is ignored for a minute.
- **File paths are checked.** A device with the code can only read and write files
  inside the save folders you chose (and inside the vault), never anywhere else. Paths
  with `..`, drive letters or backslashes are refused. One exception: with OpenMW mod
  sync on, the mod folders your `openmw.cfg` used before setup (and, on a vault host,
  its own mods folder) are also searched for files to reuse, so a device with the code
  can get a copy of a file from them if it knows that file's SHA-256 hash.
- **No surprises in the logs.** Names and text sent by other devices are trimmed to
  printable characters before they're logged or shown.

What it does **not** protect against: anyone who has your pairing code is trusted
completely, like a family member with a key to the house. They can read, change and
delete the saves you chose to sync (backups are kept). Treat the code like a wifi
password: don't post it, and run `init --force` with a new code on every device if it
leaks. savesync doesn't try to hide which port it's listening on, and like any program
on your computer it's only as safe as the computer itself.

Every device must run the same savesync version: version 3 changed the protocol, so
after updating one device, update them all (copy the new files over and run
`install-autostart` again). A device on an older version shows up in the log as
"runs savesync 2, this device runs 3".

## Troubleshooting

- **`status` shows nothing.** Make sure `serve` is running on the other device and
  both are on the same wifi. Some routers block discovery ("AP/client isolation",
  common on guest networks). If so, use `add-peer <other device's IP>`; `status` shows
  each device's IP.
- **"rejected us".** The pairing codes don't match, or a device's clock is more than 5
  minutes off. Turn on automatic date and time. If it says the other device runs a
  different savesync version, update both to the same files.
- **"not a home-network address".** The other device reached you from a public IP
  address. Normally that means a router or VPN is set up unusually; see [Security](#security).
- **A game syncs on one device but not the other.** Check that both use the same game
  name (`status` lists them).
- **"is still scanning … for the first time".** The other device is hashing a big folder
  (a mods folder can be several GB) for the first time. It answers right away with how far
  it is, and syncing starts on its own when the scan is done. The hashes are kept in
  `~/.savesync/hashes/`, so this only happens once per folder.
- **Restore an old save.** Copy it back from `~/.savesync/backups/<game>/<date-time>/`.

## Later: 3DS and Vita

Those consoles can't run Python, but homebrew FTP servers (ftpd on 3DS, VitaShell
on Vita) give access to their SD cards. The sync code works with any device that can
list, read, write and delete files, so adding them means writing an FTP device type
alongside the current ones (`HttpPeer`, `LocalPeer` in `savesync.py`). The vault host
would be the natural device to fetch from the consoles whenever they're on the network.

## Network details

- TCP port 47821 for file transfer, UDP port 47820 for discovery. Both only accept
  signed messages from the home network; see [Security](#security).
- Config and sync history: `~/.savesync/` (set `SAVESYNC_HOME` to use another folder).

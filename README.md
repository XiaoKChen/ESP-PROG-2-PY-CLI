# ESP-Prog-2 Flasher

A `uv`-run Python **TUI/CLI** (v4.2.0) for flashing Normal Corporation's boards. A
keyboard-driven dashboard (or headless flags) covers four jobs:

![ESP-Prog-2 Flasher dashboard: filter, "/" commands, SOLO flash wizard, run view](docs/images/tui-demo.gif)

1. **Flash an RA4M1 bootloader (and application) to a target board** through the
   probe (auto-detects the ESP-Prog-2 on Espressif's USB VID `0x303A`/PID `0x1002`, detects whether the
   target MCU is connected, and programs it with **pyOCD**). It can optionally
   write a **device config block** into the target's data flash (`0x40101C00`) —
   **custom USB DFU manufacturer/product names** the bootloader advertises in DFU
   mode, plus the **per-device bootloader CAN ID pair** (host→boot / boot→host).
   Beside it, it can write a **unit serial** such as `A7-1000-IDU`, so the
   bootloader can report which unit a board is.
   Once the bootloader is in place it can also **flash an application `.bin`**
   (e.g. a PlatformIO/Arduino build) to the target's application region
   (`0x4000`) over SWD — the same image `pio run -t upload` sends over DFU, but
   pushed through the probe. It programs the application region only, leaving the
   bootloader untouched, and at `0x4000` also erases the bootloader's metadata
   block (`0x3F800`) so the bootloader boots the new app.
2. **Flash the PSoC 6 on the IDU Radar board** — writes the bundled full image
   (bootloader + App1, `hex/psoc6_radar_full_image.hex`) to the PSoC 62S3's main
   flash over SWD with pyOCD. See [PSoC 6 (IDU Radar)](#psoc-6-idu-radar).
3. **Set up a SOLO ODU, IDU or IDU Interaction board (ESP32-S3)** over the
   board's **own** USB port — writes the Embedded-CAN-Bootloaders bundle plus
   the board's `cancfg` (device config block, board profile and, if given, a
   unit serial such as `S3-001-IDU`) with
   **esptool**. The same port can provision or read just the `cancfg` of an
   ESP32-S3 CAN node. See
   [SOLO boards](#solo-boards-esp32-s3) and
   [ESP32-S3 CAN node config](#esp32-s3-can-node-config-cli-only).
4. **Reflash the ESP-Prog-2's own firmware** — writes the bundled
   `firmware/esp-prog2.bin` to the probe's ESP32-S3 with **esptool**.

Default target: **Renesas RA4M1 / R7FA4M1AB** (the MCU on an Arduino UNO R4 Minima).
Default target firmware: bundled `hex/bootloader-uno_r4.hex` (the Embedded-CAN-Bootloaders CAN + DFU bootloader, release `c-cpp-ra4m1-v1.3.0`).
Default probe firmware: bundled `firmware/esp-prog2.bin` — a **custom esp-usb-bridge
build** (SWD/CMSIS-DAP interface + mass storage disabled). The stock launchpad image is
JTAG-mode with an MSC drive and does **not** work with pyOCD; see
[`firmware/README.md`](firmware/README.md) for the why and the rebuild recipe.

## Install (prebuilt binary)

Standalone binaries for Windows/macOS/Linux are attached to every
[GitHub release](https://github.com/XiaoKChen/ESP-PROG-2-PY-CLI/releases).
The repo is currently **private**, so the installers download through the
[GitHub CLI](https://cli.github.com/) — run `gh auth login` once first.
From a clone of this repo:

```sh
scripts/install.sh        # macOS / Linux → ~/.local/bin/esp-prog2-flasher
```

```powershell
.\scripts\install.ps1     # Windows → %LOCALAPPDATA%\Programs\esp-prog2-flasher (added to user PATH)
```

Both take an optional version (e.g. `scripts/install.sh v1.0.0`,
`.\scripts\install.ps1 -Version v1.0.0`); the default is the latest release.
If `esp-prog2-flasher` is already on your PATH, the scripts report the existing
install and prompt `Replace it? [y/N]` (default: keep). In a non-interactive /
non-TTY shell they skip the prompt and keep the existing install.
Or skip the scripts and grab an asset directly:

```sh
gh release download --repo XiaoKChen/ESP-PROG-2-PY-CLI --pattern esp-prog2-flasher-linux   # or -macos / -windows.exe
```

> If the repo goes public, the scripts fall back to plain
> `curl`/`Invoke-WebRequest` against the release URLs — no `gh` needed.

## Setup

Requires [uv](https://docs.astral.sh/uv/). Everything runs through it — no
manual venv or pip.

```sh
uv sync          # create .venv from uv.lock
```

## Run it

```sh
uv run esp-prog2-flasher          # launch the interactive TUI
```

![Dashboard with a SOLO preset selected: targets on the left, its details and commands on the right](docs/images/tui-dashboard.png)

The TUI is a keyboard-driven dashboard in the style of
[TTSSH](https://github.com/XiaoKChen/TTSSH):

- **Header**: the version, then the probe, the ESP-Prog-2 serial port and the
  last detected RA4M1 state (`✓ probe ESP-Prog-2 · COM72 · ✓ RA4M1 blank`).
- **Targets** (left): a tree of what can be flashed, grouped by chip and link:
  `RA4M1 · SWD` (*Bootloader + config*, *Application*), `PSoC 6 · SWD`
  (*Full image*), `SOLO boards · USB` (one row per preset) and
  `ESP-Prog-2 · USB` (*Probe firmware*). Each row shows its image, or a SOLO
  preset's layout and CAN IDs. `enter`, `→` and `←` fold a group. Below, a
  `── Recent ──` section lists this session's runs, newest first: target,
  port or image, `✓`/`✗` and how long ago. Recents, settings, the selection and
  folded groups are remembered between launches (see
  [Saved state](#saved-state)).
- **Details** (right): the selection's settings (chip, image path, address or
  layout, USB names and CAN IDs, port, TWAI pins and bitrate, detect state,
  last run), then the commands valid for it. Hidden below 80 columns. On a SOLO
  row, `Record` names the board-profile record the selected bundle will write
  (`v1`, `v2`, or `v?` with the note `v2 needs bundle ≥ 1.3.0` when a tag or
  folder does not say), and `Holds`/`I2C` summarise that record, e.g.
  `10 LOW · GPIO21 HIGH` and `0x2C: 5 writes`; the confirm summary and `/ r`
  give the full masks.
- **Status line**: `✓` success, `!` warning, `✗` error, cleared after a few
  seconds; a spinner while a job runs.
- **Footer**: the keys for the current screen.

### Typing and commands

On every list, **typing filters the list**; there are no single-letter action
keys. Any character except `/` goes into the filter shown in the panel title,
`backspace` edits it and `esc` clears it. While filtering, the tree turns into
a flat list of matching targets (with their group) and recents.

**`/` opens the command popup**: a small box listing the commands valid for
the current screen and selection. The next key runs one and closes the popup;
`esc` or a second `/` just closes it, and any other key closes it with a
`no shortcut` message. Dashboard commands (after `/`):

| Key | Command | Offered on |
|---|---|---|
| `d` | detect the chip over SWD (the PSoC 6 row checks the PSoC 6, the others the RA4M1) | RA4M1 rows, PSoC 6 |
| `f` | pick the image file in the file browser | RA4M1 rows, PSoC 6 |
| `e` | edit config: USB device (known, or *Custom…* with its CAN IDs) and manufacturer; on a SOLO row, the manufacturer | RA4M1 bootloader, SOLO |
| `p` | pick the board's own port | SOLO |
| `b` | bundle source: a release tag (fetched with `gh`) or an unzipped bundle folder | SOLO |
| `a` | optional app `.bin` for `ota_0` | SOLO |
| `m` | toggle migrate-from-stock (erase `0x10000`–`0x1FFFF` first; always on for the Interaction) | SOLO |
| `n` | provision the preset's cancfg, like `--provision-node` | SOLO |
| `r` | read the board's config, like `--read-node-config` | SOLO |
| `g` | get Espressif's official (JTAG) probe image, saved beside the bundled build | ESP-Prog-2 |
| `c` | forget the saved state (deletes the file, resets this session to the defaults) | everywhere |
| `l` / `?` / `q` | session log / full help / quit | everywhere |

### Saved state

The TUI remembers its choices between launches in one JSON file per user:
`%APPDATA%\esp-prog2-flasher\state.json` on Windows, otherwise
`$XDG_CONFIG_HOME/esp-prog2-flasher/state.json` (default
`~/.config/esp-prog2-flasher/state.json`).

- **What:** the bootloader, application, PSoC 6 and SOLO settings (images, device
  and names, custom CAN IDs, SOLO port, bundle, app, migrate flag), the
  last 10 Recent runs, the selected row, folded groups and, per picker kind
  (`.hex`, app `.bin`, bundle folder), the last 5 files picked, listed under
  `── Recent ──` at the top of the file browser. Nothing sensitive is stored.
  A unit serial is never saved: it belongs to one board, so every RA4M1
  bootloader flash, SOLO flash and SOLO provision asks for it again, starting
  blank. A SOLO config read shows the board's serial in the status line and
  the session log only; its saved result just says `unit serial: set`.
- **When:** written atomically after every edit, confirmed run or fold, and on
  quit. Headless flags never read or write it.
- **Bad or moved files:** a saved path that no longer exists falls back to its
  default (the bundled image, or empty) with one `!` status line; so does a saved
  `dfu_minima.hex`, the bootloader bundled before `bootloader-uno_r4.hex`. The
  bundled images themselves are not saved as paths, so they always follow the
  current build. A saved setting this version no longer has is ignored; a
  saved Embassy toggle that was on gives one `!` line at the next launch (kept
  in full in the session log, `/ l`), because the app now flashes at `0x4000`
  instead of `0x8000`. A corrupt file
  is ignored with a `!` line and replaced on the next save. A file from a newer
  version, or in an unknown format, is ignored and never overwritten; `/ c`
  deletes it.
- **Opting out:** `/ c` forgets the saved state; `--no-state` skips loading and
  saving it for that launch (tests, CI, kiosk benches).

### Flashing

`enter` on a target runs its **wizard**: one field at a time, prefilled with
the current choice so `enter` accepts it. Completed fields stay listed above
the current one, `shift+tab` steps back and `esc` backs out. Pick-lists
(devices, ports, files) filter as you type, and *Browse…* opens the file
browser.

| Target | The wizard asks |
|---|---|
| RA4M1 bootloader | the `.hex` (bundled `bootloader-uno_r4.hex` by default); the USB device: *Keep bootloader default* (no config block), a known device (its CAN IDs are fixed from the board table) or *Custom…* (a name and an optional CAN ID pair, both or neither); the USB manufacturer; with a device, the unit serial (blank = none, and a serial already on the board is kept; see [Unit serial](#unit-serial)) |
| RA4M1 application | the `.bin`. The TUI always writes it at `0x4000`; a board still on the first 32 KB Embassy bootloader needs the headless `--flash-app … --app-address 0x8000` instead |
| PSoC 6 | the `.hex` (the bundled full image by default); see [below](#psoc-6-idu-radar) |
| SOLO board | the board's own port, picked from the detected ports (the ESP-Prog-2 bridge is marked as not a SOLO board) or typed; the bundle source; the unit serial (blank = none, and a serial already on the board is kept; see [Unit serial](#unit-serial)). The app, migrate flag and manufacturer come from `/ a`, `/ m` and `/ e` |
| ESP-Prog-2 | nothing: the bundled `esp-prog2.bin` goes to the ESP-Prog-2's serial port |

The RA4M1 rows need a Detect that found the RA4M1; one runs at start-up and
`/ d` repeats it.

![The "/" command popup on a SOLO preset](docs/images/tui-commands.png)

**Every flash, erase or provision asks first.** The wizard ends on a summary:
the chip or board, the image(s), the address range or layout, for an RA4M1
application what happens to the bootloader's metadata block at `0x3F800`
(erased, or overwritten by the image) and, for config writes, the
manufacturer, product and CAN IDs, plus the unit serial (flagged when
it is not in the standard form, and on a SOLO board when it is longer than the
31 characters the updater shows over USB; left blank, the row says a serial
already on the board is kept). **`y`** starts the write,
**`n`** or **`esc`** cancels. An application image outside the bootloader's app
range (or empty) shows a **Refused** row instead, and `y` does nothing: only
`n` or `esc` leaves. Reading a config, detecting and downloading the
official image never ask. A running job shows a spinner, a progress bar and
its log; `esc` goes back to the dashboard while it keeps running, and no
other write starts until it finishes. When it ends, the result shows in the
status line and under Recent; `/ l` shows the whole session log.

![The SOLO flash wizard's confirm step](docs/images/tui-solo-confirm.png)

### Keybindings

The TUI shows the same table with `/` `?`.

| Where | Key | Action |
|---|---|---|
| Every list | `↑`/`↓`, `pgup`/`pgdn`, `home`/`end` | move |
| | any character except `/` | filter the list |
| | `backspace` | edit the filter |
| | `esc` | clear the filter, or go back one screen |
| | `/` | open the command popup (`esc` or `/` closes it) |
| | `ctrl+c` / `ctrl+q` | quit (works everywhere) |
| | `/` `l` / `/` `?` / `/` `q` | session log / full help / quit |
| Dashboard | `enter` | run the target's wizard, fold a group, or rerun a recent run |
| | `→` / `←` | expand / collapse a group; `←` on a target selects its group |
| | `/` `d` `f` `e` `p` `b` `a` `m` `n` `r` `g` | the commands above |
| Wizard | `enter` | accept the field (or the highlighted choice) and go on |
| | `shift+tab` | previous field |
| | `esc` | back out to where the wizard started |
| y/n questions | `y` / `n` or `esc` | start the write / cancel |
| Run view | `esc` | back to the dashboard; the job keeps running |
| Folder browser | `enter` | open the folder, or pick the file |
| | `←` or `backspace` on an empty filter | parent folder (a drive list at a Windows drive root) |
| | `/` `.` | use this folder (when picking a folder) |
| | `/` `t` | type a path (`~` is expanded) |
| Log, help | `↑`/`↓`, `pgup`/`pgdn` | scroll |
| | `esc` | back |

In text fields every key, `/` included, is typed literally.

![The RA4M1 bootloader wizard's USB device step: known devices with their fixed CAN IDs](docs/images/tui-device.png)

### Headless / scripting

```sh
uv run esp-prog2-flasher --version          # print the version, exit
uv run esp-prog2-flasher --list             # list connected probes + serial ports
uv run esp-prog2-flasher --detect           # print probe+target status, exit
uv run esp-prog2-flasher --flash            # flash the RA4M1 bootloader (bundled hex)
uv run esp-prog2-flasher --flash --hex path/to/other.hex
uv run esp-prog2-flasher --flash --product "IDU Controller"                 # also write the device config block
uv run esp-prog2-flasher --flash --product "IDU Controller" --manufacturer "Acme"
uv run esp-prog2-flasher --flash --product "My Custom Board" --boot-cmd-id 0x700 --boot-reply-id 0x701
uv run esp-prog2-flasher --flash --product "IDU Controller" --serial A7-1000-IDU   # also write this board's unit serial
uv run esp-prog2-flasher --flash --product "IDU Controller" --clear-serial        # or remove the unit serial on the board

uv run esp-prog2-flasher --flash-app path/to/firmware.bin        # flash an app .bin to the RA4M1 app region (0x4000), erase the metadata block at 0x3F800
uv run esp-prog2-flasher --flash-app path/to/firmware.bin --app-address 0x8000   # override the base address, here for a board still on the first 32 KB Embassy bootloader; skips the 0x3F800 erase (the image may still cover it); the address must be at least 0x4000 and the image must end by 0x40000, or nothing is flashed

uv run esp-prog2-flasher --detect --psoc6   # detect a PSoC 6 target (IDU Radar) instead of the RA4M1
uv run esp-prog2-flasher --flash-psoc6      # flash the PSoC 6 with the bundled hex (bootloader + App1)
uv run esp-prog2-flasher --flash-psoc6 --hex path/to/psoc6.hex

uv run esp-prog2-flasher --flash-probe       # flash the bundled SWD firmware (needs download mode)
uv run esp-prog2-flasher --flash-probe --port COM110   # required when only a download-mode port is present
uv run esp-prog2-flasher --flash-probe --probe-bin path/to/other.bin
uv run esp-prog2-flasher --update-probe-fw   # fetch official JTAG image as esp-prog2-official-jtag.bin (reference)

uv run esp-prog2-flasher --provision-node --port COM7 --product "IDU Radar"   # ESP32-S3 CAN node config (see below)
uv run esp-prog2-flasher --provision-node --port COM7 --product "SOLO IDU Controller" --serial S3-001-IDU   # also write this board's unit serial
uv run esp-prog2-flasher --provision-node --port COM7 --product "SOLO IDU Controller" --clear-serial        # or remove it
uv run esp-prog2-flasher --read-node-config --port COM7

uv run esp-prog2-flasher --flash-solo idu --port COM7 --bundle path/to/bundle   # SOLO board (see below)
uv run esp-prog2-flasher --flash-solo idu --port COM7 --serial S3-001-IDU       # also write this board's unit serial
uv run esp-prog2-flasher --flash-solo idu --port COM7 --clear-serial            # or remove it
```

`--freq <hz>` overrides the SWD clock for target flashing (default 1 MHz).
`--no-state` (TUI only) skips loading and saving the [saved state](#saved-state).
`--flash-probe` without `--port` only auto-detects the running bridge
(`303A:1002`). Every ESP32-S3 on USB-Serial-JTAG, a SOLO board included, shows
up as `303A:1001`, which may be the ESP-Prog-2 in download mode or a SOLO board,
so when only such ports exist it exits `2`, lists them and asks for `--port`.
`--list` labels them `ESP32-S3 download mode — ESP-Prog-2 or a SOLO board`. The
TUI's probe flash likewise makes you pick the port from the list (nothing is
preselected) and the header never calls a `303A:1001` port the ESP-Prog-2.
`--detect` exit codes: `0` target/probe OK, `2` no probe found.

`--product DEVICE` writes the device config block alongside the bootloader flash.
`--manufacturer NAME` sets the manufacturer string (max 32 ASCII chars, default
`Normal Corporation`) and only takes effect when a `--product` is given. Omit
`--product` and, on an interactive terminal, `--flash` prompts you to pick a
device (or skip); non-interactively it writes no block and the bootloader keeps
its compiled-in defaults.

A **known device** (from the list below) has its boot CAN ID pair fixed from the
board table — passing `--boot-cmd-id`/`--boot-reply-id` for one is rejected. Any
other `--product` value is a **custom device** whose CAN IDs you may set with
`--boot-cmd-id ID` and `--boot-reply-id ID` (given together; hex like `0x700` or
decimal, `0x000..0x7FF`). Omit both to keep the bootloader defaults
(`0x79E`/`0x79F`). Known `--product` values:

- `ODU Controller`, `ODU Superheat`, `ODU Air Sensor`, `ODU Power Board`
- `IDU Controller`, `IDU Power Board`, `IDU Radar`, `IDU Articulation`, `IDU Air Sensor`
- `SOLO ODU Controller`, `SOLO IDU Controller`, `SOLO IDU Interaction` (the
  SOLO presets; see [SOLO boards](#solo-boards-esp32-s3))

#### Unit serial

`--serial TEXT` writes a per-board serial (e.g. `A7-000-IDU`, `A7-1000-IDU`,
`A7-999999-ODU`, or `S3-001-IDU` on an ESP32-S3 board) alongside the config
block, so the bootloader or updater can report which unit a board is. It works
with `--flash` (RA4M1), `--provision-node` and `--flash-solo` (ESP32-S3), and
in the TUI's bootloader flash, SOLO flash and SOLO provision. It is free text:
up to 32 printable ASCII characters, with no space at either end and no comma
(the serial is shown as the USB serial-number string, and Windows ignores a USB
serial number that has a comma). The same rule applies to `--serial`, the
prompt and the TUI on every target. `--clear-serial` removes the serial
instead (CLI only; see *Clearing it* below).

- **A separate record.** The serial goes in its own 44-byte *unit serial
  record* at the config base + `0x100`: `0x40101D00` on the RA4M1, `cancfg +
  0x100` on an ESP32-S3 board, the same bytes on both. The device config block
  is not changed by it: it stays the 80-byte v2 block every bootloader reads,
  and on the ESP32-S3 the board-profile record at `cancfg + 0x50` ends below
  it. On a board with no serial, a write without one writes exactly what it
  wrote before; with a serial, `--flash` writes the block, `0xFF` up to
  `0x100` and the record (300 bytes) in one step, and verifies all of it by
  read-back. `--provision-node` for a non-SOLO product writes the same 300
  bytes; for a SOLO product, and in `--flash-solo`, the record sits at `0x100`
  of the 4 KB `cancfg` image.
- **A serial on the board is kept.** The block and the record share one 1 KB
  data-flash erase block on the RA4M1 and the 4 KB `cancfg` sector on the
  ESP32-S3, so every config write rewrites both. Before it writes or erases
  anything, each of them (and its TUI twin) reads the record already
  on the board: with no new serial it writes a valid one back unchanged and
  logs `Keeping the unit serial already on the board: "B2-123-ODU"`; a new
  serial replaces it and the log says `The new unit serial replaces the one
  already on the board: "B2-123-ODU"`. The board's serial is always shown in
  double quotes, so one that reads `none` or has a space at an end cannot be
  mistaken. A record that is not valid counts as no serial, and so does
  whatever a blank board or a stock layout holds at that offset: only the
  record's magic and a matching CRC32 make a serial. A flash with no device
  writes no config block and leaves the data flash alone.
- **Clearing it.** `--clear-serial` (with `--flash` and a device,
  `--provision-node` or `--flash-solo`) removes the board's serial, so it goes
  back to its default identity. The names, CAN IDs and board profile are
  written exactly as without it, and the record area is left erased (`0xFF`)
  and checked by the same read-back: `--flash` and a non-SOLO
  `--provision-node` write the block, then `0xFF` through the record (300
  bytes; the log says `Writing DFU config block and erased unit serial record
  (300 bytes)`). It does not need the old record: a valid one is named first
  (`Removing the unit serial on the board: "B2-123-ODU"`), and with none, an
  invalid one or one that cannot be read the log says `Clearing the unit
  serial record.` It cannot be combined with `--serial` (exit `2`), and the
  TUI has no clear option yet.
- **When the record cannot be read.** The two targets differ on purpose.
  - *RA4M1:* the flash goes on and logs `Could not read the unit serial record
    on the board: treating it as having none.` The read is an SWD read in the
    session that has just programmed the bootloader, so it does not abort it.
  - *ESP32-S3:* the read is tried once more. If it fails again and neither
    `--serial` nor `--clear-serial` was given, the run stops **before anything
    is erased or written** (exit `1`): `The unit serial record on the board
    could not be read, so a serial already on the board would be erased;
    nothing was erased or written. Rerun, give a unit serial (--serial) to
    write one regardless, or clear the serial (--clear-serial) to go on
    regardless.` The board stays in download mode, as after any other early
    failure. With `--serial` the record is replaced anyway, so the write goes
    on after one line: `WARNING: could not read the unit serial record on the
    board; the new unit serial is written regardless and replaces any serial
    already there`. `--clear-serial` goes on the same way, after `WARNING:
    could not read the unit serial record on the board; it is cleared
    regardless`. `--provision-node` for a SOLO product fails on the first
    failed read with or without `--serial` or `--clear-serial`, because the
    same read tells it the board-profile record version.
- **If a write fails part-way.** On an ESP32-S3 board, when a step fails
  between the first erase and the verified read-back while the board's own
  serial was being kept, the board may have lost it. The log (never the error
  message) then ends with `WARNING: this write failed after its erase began,
  so the unit serial the board held may be gone; rerun with --serial
  "B2-123-ODU" to write it back`.
- **Who reports it.** Only firmware that knows the record: the C RA4M1
  bootloader from Embedded-CAN-Bootloaders releases after `c-cpp-ra4m1-v1.2.0`
  (the bundled `c-cpp-ra4m1-v1.3.0` is the first), the Embassy RA4M1
  bootloader from `embassy-ra4m1-v0.1.0-alpha.2`, and the ESP32 updater from
  releases after `c-cpp-esp32-v1.4.0`, which reports it over CAN and as its
  USB serial number (the default `c-cpp-esp32-v1.5.0` bundle is the first). An
  older one ignores the record and keeps using the block's names and CAN
  IDs, so a serial can be written before the firmware that reports it is
  flashed; the log names who reports it. On the ESP32-S3 that line
  (`The unit serial is reported by ESP32
  updaters newer than c-cpp-esp32-v1.4.0; older ones ignore it.`) comes first,
  before the board is touched.
- **31 characters over USB on the ESP32.** The ESP32 updater's USB serial
  number carries the first 31 characters. A 32-character serial is written in
  full and CAN reports all of it, but its last character is missing from the
  USB string. The write says so before it touches the board (`WARNING: the
  unit serial has 32 characters and the updater's USB serial number carries
  only the first 31, so the last 1 character will be missing there; CAN
  reports all 32`), and the TUI's confirm row adds `(USB will not show its
  last 1 character)`.
- **Where it applies.** `--serial` and `--clear-serial` are rejected (exit `2`)
  without `--flash`, `--provision-node` or `--flash-solo`, and with
  `--read-node-config`, which only reads. They are also rejected when one of
  the three comes with a flag that runs instead of it (`--list`, `--detect`,
  `--update-probe-fw`, `--flash-app`, `--flash-psoc6`, `--flash-probe`),
  because the serial would not be written or cleared.
- **It needs a device.** The record is only written or cleared together with
  the config block, so `--flash --serial` or `--flash --clear-serial` without a
  device (`--product`, or one picked at the prompt) exits `2`.
  `--provision-node` always has its `--product` and `--flash-solo` its preset.
- **Prompt.** When the device is picked at the interactive prompt and `--serial`
  was not given, `--flash` asks for the serial once (blank, or Ctrl+Z / Ctrl+D,
  = none). `--flash-solo` does the same when the board was picked at its
  prompt. `--serial ""` means no new serial and skips that question, and so
  does `--clear-serial`. With
  `--product` or the board on the command line nothing is asked, and
  `--provision-node` never asks.
- **Naming scheme.** The standard form is one uppercase letter, one digit, `-`,
  three or more digits, `-`, one uppercase letter and `DU`. Any other text
  prints a warning on stderr and is still written as given.

## PSoC 6 (IDU Radar)

The IDU Radar board's PSoC 62S3 (CY8C6245) is flashed over SWD through the same
ESP-Prog-2 using pyOCD's built-in `cy8c6xx5` target (no CMSIS pack needed).

- **CLI:** `--detect --psoc6` to check the link, `--flash-psoc6` to flash
  (`--hex PATH` overrides the bundled image, `--freq` sets the SWD clock).
- **TUI:** `enter` on *PSoC 6 · SWD › Full image* flashes the bundled hex or one
  picked with `/ f`. It is not gated on detection; `/ d` on that row checks the
  PSoC 6 link first (like `--detect --psoc6`).
- **Wiring (3.3 V target):** probe SWDIO, SWCLK, GND and VTref to the board's SWD
  header; also XRES if the header exposes it.
- **Image:** `hex/psoc6_radar_full_image.hex` is `full_image.hex` (bootloader + App1)
  from the [PSOC6-Dual-Radar v2.0.1 release](https://github.com/XiaoKChen/PSOC6-Dual-Radar/releases/tag/v2.0.1).
- **Safety:** only data inside main flash (`0x10000000`-`0x10080000`) is written.
  Cypress metadata pseudo-sections (`0x90xxxxxx`) are dropped; any other
  out-of-range data (e.g. SFLASH, eFuse) aborts the flash before touching hardware.

## ESP32-S3 CAN node config (CLI only)

ESP32-S3 CAN nodes running `node_updater` read the same 80-byte device config
block as the RA4M1 bootloader (manufacturer, product name, boot CAN ID pair)
from their `cancfg` data partition. This is written with esptool over the
**node's own** serial/USB download port, not through the ESP-Prog-2, so
`--port` is required and never auto-detected.

```sh
# Known device: CAN IDs come from the board table.
uv run esp-prog2-flasher --provision-node --port COM7 --product "IDU Radar"
# Custom device with its own CAN ID pair.
uv run esp-prog2-flasher --provision-node --port COM7 --product "My Node" --boot-cmd-id 0x700 --boot-reply-id 0x711
# Also write this board's unit serial (without --serial, one already on the node is kept).
uv run esp-prog2-flasher --provision-node --port COM7 --product "IDU Radar" --serial S3-001-IDU
# Or remove the unit serial on the node.
uv run esp-prog2-flasher --provision-node --port COM7 --product "IDU Radar" --clear-serial
# Read back and decode what the node will use.
uv run esp-prog2-flasher --read-node-config --port COM7
```

- `--provision-node` needs `--product` and takes `--manufacturer`,
  `--boot-cmd-id` and `--boot-reply-id` with the same rules as `--flash`. It
  writes the block, reads it back and fails if any byte differs, naming the
  first differing offset. For a SOLO
  product it writes the preset's whole `cancfg` (block plus board-profile
  record): the record goes in as v2 only when the node already holds a valid v2
  record, otherwise as v1 (see [SOLO boards](#solo-boards-esp32-s3)).
- `--serial TEXT` adds the board's [unit serial](#unit-serial) record at
  `cancfg + 0x100`. esptool erases the whole 4 KB `cancfg` sector it writes
  into, so `--provision-node` first reads the start of `cancfg`: without
  `--serial` a valid record already there is written back byte for byte, and a
  new serial replaces it; `--clear-serial` leaves the record area erased. With
  no record to write, keep or clear, a non-SOLO product still gets the 80-byte
  block alone. If that read fails twice and neither `--serial` nor
  `--clear-serial` was given, nothing is written (see [Unit serial](#unit-serial)).
- For a non-SOLO product only the block and the unit serial record are written
  back into that erased sector, so a board-profile record the node holds is
  erased and its updater falls back to the default pins with no safe holds.
  When the read finds a valid one, the log says so before the write:
  `WARNING: this write erases the board-profile record on the board (its TWAI
  pins and safe pin holds); the updater will use its defaults`. When the read
  failed and the write goes on for `--serial` or `--clear-serial`, it warns
  instead: `WARNING: the board-profile record on the board could not be read
  either; this write erases any one there (its TWAI pins and safe pin holds),
  and the updater will then use its defaults`.
- The `cancfg` offset comes from the node's partition table at `0x8000`.
  With no valid table there (e.g. blank flash) it falls back to `0x11000`. A
  valid table without a `cancfg` partition is an error, because the node
  firmware would never read a block written anywhere else.
- `--read-node-config` prints the manufacturer, product and CAN IDs, or
  `unprovisioned/invalid (node uses defaults 0x79E/0x79F)`. It also reads the
  board-profile record (v1 or v2) at `cancfg + 0x50` in the same flash read and prints
  `Board profile: TWAI tx GPIO4 rx GPIO5, 250 kbit/s, hold-LOW mask 0x0`, or
  `Board profile: no board profile (updater defaults: TWAI tx GPIO4 rx GPIO5, 250 kbit/s, hold-LOW mask 0x0)`
  when the record is absent or invalid. A v2 record adds its hold-HIGH mask and
  I2C safe writes when it has them, e.g. `..., hold-HIGH mask 0x200000, I2C SDA
  GPIO8 SCL GPIO9 @ 0x2C: 0x30=0x00 0x40=0x00 ...`. The TUI's `/ r` shows the same.
  The same read covers the unit serial record: the last line is
  `Unit serial: "S3-001-IDU"` (the board's text, in double quotes), or a bare
  `Unit serial: none` when the record is absent or invalid. `--serial` is
  rejected with `--read-node-config`. A manufacturer or product byte on the
  board that is not printable ASCII (a control character, say) is printed as
  `?`.
- Both keep the chip in download mode between esptool runs (`--after no-reset`)
  and end with the same watchdog reset as `--flash-solo`, so the board reboots
  into its firmware once, at the end.

### Which port to pass

A SOLO board has no DTR/RTS reset circuit, so esptool cannot reset it into ROM
download mode by itself. Pass the port the board shows **while running its
firmware**; `--provision-node`, `--read-node-config` and `--flash-solo` (and the
TUI) then move it there themselves:

- **Running app, or factory updater from `c-cpp-esp32-v1.2.1`:** its USB serial
  is the MAC as bare hex digits (`94A990F0DB1C`). The tool opens the port at
  1200 baud with DTR and RTS low and closes it; the firmware restarts into ROM
  download mode, which comes back as a **new** port whose serial is the same
  MAC with colons (`94:A9:90:F0:DB:1C`). The tool follows the board to that
  port by its MAC (never by VID:PID alone), logs `COM71 -> ROM download port
  COM63`, and runs every esptool step there.
- **Updater newer than `c-cpp-esp32-v1.4.0` on a board with a unit serial:**
  its USB serial is the unit serial (`S3-001-IDU`), not the MAC. Any Espressif
  (`303A`) port whose USB serial is neither form of the MAC is taken as such a
  board and gets the same 1200-baud touch. The ROM port still reports the MAC,
  which the unit serial does not tell, so the tool follows the board to the
  one `303A:1001` port that was **not there before the touch**. If two new
  ones appear at once it stops (`Several boards entered ROM download mode at
  once ... Connect one board only, then rerun.`) instead of guessing.
- **Already in ROM download mode** (serial with colons): used as given.
- **Any other port** (no USB serial, or not an Espressif device): used as
  given, never touched.
- **Blank board, or an updater older than v1.2.1:** nothing answers the touch.
  After 10 s the tool stops before esptool runs: hold **BOOT** while plugging
  the board in (or resetting it), then rerun with the download-mode port,
  which has a different COM number. The error names the port only; USB
  serials and MACs appear in the log lines, never in an error message.

## SOLO boards (ESP32-S3)

`--flash-solo` sets up a SOLO board in one run, over the **board's own** USB
port. It writes the Embedded-CAN-Bootloaders "one updater" release bundle
(`esp32s3-can-updater-<version>.zip`: one bootloader and CAN updater for every
board, a partition table per flash layout, `manifest.json`) plus the board's
`cancfg`. `--port` is required and never auto-detected; see
[Which port to pass](#which-port-to-pass).

**The default bundle tag is `c-cpp-esp32-v1.5.0`** (since 4.2.0), the first
Embedded-CAN-Bootloaders release whose updater reports the unit serial; the
Interaction images first shipped in `c-cpp-esp32-v1.4.0`. To flash an older
bundle pass `--bundle-tag c-cpp-esp32-v1.4.0`, `--bundle-tag
c-cpp-esp32-v1.3.0` (ODU and IDU only) or `--bundle` with an unzipped bundle.

`cancfg` (`0x11000`, 4 KB) holds the 80-byte v2 device config block (name and
CAN ID pair), then at `+0x50` a **board-profile record**, at `+0x100` the
optional [unit serial](#unit-serial) record, and `0xFF` everywhere else. Older
readers only read the first 80 bytes. If the record is missing or invalid, the
updater falls back to TX 4, RX 5, 250 kbit/s and no holds. The record comes in
two versions, both shared byte-for-byte with the Embedded-CAN-Bootloaders
bootloader and updater:

- **v1** (24 bytes): TWAI TX/RX GPIOs, CAN bitrate, and a mask of GPIOs to
  drive LOW at boot. Every bundle reads it.
- **v2** (56 bytes, same magic): v1's fields, plus a mask of GPIOs to drive
  HIGH at boot and up to 8 register writes to one I2C device (SDA, SCL, 7-bit
  address), all done by the bootloader as early as possible and kept through
  resets and updater sessions. Only bundles from **c-cpp-esp32-v1.3.0** on
  read it. An older one rejects it and falls back to the defaults above, which
  would leave a board on other TWAI pins (the IDU) off the bus.

So `--flash-solo` reads the bundle's `manifest.json` version and writes v2
only for 1.3.0 or later (a `git describe` snapshot such as `1.2.1-4-g…`
counts as its last release, 1.2.1). With an older bundle it writes the
preset's v1 record and logs `Board-profile record v1`. For the ODU it also
logs a warning that the early holds and fan-off writes need bundle 1.3.0.
`/ n` and `--provision-node` cannot tell which bundle a board runs, so they
write v2 only over a valid v2 record already on the board, and v1 otherwise.

| Board | Preset (`--product`) | Layout | Flash | TWAI TX/RX | Bitrate | CAN IDs |
|---|---|---|---|---|---|---|
| `odu` | `SOLO ODU Controller` | `node-4MB` | 4 MB | 4 / 5 | 250k | `0x03`/`0x04` |
| `idu` | `SOLO IDU Controller` | `idu-16MB` | 16 MB | 6 / 7 | 250k | `0x05`/`0x06` |
| `interaction` | `SOLO IDU Interaction` | `node-16MB` | 16 MB | 4 / 5 | 250k | `0x07`/`0x08` |

`node-16MB` first ships in **c-cpp-esp32-v1.4.0**, which keeps `node-4MB`
and `idu-16MB`; every later bundle carries all three. Its first 4 MB match `node-4MB` (NVS
`0x9000`, otadata `0xE000`, `cancfg` `0x11000`, updater at `0x20000`, 1.75 MB
`ota_0`/`ota_1` at `0x80000`/`0x240000`). Above that:

| Partition | Type | Offset | Size |
|---|---|---|---|
| `assets` | data, `0x82` | `0x400000` | `0xBF0000` (11.9 MB) |
| `coredump` | data, coredump | `0xFF0000` | `0x10000` (64 KB) |

An older bundle has no `node-16MB`, so `--flash-solo interaction` refuses it
before writing anything.

`--app` must fit the layout's `ota_0` slot: `0x1C0000` (1.75 MB, the CAN node
image cap) on node-4MB and node-16MB, `0x300000` (3 MB) on idu-16MB. A larger
image is refused before anything is written.

What each preset holds and writes at boot:

| Board | Record v2 (bundle 1.3.0 and later) | Record v1 (older bundles) |
|---|---|---|
| `odu` | LOW: GPIO 1, 2 (reversing valve), 17, 18 (relays), 6 (fan 6 PWM), 33, 34, 35, 47, 48 (EXV SM0, DIR, STEP, SM1, RESET). HIGH: GPIO 21 (EXV nENBL, active low). I2C SDA 8 / SCL 9, EMC2305 at `0x2C`: Fan 1–5 Setting (`0x30`, `0x40`, `0x50`, `0x60`, `0x70`) = `0x00`, which also turns off the chip's 4 s power-up watchdog that would run every fan at full speed | no holds, no I2C writes (unchanged from earlier releases) |
| `idu` | LOW: GPIO 3. No HIGH holds, no I2C writes | the same |
| `interaction` | LOW: GPIO 1 (backlight off). I2C SDA 8 / SCL 18, PCAL6416A at `0x20`: Output Port 0 (`0x02`) = `0x00`, Configuration Port 0 and 1 (`0x06`, `0x07`) = `0xFF` (all inputs), so the panel and touch reset lines (P0_0, P0_5, pulled down) stay asserted while the updater runs | LOW: GPIO 1, no I2C writes (never written: no bundle older than 1.3.0 has `node-16MB`) |

The ODU's levels are the ones its app sets first thing in `setup()`
(Airform-SOLO-ODU-Controller `src/main.cpp`); the record makes the bootloader
apply them before the app runs. The Interaction board's expander keeps its
state across an ESP32 reset, so the writes release whatever the app drove.

```sh
# Fetch the bundle from the default release (c-cpp-esp32-v1.5.0) with gh, then flash.
uv run esp-prog2-flasher --flash-solo odu --port COM7
# Use an unzipped bundle on disk, or another release.
uv run esp-prog2-flasher --flash-solo idu --port COM8 --bundle path/to/esp32s3-can-updater-v1.3.0
uv run esp-prog2-flasher --flash-solo idu --port COM8 --bundle-tag c-cpp-esp32-vX.Y.Z
# Also install an app in ota_0; erase a stock Arduino layout's leftovers first.
uv run esp-prog2-flasher --flash-solo odu --port COM7 --bundle bundle/ --app firmware.bin --migrate-stock
# Omit the board on a terminal to pick it from a prompt (which then also asks for the serial).
uv run esp-prog2-flasher --flash-solo --port COM7 --bundle bundle/
# Also write this board's unit serial; without --serial, one already on the board is kept.
uv run esp-prog2-flasher --flash-solo idu --port COM8 --serial S3-001-IDU
# Or remove the unit serial on the board.
uv run esp-prog2-flasher --flash-solo idu --port COM8 --clear-serial
```

The Interaction board ships on the stock Arduino-ESP32 layout and bootloader
(`default_16MB.csv`), so its first install migrates it to the shared updater.
The `interaction` preset therefore **always** erases the stock leftovers;
`--migrate-stock` (or the TUI's `m`) is not needed:

```sh
uv run esp-prog2-flasher --flash-solo interaction --port COM9 --app firmware.bin
```

Always erasing is simpler than detecting a stock table at `0x8000`, and it is
idempotent: the erased `0x10000..0x1FFFF` holds only `phy_init`, `cancfg` and
`bootcnt`; the same run rewrites `cancfg` and leaves `bootcnt` blank, as on a
fresh install. Re-running the preset on a provisioned Interaction board is
therefore safe (it also clears a tripped boot counter).

Its NVS (`0x9000`, 20 KB) sits where the stock layout has it, so saved settings
survive. The rest of the old app is overwritten or left in the unused `ota_1`
and `assets` space. **`assets` is not erased:** after a migration it holds stale
stock data (old app code and the stock SPIFFS/FAT region), not a valid
filesystem, so the first user of `assets` must format it before mounting it.

Flash sequence, each step one esptool run:

1. Read the first 300 bytes at `0x11000` for a unit serial record already on
   the board. The erase and the write below both wipe it, so it is read first.
   An invalid record, or whatever a blank or stock board holds there, counts
   as no serial. A failed read is tried once more; if it fails again the
   flash stops here, before anything is erased, unless `--serial` gives a new
   serial to write or `--clear-serial` clears it (see [Unit serial](#unit-serial)).
2. With `--migrate-stock`, and always for `interaction` (node-16MB): erase
   `0x10000..0x1FFFF`.
3. One `write-flash --flash-mode dio --flash-freq 80m --flash-size <layout>`:
   bootloader at `0x0`, the layout's partition table at `0x8000`, blank
   otadata at `0xE000`, the CAN updater at the layout's `factory` offset
   (`0x20000` on node-4MB and node-16MB, `0xFA0000` on idu-16MB), and `cancfg`
   at `0x11000` (board-profile record v2 or v1, picked from the bundle's version
   as above, plus the unit serial record: the one for `--serial`, else the
   valid one read in step 1, byte for byte; with `--clear-serial` the record
   area stays `0xFF`).
4. Read `cancfg` back and fail if any byte differs.
5. With `--app`: write it at the layout's `ota_0` (`0x80000` on node-4MB and
   node-16MB, `0x20000` on idu-16MB) plus an otadata image selecting `ota_0`.
   Without `--app` the board boots the CAN updater.

Every step runs with `--after no-reset`. A final `chip-id` call with
`--before no-reset --after watchdog-reset` then reboots the board, because the
RTS hard reset does not reboot the chip over USB-Serial-JTAG. The USB port
vanishes as the chip resets, so esptool exits non-zero there; the tool ignores
that exit code and logs "board rebooted (the USB port re-enumerates)". The manifest (format 1, esp32s3, dio/80m, `cancfg` at
`0x11000`), the app image, the device names and the serial are all checked
before esptool first runs.

- Preset CAN IDs are fixed: `--boot-cmd-id`/`--boot-reply-id` and `--product`
  are rejected. `--manufacturer` works as for `--flash`.
- `--serial TEXT` writes the board's [unit serial](#unit-serial), e.g.
  `S3-001-IDU`; without it a serial already on the board is kept, and
  `--clear-serial` removes it. Updaters up to `c-cpp-esp32-v1.4.0` ignore the
  record, which is harmless.
- `--bundle-tag` needs the [GitHub CLI](https://cli.github.com/) (`gh auth
  login`). A tag that is not published yet fails with a clear "not found"
  error; pass `--bundle` instead.
- The default release is `c-cpp-esp32-v1.5.0` (`DEFAULT_SOLO_BUNDLE_TAG` in
  `flasher.py`). `--bundle-tag c-cpp-esp32-v1.2.1` still installs the older
  bundle; the tool then writes record v1, so the ODU gets no early holds or
  fan-off writes. A board's app must use `can-update-esp32` v1.3.0 or later
  before it runs over a v2 record: older app helpers reject v2 and fall back
  to TWAI 4/5.
- **TUI:** each preset is a row under *SOLO boards · USB*; `enter` on it does the
  same. The wizard asks for the board's own port (picked from the detected ports,
  where the ESP-Prog-2's bridge port is marked as not a SOLO board, or typed) and
  the bundle source (the release tag or a local unzipped folder), then the unit
  serial (blank = none, and a serial already on the board is kept). The optional app
  `.bin` (`/ a`), migrate-stock (`/ m`) and manufacturer (`/ e`) are set from the
  dashboard and shown in the summary. `/ n` writes only the preset's cancfg like
  `--provision-node` and asks for the port and the unit serial; `/ r` shows the
  decoded block or "unprovisioned" like `--read-node-config`, with the board's
  unit serial in the status line and the session log (`/ l`); the saved Recent
  row only says `unit serial: set` or `unit serial: none`.

## What it does

1. **Auto-detect the ESP-Prog-2** — enumerates CMSIS-DAP probes and picks the one
   identifying as Espressif/ESP-Prog (falls back to the first CMSIS-DAP probe).
2. **Detect the target** — opens an SWD session against `r7fa4m1ab` and examines
   the Cortex-M core. Reports one of: *no probe* / *probe but no target* /
   *RA4M1 connected* / *RA4M1 connected (blank flash)*. A blank chip reads
   `pc=0xfffffffe` after reset — still flashable. `--detect --psoc6` does the
   same against `cy8c6xx5` (PSoC 6).
3. **Flash target** — programs the selected `.hex` via pyOCD's `FileProgrammer`
   (equivalent to `pyocd flash -t r7fa4m1ab <hex>`), shows progress, then resets
   the target. If a device was given, it also writes the encoded config block
   (DFU names + boot CAN ID pair) to the target's data flash (`0x40101C00`)
   before the reset, followed by the unit serial record at `0x40101D00` when a
   serial is given or the board already has one (it is read first and kept),
   or by an erased record area with `--clear-serial`.
4. **Flash application** — programs an app `.bin` at the application base address
   (`0x4000` by default, overridable with `--app-address`) via pyOCD's `FileProgrammer`, then resets.
   A `.bin` carries no load address, so the base address is supplied explicitly;
   only the pages the image touches are sector-erased, so the bootloader region
   below it is left intact. At the default `0x4000` it then erases the
   bootloader's metadata block (`0x3F800`–`0x3FFFF`: image record and update
   marker), since a stale one makes the bootloader park instead of booting
   the new app; the erase is skipped, with a warning, when the image itself reaches
   `0x3F800`. Any other base address skips that erase,
   though an image there may still cover the block itself. The erase is refused
   unless pyOCD's memory map puts the block in exactly one 2 KB flash sector.
   The image must start at or above `0x4000` and end by `0x40000`; anything else,
   or an empty image, is refused before the probe is opened.
   `--app-address` is an error (exit 2) without `--flash-app`.
   The C bootloader and the current Embassy bootloader both use this layout
   (16 KB bootloader, app at `0x4000`). A board still running the first, 32 KB
   Embassy bootloader needs `--app-address 0x8000`, which skips the metadata erase.
5. **Flash PSoC 6** — loads the `.hex`, keeps only the segments inside PSoC 6
   main flash (see [Safety](#psoc-6-idu-radar)), programs them against pyOCD's
   built-in `cy8c6xx5` target via `FlashLoader`, then resets.
6. **Flash ESP-Prog-2** — writes `firmware/esp-prog2.bin` to the ESP32-S3 with
   esptool (`write-flash 0x0`). Requires the board in ROM download mode (hold
   BOOT, tap RESET) — see [`firmware/README.md`](firmware/README.md).
7. **Flash a SOLO board** — see [SOLO boards](#solo-boards-esp32-s3).

## Layout

```
ESP-PROG-2-PY-CLI/
├── src/esp_prog2_flasher/
│   ├── flasher.py     # pyOCD (target) + esptool (probe) logic — no UI deps
│   ├── dfu_config.py  # encode the device config block (DFU names + boot CAN IDs) and the unit serial record
│   ├── board_profile.py  # ESP32-S3 board-profile record, cancfg image, SOLO presets
│   ├── app.py         # Textual TUI: session state, "/" commands, flasher jobs
│   ├── tui/           # TUI: theme, dashboard, "/" popup, wizards, file browser, saved state
│   ├── cli.py         # argparse entry point (TUI by default)
│   └── __main__.py    # `python -m esp_prog2_flasher`
├── hex/             # bundled bootloader-uno_r4.hex (RA4M1 bootloader) + psoc6_radar_full_image.hex; override with --hex
├── firmware/        # bundled esp-prog2.bin (ESP-Prog-2's own firmware) + README
├── tools/           # pyOCD config + notes on flashing prerequisites
├── packs/           # slim Renesas RA_DFP pack so r7fa4m1ab resolves offline
├── scripts/         # build.* (PyInstaller), install.* (release installers), run-termux.sh
├── tests/           # pytest suite
├── docs/images/     # README screenshots + demo GIF
├── esp-prog2-flasher.spec   # PyInstaller spec (bundles hex/, packs/, firmware/)
└── pyproject.toml
```

## Notes

- The target **must be flashed with pyOCD, not OpenOCD** — the installed OpenOCD
  build lacks the `renesas_ra` flash driver. See [`tools/README.md`](tools/README.md).
- Reflashing the **probe** needs it in ROM download mode (hold BOOT, tap RESET)
  and uses esptool — see [`firmware/README.md`](firmware/README.md).
- pyOCD only accepts a CMSIS-DAPv2 interface whose USB **subclass is 0**. The
  stock esp-usb-bridge advertises subclass `0xFF` (its esp_usb_jtag id), so the
  bundled firmware is built with the interface subclass forced to `0` — without
  that, the probe enumerates but pyOCD reports "no probe."
- The `r7fa4m1ab` device pack ships bundled (`packs/`), so flashing works
  offline with no `pyocd pack install` step. In a bare source checkout the
  bundled pack is still found via `find_default_pack()`; if it is ever missing,
  pyOCD falls back to the pack in the user's cmsis-pack-manager cache.

## Development

```sh
uv run ruff check src/      # lint
uv run ruff format src/     # format
uv run pytest               # tests (tests/)
uv run mypy src/            # type check (strict)
uv add <pkg>                # add a dependency (--dev for tooling)
```

Python version: pinned in `.python-version` / `pyproject.toml`.

### Standalone binary

A one-file executable (no Python install required to run it) can be built with
PyInstaller:

```sh
uv run pyinstaller esp-prog2-flasher.spec --noconfirm   # or scripts/build.ps1 / scripts/build.sh
```

Produces `dist/esp-prog2-flasher.exe` (Windows) or `dist/esp-prog2-flasher`
(macOS/Linux). The bundled `hex/` and `firmware/` files are packed into the
binary. GitHub Actions (`.github/workflows/build.yml`) builds all three
platforms on every push and attaches them to the GitHub release on `v*` tags.

The bundled `hex/`, `firmware/`, and `packs/` files are packed into the binary,
including the slim `r7fa4m1ab` CMSIS device pack — so a fresh machine with no
Python, no pyOCD, and no network can flash the RA4M1 out of the box (no
`pyocd pack install` step). See [`packs/README.md`](packs/README.md).

## Dependencies

All declared in `pyproject.toml`, resolved by uv:

- **pyocd** — SWD/CMSIS-DAP flashing of the RA4M1 and PSoC 6 targets through the probe.
- **esptool** — reflashing the ESP-Prog-2's own ESP32-S3 firmware.
- **pyserial** — serial-port enumeration for probe auto-detection.
- **textual** — the interactive TUI.
- **truststore** — system CA trust for the official-firmware download.

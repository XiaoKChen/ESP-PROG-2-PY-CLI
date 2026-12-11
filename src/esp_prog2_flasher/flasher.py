"""UI-agnostic flashing engine: probe/target detection and every flash path of the tool.

Wraps pyOCD to detect the ESP-Prog-2 CMSIS-DAP probe and to flash the RA4M1 (bootloader
hex, application .bin, DFU config block) and the PSoC 6 (main-flash hex) over SWD, and wraps
esptool to reflash the ESP-Prog-2's own ESP32-S3 firmware and to provision (write, verify,
read back) the DFU config block in an ESP32-S3 CAN node's ``cancfg`` partition over the
node's own serial/USB download port. It also flashes a SOLO board (ESP32-S3) from the
Embedded-CAN-Bootloaders release bundle: bootloader, partition table, otadata, CAN updater and
the board's cancfg image, optionally plus an app in ota_0. It has no Textual dependency, so the
same logic backs both the TUI and the headless CLI.

Owns:        probe VID/PID and target-type names, the serial-port classification (running
             bridge = unambiguous, 303A:1001 = candidate only), APP_BASE_ADDRESS, the RA4M1
             code-flash end (RA4M1_CODE_FLASH_END) and the app range an image must lie in
             (check_app_range), the RA4M1
             bootloader's metadata block (RA4M1_METADATA_ADDRESS, RA4M1_METADATA_SIZE) and
             when an app flash erases it, the PSoC 6 flash and metadata address ranges,
             bundled-asset lookup (hex/, packs/, firmware/), BUNDLED_BOOTLOADER_TAG (the
             release the bundled RA4M1 bootloader came from), ESPTOOL_SHIM_FLAG (the
             frozen-build esptool re-exec flag dispatched by cli.py), and the node's
             partition-table offset/entry format, the cancfg partition identity and its
             fallback offset; the SOLO release bundle (repo, default tag, asset pattern,
             manifest format and its validation), which board-profile record version a bundle
             reads (PROFILE_V2_MIN_BUNDLE_VERSION), the SOLO flash sequence, the otadata
             image that selects ota_0, and the 1200-baud touch that moves a running board
             to its ROM download port (NODE_ROM_PORT_TIMEOUT_S, NODE_ROM_PORT_POLL_S).
Not here:    DFU config-block encoding/decoding and the device table (dfu_config.py), the
             board-profile record, cancfg image and SOLO presets (board_profile.py), argument
             parsing (cli.py), the TUI (app.py).
Invariants:  a node's config block is only written to the cancfg partition its partition table
             names; the fixed DEFAULT_CANCFG_OFFSET is used only when no valid table is found.
             The node cancfg read and provision paths follow the same rule: no-reset steps,
             then the watchdog-reset chip-id call.
             Before its first esptool call each node path (read, provision, SOLO flash)
             checks the chosen port once. It is the board's running firmware when its USB
             serial is 12 bare hex digits (the MAC), or when it is an Espressif (303A) port
             whose USB serial is anything else but a ROM port's MAC with colons: an updater
             that knows the unit serial record reports that serial instead of the MAC. A
             running board gets a 1200-baud touch, and every esptool call, the final reset
             included, runs on the 303A:1001 ROM port it comes back as. A MAC is followed
             only to the port whose serial is the same MAC with colons, never by VID:PID.
             A unit serial does not tell the MAC, so that board is followed to the one
             303A:1001 port that was not listed before the touch; two new ones fail, since
             the board cannot be told apart. Any other port is used as given. If the ROM
             port does not appear in time, the call fails before esptool runs, telling the
             user to hold BOOT.
             A SOLO flash validates the manifest, the app image and the cancfg image before its
             first esptool call; every esptool step but the last keeps the chip in download mode
             (--after no-reset); a separate final chip-id call reboots the board with
             --after watchdog-reset, because the RTS hard reset does not reboot an ESP32-S3
             over USB-Serial-JTAG. That call's exit code is ignored: the port re-enumerates
             as the chip reboots, which esptool reports as a serial error. A board-profile
             record v2 is written only where the updater reads it: by flash_solo when the
             bundle's version is at least PROFILE_V2_MIN_BUNDLE_VERSION, by provision_node
             when the node already holds a valid v2 record; v1 everywhere else.
             A new unit serial is written, and a serial cleared, only together with the
             config block: on the RA4M1 by flash (both sit in one data-flash erase block),
             on an ESP32-S3 board by provision_node and flash_solo (both sit in the 4 KB
             cancfg sector esptool erases). Every config write (flash, write_dfu_config,
             provision_node, flash_solo) replaces that whole erase block or sector, so it
             first reads the record already there and, given no new serial, writes a valid
             one back unchanged (_serial_record_to_write, one rule for both targets): a
             serial is replaced, never silently erased. It is cleared only when asked
             (clear_serial on flash, provision_node and flash_solo): the record area is
             then written erased (ERASED_SERIAL_RECORD) and covered by the read-back, and
             the read before the write is not needed for it. A record that
             is not valid counts as none. One that cannot be read differs by target, on
             purpose. On the RA4M1 it counts as none: the SWD read runs in the pyOCD
             session that has just programmed the bootloader, and the flash goes on. On an
             ESP32-S3 board the read is retried once; still failing, the write stops
             before anything is erased, unless a new serial is given or the serial is
             cleared, either of which replaces the record anyway (one warning).
             provision_node with a profile fails on its first failed read, which also
             tells it the node's board-profile record version.
             When a step fails between the first erase and the verified read-back of an
             ESP32-S3 write that was keeping the board's serial, the log names that serial
             to write back. No error message carries a unit serial or the bytes of the
             image, and none about reaching download mode carries a board's USB serial or
             MAC: the TUI saves error text in its state file. Those reach the log callback
             only.
Concurrency: calls block until hardware I/O finishes; progress and log callbacks fire on the
             calling thread, so the TUI runs these functions in worker threads.
Errors:      FlasherError hierarchy (ProbeNotFoundError; FlashFailedError, also when a running
             board never reaches ROM download mode, when several boards reach it at once,
             when an ESP32-S3 board's unit serial record cannot be read and neither a new
             serial nor clear_serial replaces it, or when the target's memory map does not
             put the RA4M1 metadata block in one 2 KB flash sector; BundleError for a bad,
             missing or unfetchable SOLO bundle); FileNotFoundError for a missing image;
             AppRangeError for an empty RA4M1 app image or an address or size outside the
             bootloader's app range, raised before any hardware is touched;
             SerialRefusedError for a serial, or a clear, with no config block to go with,
             and for a new serial given together with a clear, also raised before any
             hardware is touched;
             InvalidNameError/InvalidCanIdError from dfu_config and InvalidProfileError from
             board_profile are raised before any hardware is touched.
             Warnings that do not stop a write are log lines starting "WARNING:".
Depends on:  dfu_config.py, board_profile.py; pyocd, esptool, pyserial, intelhex and
             truststore, all imported lazily so importing this module never blocks on USB; the
             GitHub CLI (gh) on PATH, only for fetch_solo_bundle.
See also:    tests/test_psoc6.py, tests/test_dfu_config.py, tests/test_flasher.py, cli.py,
             app.py

The proven, equivalent pyOCD command-line path for the RA4M1 is:

    pyocd flash -t r7fa4m1ab bootloader-uno_r4.hex

Note: the installed OpenOCD build lacks the ``renesas_ra`` flash driver, so
flashing the RA4M1 must go through pyOCD, not OpenOCD.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import re
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from .dfu_config import (
    BLOCK_SIZE,
    DEFAULT_MANUFACTURER,
    ERASED_SERIAL_RECORD,
    LAST_ESP32_RELEASE_WITHOUT_SERIAL,
    LAST_RA4M1_RELEASE_WITHOUT_SERIAL,
    NODE_USB_SERIAL_MAX_LEN,
    SERIAL_RECORD_OFFSET,
    SERIAL_RECORD_SIZE,
    build_config_block,
    build_serial_record,
    parse_serial_record,
    validate_serial,
    with_serial_record,
)

if TYPE_CHECKING:
    from intelhex import IntelHex
    from pyocd.core.session import Session
    from pyocd.probe.debug_probe import DebugProbe

    from .board_profile import BoardProfile, ProfileRecord, ProfileVersion
    from .dfu_config import DfuConfig

logger = logging.getLogger(__name__)

# The ESP-Prog-2 enumerates as a CMSIS-DAP device on Espressif's USB vendor ID.
ESP_PROG_VID: Final[int] = 0x303A
ESP_PROG_PID: Final[int] = 0x1002
# Every ESP32-S3 on USB-Serial-JTAG (ESP-Prog-2 in ROM download mode, SOLO boards) uses this.
ESP32S3_USB_JTAG_PID: Final[int] = 0x1001
# Renesas RA4M1 (Arduino UNO R4 Minima MCU) — pyOCD pack target name.
TARGET_TYPE: Final[str] = "r7fa4m1ab"
# Infineon PSoC 6 (CY8C6245 / PSoC 62S3) — built into pyOCD, no CMSIS pack needed.
PSOC6_TARGET_TYPE: Final[str] = "cy8c6xx5"
DEFAULT_FREQUENCY_HZ: Final[int] = 1_000_000
DEFAULT_BAUD_RATE: Final[int] = 921600
# Hidden dispatch flag: when a frozen (PyInstaller) build re-execs itself to run
# esptool, cli.py intercepts this as argv[1] and calls esptool.main() in-process
# instead of parsing it as a normal CLI flag. See flash_probe().
ESPTOOL_SHIM_FLAG: Final[str] = "--esptool-shim"

HEX_NAME = "bootloader-uno_r4.hex"
# Embedded-CAN-Bootloaders release the bundled hex/bootloader-uno_r4.hex came from.
BUNDLED_BOOTLOADER_TAG: Final[str] = "c-cpp-ra4m1-v1.3.0"
_PSOC6_HEX_NAME = "psoc6_radar_full_image.hex"
# Slim Renesas.RA_DFP CMSIS pack (pdsc + RA4M1 flash algorithms only) bundled so
# pyOCD can resolve the r7fa4m1ab target offline — without the pack first being
# downloaded into the user's ~/.pyocd cache via `pyocd pack install`. See packs/.
_PACK_NAME = "Renesas.RA_DFP.slim.pack"
# A blank Cortex-M reads this in PC after reset (vector table = 0xFFFFFFFF).
_BLANK_PC: Final[int] = 0xFFFFFFFE
_PC_ADDRESS_MASK: Final[int] = 0xFFFFFFFE
_DOWNLOAD_TIMEOUT_S: Final[int] = 60

# The Arduino UNO R4 Minima / RA4M1 core (ArduinoCore-renesas) reserves the low
# 16 KiB of code flash for the bootloader and links the sketch to start right
# after it: variants/MINIMA/memory_regions.ld defines FLASH_IMAGE_START = 0x4000,
# and fsp.ld uses it as the sketch's FLASH region origin — this is the address a
# PlatformIO/Arduino build for this board is linked at, i.e. "where pio upload
# writes it". Verified against the bootloader bundled in this repo
# (hex/bootloader-uno_r4.hex, Embedded-CAN-Bootloaders release BUNDLED_BOOTLOADER_TAG): its
# code-flash data ends at 0x3C8C (under 0x4000) and its ID Code block lands at
# 0x01010018, matching ID_CODE_START in that same memory_regions.ld, so it is compatible
# with that layout. The Embassy bootloader uses the same layout: 16 KiB, app at 0x4000.
APP_BASE_ADDRESS: Final[int] = 0x4000
# The RA4M1 bootloader (C or Embassy) keeps its image record (magic, size, CRC) and an
# "update in progress" marker in the last 2 KB code-flash sector. A stale record or a
# leftover marker makes it park instead of booting a freshly flashed app; an erased block
# falls back to the SP-word check, so the app boots.
RA4M1_METADATA_ADDRESS: Final[int] = 0x3F800
RA4M1_METADATA_SIZE: Final[int] = 0x800
# RA4M1 code flash is 256 KB (0x0-0x3FFFF); an app image must end by this address.
RA4M1_CODE_FLASH_END: Final[int] = 0x40000

# PSoC 62S3 main flash (512 KiB). Only this range is ever programmed — never
# SFLASH (0x16000000) or eFuse.
PSOC6_FLASH_START: Final[int] = 0x10000000
PSOC6_FLASH_END: Final[int] = 0x10080000
# Cypress/Infineon hex files carry programming metadata (checksum, chip
# protection) as pseudo-sections up here; they are not target memory.
PSOC6_METADATA_START: Final[int] = 0x90000000
PSOC6_METADATA_END: Final[int] = 0xA0000000

# ESP32-S3 CAN node (node_updater): the DFU config block lives in a raw data
# partition named "cancfg" with custom subtype 0x40 (node_updater/partitions.csv).
NODE_CHIP: Final[str] = "esp32s3"
PARTITION_TABLE_OFFSET: Final[int] = 0x8000  # CONFIG_PARTITION_TABLE_OFFSET
PARTITION_TABLE_SIZE: Final[int] = 0xC00  # ESP-IDF maximum table length
# Used only when the node has no valid partition table (e.g. blank flash).
DEFAULT_CANCFG_OFFSET: Final[int] = 0x11000
CANCFG_PARTITION_NAME: Final[str] = "cancfg"
CANCFG_PARTITION_SUBTYPE: Final[int] = 0x40
PARTITION_TYPE_DATA: Final[int] = 0x01
# ESP-IDF partition entry: magic, type, subtype, offset, size, name[16], flags.
_PARTITION_ENTRY_FORMAT: Final[str] = "<2sBBII16sI"
_PARTITION_ENTRY_SIZE: Final[int] = struct.calcsize(_PARTITION_ENTRY_FORMAT)  # 32
_PARTITION_ENTRY_MAGIC: Final[bytes] = b"\xaa\x50"  # u16 0x50AA little-endian
_PARTITION_MD5_MAGIC: Final[bytes] = b"\xeb\xeb"  # optional MD5 entry ends the table
_PARTITION_END_MAGIC: Final[bytes] = b"\xff\xff"  # erased flash ends the table
# One read of a cancfg partition's start covers the v2 block, the board-profile record and
# the unit serial record.
_CANCFG_HEAD_SIZE: Final[int] = SERIAL_RECORD_OFFSET + SERIAL_RECORD_SIZE

# A SOLO board running its app or updater (v1.2.1+) has no DTR/RTS reset circuit, so esptool
# cannot reset it into ROM download mode; its firmware restarts into it on a 1200-baud touch.
# The ROM port then re-enumerates under a new port name, which Windows can take several
# seconds to install, so the wait is generous and the poll cheap.
NODE_TOUCH_BAUD: Final[int] = 1200
NODE_ROM_PORT_TIMEOUT_S: Final[float] = 10.0
NODE_ROM_PORT_POLL_S: Final[float] = 0.5
# The running firmware's USB serial is the MAC as 12 bare hex digits (94A990F0DB1C), or the
# board's unit serial from an updater that knows its record; the ROM download port's is
# always the MAC with colons (94:A9:90:F0:DB:1C).
_BARE_MAC_SERIAL: Final[re.Pattern[str]] = re.compile(r"[0-9A-Fa-f]{12}")
_ROM_PORT_SERIAL: Final[re.Pattern[str]] = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
_DOWNLOAD_MODE_HINT: Final[str] = (
    "Hold BOOT while plugging in or resetting the board, then rerun with the new "
    "download-mode port; it has a different COM number."
)

# esptool 5's progress line: "Writing at 0x0002c88d [==>   ]  11.2% 16384/146216 bytes...".
ESPTOOL_PROGRESS: Final[re.Pattern[str]] = re.compile(r"(\d+(?:\.\d+)?)% \d+/\d+ bytes")

ProgressCallback = Callable[[float], None]
LogCallback = Callable[[str], None]
# Runs one esptool argv and returns its exit code. Injected so tests can capture the
# exact command plan without hardware; _run_esptool is the real one.
EsptoolRunner = Callable[[list[str], ProgressCallback | None, LogCallback | None], int]
# esptool --after modes: no-reset for every write/verify step; the board is rebooted by a
# separate final call (_reboot_node_board).
ResetMode = Literal["no-reset", "watchdog-reset"]
# What an RA4M1 app flash does to the bootloader's metadata block (see ra4m1_metadata_action).
Ra4m1MetadataAction = Literal["erase", "covered", "keep"]


class FlasherError(Exception):
    """Base error for this module — callers catch this, not Exception."""


class ProbeNotFoundError(FlasherError):
    """Raised when no ESP-Prog-2 / CMSIS-DAP probe is connected."""


class FlashFailedError(FlasherError):
    """Raised when programming the target or the probe's own firmware fails."""


class AppRangeError(FlasherError):
    """Raised when an RA4M1 app image is empty or outside its bootloader's app range."""


class SerialRefusedError(FlasherError):
    """Raised when a unit serial is given or cleared but no config block goes with it."""


class BundleError(FlasherError):
    """Raised when a SOLO release bundle is missing, cannot be fetched, or fails validation."""


def _find_bundled(*parts: str) -> Path | None:
    """Locate a bundled data file: in the PyInstaller bundle when frozen, else in the repo root
    of the src layout. The working directory is never searched, so a stray file cannot stand in.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        candidate = Path(meipass, *parts)
        if candidate.is_file():
            return candidate

    repo_root = Path(__file__).resolve().parents[2]
    candidate = repo_root.joinpath(*parts)
    return candidate if candidate.is_file() else None


def find_default_hex() -> Path | None:
    """Locate the bundled ``hex/bootloader-uno_r4.hex`` regardless of how we were launched."""
    return _find_bundled("hex", HEX_NAME)


def find_default_psoc6_hex() -> Path | None:
    """Locate the bundled ``hex/psoc6_radar_full_image.hex`` (bootloader + App1)."""
    return _find_bundled("hex", _PSOC6_HEX_NAME)


def find_default_pack() -> Path | None:
    """Locate the bundled slim RA_DFP CMSIS pack, which defines the r7fa4m1ab
    target and its flash algorithm so the RA4M1 can be flashed without the pack
    first being installed into the user's cmsis-pack-manager cache."""
    return _find_bundled("packs", _PACK_NAME)


@dataclass(frozen=True, slots=True)
class ProbeInfo:
    """Display-friendly snapshot of a connected debug probe."""

    unique_id: str
    product_name: str
    vendor_name: str
    description: str
    is_esp_prog: bool

    @property
    def label(self) -> str:
        return f"{self.description or self.product_name} ({self.unique_id})"


class TargetState(Enum):
    NO_PROBE = auto()
    NO_TARGET = auto()
    CONNECTED = auto()
    CONNECTED_BLANK = auto()


@dataclass(slots=True)
class DetectResult:
    state: TargetState
    detail: str
    probe: ProbeInfo | None = None

    @property
    def flashable(self) -> bool:
        return self.state in (TargetState.CONNECTED, TargetState.CONNECTED_BLANK)


def _is_esp_prog(probe: DebugProbe) -> bool:
    text = " ".join(
        filter(
            None,
            [
                getattr(probe, "vendor_name", "") or "",
                getattr(probe, "product_name", "") or "",
                getattr(probe, "description", "") or "",
            ],
        )
    ).lower()
    return "espressif" in text or "esp-prog" in text or "esp prog" in text


def _to_info(probe: DebugProbe) -> ProbeInfo:
    return ProbeInfo(
        unique_id=probe.unique_id or "",
        product_name=getattr(probe, "product_name", "") or "",
        vendor_name=getattr(probe, "vendor_name", "") or "",
        description=probe.description or "",
        is_esp_prog=_is_esp_prog(probe),
    )


def _raw_probes(unique_id: str | None = None) -> list[DebugProbe]:
    # Imported lazily so module import never blocks on USB enumeration.
    from pyocd.core.helpers import ConnectHelper

    probes: list[DebugProbe] = ConnectHelper.get_all_connected_probes(
        blocking=False, unique_id=unique_id, print_wait_message=False
    )
    return probes


def _choose_raw(unique_id: str | None = None) -> DebugProbe | None:
    probes = _raw_probes(unique_id)
    if not probes:
        return None
    for probe in probes:
        if _is_esp_prog(probe):
            return probe
    # Fall back to the first CMSIS-DAP probe if none self-identify as Espressif.
    return probes[0]


def list_probes() -> list[ProbeInfo]:
    """Return every connected debug probe, flagging which look like an ESP-Prog-2."""
    return [_to_info(p) for p in _raw_probes()]


def find_esp_prog() -> ProbeInfo | None:
    probe = _choose_raw()
    return _to_info(probe) if probe is not None else None


def _open_session(
    probe: DebugProbe,
    frequency: int,
    target_type: str = TARGET_TYPE,
    use_pack: bool = True,
) -> Session:
    from pyocd.core.session import Session

    options: dict[str, object] = {"target_override": target_type, "frequency": frequency}
    # Point pyOCD at the bundled pack when present so r7fa4m1ab resolves offline.
    # Absent (e.g. a plain `uv run` dev checkout), pyOCD falls back to the pack
    # installed in the user's cmsis-pack-manager cache, preserving old behaviour.
    # Built-in targets (PSoC 6) pass use_pack=False.
    pack = find_default_pack() if use_pack else None
    if pack is not None:
        options["pack"] = [str(pack)]
    return Session(probe, options=options)


def detect(unique_id: str | None = None, frequency: int = DEFAULT_FREQUENCY_HZ) -> DetectResult:
    """Detect the ESP-Prog-2 and whether an RA4M1 target is reachable through it."""
    return _detect_target(unique_id, frequency, TARGET_TYPE, "RA4M1", use_pack=True)


def detect_psoc6(
    unique_id: str | None = None, frequency: int = DEFAULT_FREQUENCY_HZ
) -> DetectResult:
    """Detect the ESP-Prog-2 and whether a PSoC 6 target is reachable through it."""
    return _detect_target(unique_id, frequency, PSOC6_TARGET_TYPE, "PSoC 6", use_pack=False)


def _detect_target(
    unique_id: str | None,
    frequency: int,
    target_type: str,
    label: str,
    use_pack: bool,
) -> DetectResult:
    probe = _choose_raw(unique_id)
    if probe is None:
        return DetectResult(TargetState.NO_PROBE, "No ESP-Prog-2 / CMSIS-DAP probe connected.")

    info = _to_info(probe)
    session = _open_session(probe, frequency, target_type, use_pack)
    try:
        session.open()  # examines the DP and the Cortex-M core
        target = session.target
        try:
            target.halt()
            pc = target.read_core_register("pc")
            blank = (pc & _PC_ADDRESS_MASK) == (_BLANK_PC & _PC_ADDRESS_MASK)
            if blank:
                return DetectResult(
                    TargetState.CONNECTED_BLANK,
                    f"{label} connected via {info.unique_id} — flash is blank/unprogrammed "
                    f"(pc=0x{pc:08x}). Ready to flash.",
                    info,
                )
            return DetectResult(
                TargetState.CONNECTED,
                f"{label} connected via {info.unique_id} (pc=0x{pc:08x}).",
                info,
            )
        except Exception:
            # Core examined but could not be halted/read — still present and flashable.
            logger.debug("core halt/read failed for %s", info.unique_id, exc_info=True)
            return DetectResult(
                TargetState.CONNECTED, f"{label} connected via {info.unique_id}.", info
            )
    except Exception as exc:  # noqa: BLE001 — surface any link/examine failure as "no target"
        logger.debug("session open failed for %s", info.unique_id, exc_info=True)
        return DetectResult(
            TargetState.NO_TARGET,
            f"Probe {info.unique_id} found, but no {label} target responded over SWD "
            f"({type(exc).__name__}). Check wiring and target power.",
            info,
        )
    finally:
        try:
            session.close()
        except Exception:
            logger.debug("session close failed for %s", info.unique_id, exc_info=True)


def flash(
    hex_path: Path,
    unique_id: str | None = None,
    frequency: int = DEFAULT_FREQUENCY_HZ,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
    manufacturer: str | None = None,
    product: str | None = None,
    boot_cmd_id: int | None = None,
    boot_reply_id: int | None = None,
    serial: str | None = None,
    clear_serial: bool = False,
) -> None:
    """Program ``hex_path`` to the RA4M1 target and reset it. Raises on failure.

    When both ``manufacturer`` and ``product`` are given, the DFU config block is
    also written to the data flash in the same session (after the bootloader hex,
    before the final reset), optionally carrying a per-device ``boot_cmd_id`` /
    ``boot_reply_id`` CAN ID pair. Omit the names to leave the board on the
    bootloader's compiled-in defaults. A ``serial`` (this board's text) adds the unit
    serial record after the block, in the same write and read-back; it is refused
    (``SerialRefusedError``) without the names. With no ``serial`` (``None`` or
    ``""``) a block write keeps the unit serial already on the board: its record is
    read first and written back unchanged, and a new serial replaces it. With
    ``clear_serial`` and no ``serial`` the record area is written erased instead and
    verified with the block; it is refused without the names, like a serial, and so is a
    ``serial`` given with it (``SerialRefusedError``, before any hardware is touched).
    """
    from intelhex import IntelHex
    from pyocd.flash.file_programmer import FileProgrammer

    hex_path = Path(hex_path)
    if not hex_path.is_file():
        raise FileNotFoundError(f"Firmware file not found: {hex_path}")

    # Fail fast on bad names/IDs/serial before touching hardware.
    config_image = _config_image_or_none(
        manufacturer, product, boot_cmd_id, boot_reply_id, serial, clear_serial
    )

    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    probe = _choose_raw(unique_id)
    if probe is None:
        raise ProbeNotFoundError("No ESP-Prog-2 / CMSIS-DAP probe connected.")

    _log(f"Opening {TARGET_TYPE} via {probe.unique_id} @ {frequency // 1000} kHz")
    session = _open_session(probe, frequency)
    session.open()
    try:
        # Reset-and-halt into a known-clean state BEFORE programming. Connecting
        # to a *running* target — the RA4M1 executing its bootloader/app, with
        # the clock configured and USB/CAN/flash-LP peripherals live (a parked
        # bootloader leaves R_FLASH_LP open) — leaves pyOCD's flash algorithm
        # unable to initialize the RA4M1 flash controller: the first program()
        # dies with "flash init failure" and only a second attempt (core already
        # halted from the first) succeeds. Resetting to the halted reset vector
        # first makes every attempt start from the same clean state.
        _log("Reset/halt target")
        session.target.reset_and_halt()
        resolved = hex_path.resolve()
        # Count the firmware bytes the records carry, not the size of the .hex text.
        segments = IntelHex(str(resolved)).segments()
        firmware_bytes = sum(end - start for start, end in segments)
        _log(f"Programming {resolved} ({firmware_bytes} bytes in {len(segments)} segments)")
        bundled = find_default_hex()
        if bundled is not None and resolved == bundled.resolve():
            _log(
                f"This is the bundled bootloader, Embedded-CAN-Bootloaders {BUNDLED_BOOTLOADER_TAG}"
            )
        programmer = FileProgrammer(session, progress=progress)
        programmer.program(str(hex_path))
        if config_image is not None:
            config_image = _keep_board_serial(session, config_image, serial, _log, clear_serial)
            _program_config_image(session, config_image, _log)
            if serial:
                _log(
                    "The unit serial is reported only by bootloaders that know its record "
                    f"(C RA4M1 after {LAST_RA4M1_RELEASE_WITHOUT_SERIAL}); older ones ignore it."
                )
        _log("Resetting target")
        session.target.reset()
        _log("Done.")
    finally:
        try:
            session.close()
        except Exception:
            logger.debug("session close failed for %s", probe.unique_id, exc_info=True)


def ra4m1_metadata_action(base_address: int, image_size: int) -> Ra4m1MetadataAction:
    """What an app flash at ``base_address`` does to the RA4M1 bootloader's metadata block.

    ``"covered"`` when the image overlaps the block at ``RA4M1_METADATA_ADDRESS``, at any base
    address, so the image itself overwrites it and there is nothing left to erase; otherwise
    ``"keep"`` for any address but ``APP_BASE_ADDRESS`` (e.g. 0x8000 for the first, 32 KiB
    Embassy bootloader, whose layout this tool does not own); otherwise ``"erase"``.
    """
    metadata_end = RA4M1_METADATA_ADDRESS + RA4M1_METADATA_SIZE
    if base_address < metadata_end and base_address + image_size > RA4M1_METADATA_ADDRESS:
        return "covered"
    if base_address != APP_BASE_ADDRESS:
        return "keep"
    return "erase"


def _check_metadata_sector(session: Session) -> None:
    """Raise FlashFailedError unless the metadata block is exactly one flash sector.

    pyOCD's sector erase never fails on a wrong memory map: it logs and skips an address
    outside flash, and rounds an unaligned start down to erase a whole larger sector (app
    bytes included). So the geometry is checked before any erase.
    """
    region = session.target.memory_map.get_region_for_address(RA4M1_METADATA_ADDRESS)
    if region is None or not region.is_flash or region.flash is None:
        raise FlashFailedError(
            f"No flash region at the bootloader metadata block 0x{RA4M1_METADATA_ADDRESS:X}; "
            "refusing to erase it."
        )
    sector = region.flash.get_sector_info(RA4M1_METADATA_ADDRESS)
    if not sector or sector.size != RA4M1_METADATA_SIZE or RA4M1_METADATA_ADDRESS % sector.size:
        sector_size = f"0x{sector.size:X}" if sector else "unknown"
        raise FlashFailedError(
            f"Flash sector at 0x{RA4M1_METADATA_ADDRESS:X} is {sector_size}, not the "
            f"0x{RA4M1_METADATA_SIZE:X}-byte bootloader metadata block; refusing to erase it."
        )


def check_app_range(base_address: int, image_size: int) -> None:
    """Raise AppRangeError unless a non-empty image lies in the bootloader's app region.

    The region runs from ``APP_BASE_ADDRESS`` to ``RA4M1_CODE_FLASH_END``.
    """
    if image_size <= 0:
        raise AppRangeError("Refusing to flash an empty application image (0 bytes).")
    if base_address < 0:
        raise AppRangeError(f"Refusing negative app address {base_address}.")
    if base_address < APP_BASE_ADDRESS:
        raise AppRangeError(
            f"Refusing app address 0x{base_address:X}: below 0x{APP_BASE_ADDRESS:X} would "
            "overwrite the bootloader."
        )
    end = base_address + image_size
    if end > RA4M1_CODE_FLASH_END:
        raise AppRangeError(
            f"Refusing app image at 0x{base_address:X} (0x{image_size:X} bytes): it ends at "
            f"0x{end:X}, which runs past the end of code flash 0x{RA4M1_CODE_FLASH_END:X}."
        )


def flash_app(
    bin_path: Path,
    unique_id: str | None = None,
    frequency: int = DEFAULT_FREQUENCY_HZ,
    base_address: int = APP_BASE_ADDRESS,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
) -> None:
    """Program an application ``.bin`` at ``base_address`` and reset. Raises on failure.

    Flash the bootloader with ``flash()`` first — this programs the application
    region ONLY (sector erase of just the written pages, never a chip erase), so
    the already-flashed bootloader is left untouched. A ``.bin`` carries no
    embedded load address, so ``base_address`` (default ``APP_BASE_ADDRESS``) is
    passed explicitly to pyOCD's ``FileProgrammer``.

    At ``APP_BASE_ADDRESS`` it then erases the bootloader's metadata block
    (``RA4M1_METADATA_ADDRESS``) so a stale image record or update marker cannot make the
    bootloader park instead of booting the new app. The erase runs after programming, so a
    failed program never leaves an erased block next to a partial app. An image that
    overlaps the block overwrites it, so the erase is skipped (with a warning at
    ``APP_BASE_ADDRESS``); any other ``base_address`` skips the erase (see
    ``ra4m1_metadata_action``).

    Raises FlashFailedError before the erase when the target's memory map does not put the
    block in exactly one 2 KB flash sector, since pyOCD would otherwise skip it silently or
    erase app bytes along with it.

    Raises AppRangeError before any hardware is touched unless the image is non-empty and lies
    between ``APP_BASE_ADDRESS`` and ``RA4M1_CODE_FLASH_END`` (see ``check_app_range``).
    The image is read once: the bytes range-checked are the bytes programmed.
    """
    from pyocd.flash.eraser import FlashEraser
    from pyocd.flash.file_programmer import FileProgrammer

    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    bin_path = Path(bin_path)
    if not bin_path.is_file():
        raise FileNotFoundError(f"Application file not found: {bin_path}")
    data = bin_path.read_bytes()
    image_size = len(data)
    check_app_range(base_address, image_size)
    _log(f"Keeping the bootloader below 0x{APP_BASE_ADDRESS:X}.")

    probe = _choose_raw(unique_id)
    if probe is None:
        raise ProbeNotFoundError("No ESP-Prog-2 / CMSIS-DAP probe connected.")

    _log(f"Opening {TARGET_TYPE} via {probe.unique_id} @ {frequency // 1000} kHz")
    session = _open_session(probe, frequency)
    session.open()
    try:
        # See flash(): reset-and-halt first so pyOCD's flash algorithm always
        # starts from the same clean state.
        _log("Reset/halt target")
        session.target.reset_and_halt()
        _log(f"Programming {bin_path.name} ({image_size} bytes) @ 0x{base_address:08X}")
        # chip_erase="sector" erases only the pages this .bin touches — the
        # bootloader region below base_address is never erased or written.
        programmer = FileProgrammer(session, progress=progress, chip_erase="sector")
        programmer.program(io.BytesIO(data), file_format="bin", base_address=base_address)
        match ra4m1_metadata_action(base_address, image_size):
            case "erase":
                _check_metadata_sector(session)
                _log(
                    f"Erasing bootloader metadata block @ 0x{RA4M1_METADATA_ADDRESS:08X} "
                    f"({RA4M1_METADATA_SIZE} bytes)"
                )
                FlashEraser(session, FlashEraser.Mode.SECTOR).erase(
                    [(RA4M1_METADATA_ADDRESS, RA4M1_METADATA_ADDRESS + RA4M1_METADATA_SIZE)]
                )
            case "covered" if base_address == APP_BASE_ADDRESS:
                _log(
                    "Warning: the image reaches into the bootloader metadata block at "
                    f"0x{RA4M1_METADATA_ADDRESS:X}, so the bootloader treats it as unvalidated."
                )
            case "covered":
                _log(
                    "The image covers the bootloader metadata block at "
                    f"0x{RA4M1_METADATA_ADDRESS:X}; no separate erase."
                )
            case "keep":
                pass
        _log("Resetting target")
        session.target.reset()
        _log("Done.")
    finally:
        try:
            session.close()
        except Exception:
            logger.debug("session close failed for %s", probe.unique_id, exc_info=True)


def psoc6_flash_segments(image: IntelHex) -> list[tuple[int, bytes]]:
    """Return the ``(address, data)`` segments of ``image`` that belong in PSoC 6 main flash.

    Cypress programming-metadata pseudo-sections are dropped; any other data
    outside main flash (SFLASH, eFuse, ...) is refused rather than written.
    """
    segments: list[tuple[int, bytes]] = []
    for start, end in image.segments():
        if PSOC6_METADATA_START <= start < PSOC6_METADATA_END:
            logger.info("Dropping Cypress metadata section 0x%08X-0x%08X", start, end)
            continue
        if not (start >= PSOC6_FLASH_START and end <= PSOC6_FLASH_END):
            raise FlasherError(
                f"Hex data at 0x{start:08X}-0x{end:08X} is outside PSoC 6 main flash "
                f"(0x{PSOC6_FLASH_START:08X}-0x{PSOC6_FLASH_END:08X}); refusing to flash."
            )
        segments.append((start, bytes(image.tobinarray(start=start, end=end - 1))))
    if not segments:
        raise FlasherError("Hex file contains no data in PSoC 6 main flash.")
    return segments


def flash_psoc6(
    hex_path: Path,
    unique_id: str | None = None,
    frequency: int = DEFAULT_FREQUENCY_HZ,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
) -> None:
    """Program ``hex_path`` to a PSoC 6 target's main flash and reset. Raises on failure."""
    from intelhex import IntelHex
    from pyocd.flash.loader import FlashLoader

    hex_path = Path(hex_path)
    if not hex_path.is_file():
        raise FileNotFoundError(f"Firmware file not found: {hex_path}")

    # Fail fast on out-of-range data before touching hardware.
    segments = psoc6_flash_segments(IntelHex(str(hex_path)))

    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    probe = _choose_raw(unique_id)
    if probe is None:
        raise ProbeNotFoundError("No ESP-Prog-2 / CMSIS-DAP probe connected.")

    _log(f"Opening {PSOC6_TARGET_TYPE} via {probe.unique_id} @ {frequency // 1000} kHz")
    session = _open_session(probe, frequency, PSOC6_TARGET_TYPE, use_pack=False)
    session.open()
    try:
        _log("Reset/halt target")
        session.target.reset_and_halt()
        total = sum(len(data) for _, data in segments)
        _log(f"Programming {hex_path.name} ({total} bytes in {len(segments)} segments)")
        loader = FlashLoader(session, progress=progress)
        for address, data in segments:
            loader.add_data(address, data)
        loader.commit()
        _log("Resetting target")
        session.target.reset()
        _log("Done.")
    finally:
        try:
            session.close()
        except Exception:
            logger.debug("session close failed for %s", probe.unique_id, exc_info=True)


def _refuse_serial_with_clear(serial: str | None, clear_serial: bool) -> None:
    """Raise SerialRefusedError when a new ``serial`` and ``clear_serial`` are both given.

    The two ask for opposite records, so neither is picked silently; the message never
    carries the serial (it reaches the TUI's saved Recent runs).
    """
    if serial and clear_serial:
        raise SerialRefusedError(
            "A new unit serial and clearing the serial were both asked for; give one or the other."
        )


def _config_image_or_none(
    manufacturer: str | None,
    product: str | None,
    boot_cmd_id: int | None = None,
    boot_reply_id: int | None = None,
    serial: str | None = None,
    clear_serial: bool = False,
) -> bytes | None:
    """Build the image written at the config base, or ``None`` when no names are given.

    The image is the DFU config block alone, or with a ``serial`` the block followed by
    the unit serial record (``dfu_config.build_config_image``).

    Raises:
        InvalidNameError: if only one name is supplied or a name or the serial
            violates the frozen contract.
        InvalidCanIdError: if the boot CAN ID pair is half-specified or out of
            range. Both are surfaced at the entry point, not mid-flash.
        SerialRefusedError: if a serial or ``clear_serial`` is given without the names, or
            both are given. The record shares the block's data-flash erase block, so it is
            only written or cleared with the block.
    """
    from .dfu_config import InvalidNameError, build_config_image

    _refuse_serial_with_clear(serial, clear_serial)
    if manufacturer is None and product is None:
        if serial or clear_serial:
            action, opt_out = (
                ("cleared", "do not clear the serial")
                if clear_serial
                else ("written", "leave the serial out")
            )
            raise SerialRefusedError(
                f"A unit serial is only {action} together with the DFU config block, and no "
                "block is written without a device. Select a device (manufacturer and "
                f"product), or {opt_out}."
            )
        return None
    if manufacturer is None or product is None:
        raise InvalidNameError(
            "manufacturer and product must be provided together (or both omitted)."
        )
    return build_config_image(manufacturer, product, boot_cmd_id, boot_reply_id, serial)


def _enable_data_flash_reads(session: Session) -> None:
    """Make the RA4M1 data flash readable over SWD in this halted ``session``."""
    from .dfu_config import DATA_FLASH_ENABLE_ADDR

    # The RA4M1 data-flash region (0x40100000) is unreadable over SWD until data-flash
    # read access is enabled: R_FACI_LP->DFLCTL (0x407EC090) must be 1, followed by a
    # tDSTOP settling wait (~6 us), or every read returns garbage. pyOCD's flash algo
    # enables this internally while programming, but our manual reads run with
    # DFLEN=0, so we must set it ourselves before each of them (FSP r_flash_lp.c ~L1101).
    session.target.write_memory(DATA_FLASH_ENABLE_ADDR, 0x01, transfer_size=8)
    time.sleep(0.001)  # generously covers the 6 us tDSTOP requirement.


def _read_serial_record(session: Session, log: LogCallback) -> bytes | None:
    """Read the unit serial record's bytes off the board, or ``None`` when the read fails.

    A failed read never raises: it must not abort the flash it is part of.
    """
    from pyocd.core import exceptions

    from .dfu_config import CONFIG_ADDRESS, SERIAL_RECORD_OFFSET, SERIAL_RECORD_SIZE

    try:
        _enable_data_flash_reads(session)
        return bytes(
            session.target.read_memory_block8(
                CONFIG_ADDRESS + SERIAL_RECORD_OFFSET, SERIAL_RECORD_SIZE
            )
        )
    except exceptions.Error:
        logger.warning("reading the unit serial record failed", exc_info=True)
        log("Could not read the unit serial record on the board: treating it as having none.")
        return None


def _serial_record_to_write(
    board_record: bytes | None,
    serial: str | None,
    log: LogCallback | None,
    clear_serial: bool = False,
) -> bytes | None:
    """Return the unit serial record a config write carries, or ``None`` for none.

    The one keep-replace-or-clear rule of every config write, RA4M1 and ESP32-S3 alike;
    only the read that fetches ``board_record`` is per target. The write erases the
    record's whole erase block or sector, so ``board_record`` is the ``SERIAL_RECORD_SIZE``
    bytes read at the record's offset first, or ``None`` when that read failed. Given no
    new ``serial`` (``None`` or ``""``), a valid record is returned exactly as read; a new
    ``serial`` replaces it. Anything else there counts as none: no record, an invalid one,
    or what a blank or stock board holds at that offset, which is no record without the
    magic and a matching CRC32.

    With ``clear_serial`` and no new ``serial`` the erased record
    (``ERASED_SERIAL_RECORD``) is returned whatever ``board_record`` holds, so the record
    area is written and read back as erased flash; ``board_record`` only names the serial
    being removed in the log.

    A failed read (``None``) counts as none here as well, and the targets differ, on
    purpose, in when they let it get this far. The RA4M1 path always does
    (``_read_serial_record``): its read is an SWD read in the pyOCD session that has just
    programmed the bootloader, and must not abort that flash. The ESP32-S3 paths do only
    with a new serial, and otherwise stop before their first erase
    (``_read_cancfg_head_to_keep_serial``).

    The serial on the board is device text, so both log lines show it in double quotes: a
    record holding the text ``none``, or a space at either end, stays recognisable.
    """
    board_serial = parse_serial_record(board_record) if board_record is not None else None
    if not serial and clear_serial:
        if log is not None:
            if board_serial is None:
                log("Clearing the unit serial record.")
            else:
                log(f'Removing the unit serial on the board: "{board_serial}"')
        return ERASED_SERIAL_RECORD
    if not serial:
        if board_record is None or board_serial is None:
            return None
        if log is not None:
            log(f'Keeping the unit serial already on the board: "{board_serial}"')
        return board_record
    if board_serial is not None and board_serial != serial and log is not None:
        log(f'The new unit serial replaces the one already on the board: "{board_serial}"')
    return build_serial_record(serial)


def _keep_board_serial(
    session: Session,
    image: bytes,
    serial: str | None,
    log: LogCallback,
    clear_serial: bool = False,
) -> bytes:
    """Return the config image to write: ``image``'s block, then the record the write carries.

    The config image replaces its whole data-flash erase block, the unit serial record
    included. So the record on the board is read first, and ``_serial_record_to_write``
    picks what follows the block: that record exactly as read, the one for a new
    ``serial``, the erased one for ``clear_serial``, or nothing. A record that cannot be
    read counts as none here.
    """
    record = _serial_record_to_write(_read_serial_record(session, log), serial, log, clear_serial)
    block = image[:BLOCK_SIZE]
    return block if record is None else with_serial_record(block, record)


def _program_config_image(session: Session, image: bytes, log: LogCallback) -> None:
    """Program ``image`` (the DFU config block, alone or followed by the unit serial
    record) to the DFU config address via the flash algorithm and read-back-verify.
    Assumes the target is already halted in this ``session``.
    """
    from pyocd.flash.loader import FlashLoader

    from .dfu_config import CONFIG_ADDRESS, SERIAL_RECORD_OFFSET

    record = image[SERIAL_RECORD_OFFSET:] or None
    log(f"Writing {_config_content(record)} ({len(image)} bytes) @ 0x{CONFIG_ADDRESS:08X}")
    loader = FlashLoader(session, no_reset=True)
    loader.add_data(CONFIG_ADDRESS, image)
    loader.commit()

    _enable_data_flash_reads(session)
    readback = bytes(session.target.read_memory_block8(CONFIG_ADDRESS, len(image)))
    if readback != image:
        # Never the bytes themselves: they hold the unit serial (see the module Invariants).
        raise FlashFailedError(
            f"DFU config read-back mismatch at 0x{CONFIG_ADDRESS:08X}: first difference at "
            f"+0x{_first_difference(image, readback):X} ({len(image)} bytes written)"
        )
    if record is None:
        log("DFU config verified.")
    elif record == ERASED_SERIAL_RECORD:
        log("DFU config verified, unit serial record erased.")
    else:
        log("DFU config and unit serial record verified.")


def _config_content(serial_record: bytes | None) -> str:
    """Name what a config write carries: the block, then the record it writes, if any."""
    if serial_record is None:
        return "DFU config block"
    if serial_record == ERASED_SERIAL_RECORD:
        return "DFU config block and erased unit serial record"
    return "DFU config block and unit serial record"


def write_dfu_config(
    manufacturer: str,
    product: str,
    unique_id: str | None = None,
    frequency: int = DEFAULT_FREQUENCY_HZ,
    log: LogCallback | None = None,
) -> None:
    """Write only the DFU name config block to the RA4M1 data flash (standalone).

    Opens its own session, reset-and-halts, programs the 80-byte block through
    the flash algorithm, and read-back-verifies. Raises on failure. A unit serial
    already on the board is kept, as in ``flash``: its record is written back after
    the block.
    """
    block = build_config_block(manufacturer, product)

    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    probe = _choose_raw(unique_id)
    if probe is None:
        raise ProbeNotFoundError("No ESP-Prog-2 / CMSIS-DAP probe connected.")

    _log(f"Opening {TARGET_TYPE} via {probe.unique_id} @ {frequency // 1000} kHz")
    session = _open_session(probe, frequency)
    session.open()
    try:
        _log("Reset/halt target")
        session.target.reset_and_halt()
        _program_config_image(session, _keep_board_serial(session, block, None, _log), _log)
        _log("Resetting target")
        session.target.reset()
        _log("Done.")
    finally:
        try:
            session.close()
        except Exception:
            logger.debug("session close failed for %s", probe.unique_id, exc_info=True)


# ---------------------------------------------------------------------------
# ESP-Prog-2 OWN firmware (esp-usb-bridge) — prebuilt image flashed with esptool.
# ---------------------------------------------------------------------------

# Espressif's prebuilt image. NOTE: the launchpad image is the JTAG-interface
# build WITH mass storage — NOT what this project wants. The bundled
# firmware/esp-prog2.bin is instead a locally-built SWD/CMSIS-DAP + MSC-disabled
# variant (see firmware/README.md). So the official download is saved under a
# separate name and never overwrites the bundled SWD build.
PROBE_FIRMWARE_URL: Final[str] = "https://espressif.github.io/esp-usb-bridge/esp-prog2.bin"
PROBE_CHIP: Final[str] = "esp32s3"
PROBE_FLASH_OFFSET: Final[str] = "0x0"  # merged image: bootloader + partition table + app
_PROBE_BIN_NAME = "esp-prog2.bin"
_OFFICIAL_BIN_NAME = "esp-prog2-official-jtag.bin"


@dataclass(frozen=True)
class ProbeSerial:
    """The running ESP-Prog-2 bridge's serial port (the only unambiguous identification)."""

    device: str
    pid: int


def find_probe_firmware() -> Path | None:
    """Locate the bundled firmware/esp-prog2.bin regardless of launch directory."""
    return _find_bundled("firmware", _PROBE_BIN_NAME)


@dataclass(frozen=True, slots=True)
class SerialPortInfo:
    """One serial port as the OS lists it; ``serial_number`` is its USB serial, if any."""

    device: str
    description: str
    vid: int | None
    pid: int | None
    serial_number: str | None = None

    @property
    def is_esp_prog_bridge(self) -> bool:
        # Only the running bridge is unambiguous: in ROM download mode the ESP-Prog-2
        # enumerates as 303A:1001, the same as any ESP32-S3 board on USB-Serial-JTAG.
        return self.vid == ESP_PROG_VID and self.pid == ESP_PROG_PID

    @property
    def is_download_mode_candidate(self) -> bool:
        """An ESP32-S3 on USB-Serial-JTAG: the ESP-Prog-2 in download mode OR a SOLO board."""
        return self.vid == ESP_PROG_VID and self.pid == ESP32S3_USB_JTAG_PID


def list_serial_ports() -> list[SerialPortInfo]:
    """List every serial port, sorted by device name, for picking a SOLO board's port."""
    from serial.tools import list_ports

    ports = (
        SerialPortInfo(p.device, p.description, p.vid, p.pid, p.serial_number)
        for p in list_ports.comports()
    )
    return sorted(ports, key=lambda port: port.device)


def find_probe_serial() -> ProbeSerial | None:
    """Find the running ESP-Prog-2 bridge's port; never guesses from a 303A:1001 port."""
    for port in list_serial_ports():
        if port.is_esp_prog_bridge:
            return ProbeSerial(port.device, ESP_PROG_PID)
    return None


def find_download_mode_candidates() -> list[SerialPortInfo]:
    """List the 303A:1001 ports: each is the ESP-Prog-2 in download mode or a SOLO board."""
    return [port for port in list_serial_ports() if port.is_download_mode_candidate]


def download_probe_firmware(dest: Path | None = None, log: LogCallback | None = None) -> Path:
    """Download Espressif's OFFICIAL esp-prog2.bin (JTAG build) for reference.

    Saved as ``esp-prog2-official-jtag.bin`` so it never overwrites the bundled
    SWD/CMSIS-DAP build that the flasher uses by default. This image is JTAG-mode
    with mass storage — flashing it will disable SWD/CMSIS-DAP and re-add the MSC
    drive, so only use it deliberately (via --probe-bin).
    """
    # Use the OS trust store so corporate TLS interception doesn't break the
    # download (Python's bundled certifi often lacks the local root CA).
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception:
        logger.debug("truststore injection failed, using default SSL context", exc_info=True)

    if dest is None:
        bundled = find_probe_firmware()
        base = bundled.parent if bundled else (Path.cwd() / "firmware")
        dest = base / _OFFICIAL_BIN_NAME
    else:
        dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if log:
        log(f"Downloading {PROBE_FIRMWARE_URL}")
    with urllib.request.urlopen(PROBE_FIRMWARE_URL, timeout=_DOWNLOAD_TIMEOUT_S) as resp:
        data = resp.read()
    if not data[:1] == b"\xe9":
        raise FlashFailedError("Downloaded file is not an ESP image (missing 0xE9 magic).")
    dest.write_bytes(data)
    if log:
        log(f"Saved {len(data)} bytes to {dest}")
    return dest


def flash_probe(
    bin_path: Path,
    port: str | None = None,
    baud: int = DEFAULT_BAUD_RATE,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
) -> None:
    """Flash the ESP-Prog-2's own firmware (ESP32-S3) with esptool. Raises on failure.

    The board must be in ROM download mode (hold BOOT, tap RESET) — the running
    bridge firmware does not expose a self-reflash path on its CDC port.
    """
    bin_path = Path(bin_path)
    if not bin_path.is_file():
        raise FileNotFoundError(f"Firmware file not found: {bin_path}")

    args = _esptool_command(PROBE_CHIP)
    if port:
        args += ["--port", port]
    args += ["--baud", str(baud), "write-flash", PROBE_FLASH_OFFSET, str(bin_path)]

    if log:
        log("esptool " + " ".join(args[3:]))
    returncode = _run_esptool(args, progress, log)
    if returncode != 0:
        raise FlashFailedError(
            f"esptool exited with code {returncode}. "
            "Is the ESP-Prog-2 in download mode (hold BOOT, tap RESET)?"
        )


def _esptool_command(chip: str) -> list[str]:
    """Return the argv prefix that runs esptool for ``chip``, from source or a frozen build."""
    if getattr(sys, "frozen", False):
        # No "esptool" script on PATH and sys.executable is this bundle itself —
        # re-exec it with a hidden flag that cli.py dispatches to esptool.main().
        return [sys.executable, ESPTOOL_SHIM_FLAG, "--chip", chip]
    return [sys.executable, "-m", "esptool", "--chip", chip]


def _run_esptool(
    args: list[str], progress: ProgressCallback | None, log: LogCallback | None
) -> int:
    """Run esptool, streaming its output to ``log`` and its percentages to ``progress``.

    Returns esptool's exit code; callers turn a non-zero code into their own error.
    """
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if line and log:
            log(line)
        match = ESPTOOL_PROGRESS.search(line)
        if match and progress:
            with contextlib.suppress(ValueError):
                progress(float(match.group(1)))
    return proc.wait()


# ---------------------------------------------------------------------------
# ESP32-S3 CAN node — DFU config block in the node's `cancfg` data partition,
# written over the NODE's own serial/USB download port (not the ESP-Prog-2's).
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PartitionEntry:
    """One entry of an ESP-IDF partition table."""

    name: str
    partition_type: int
    subtype: int
    offset: int
    size: int


def parse_partition_table(table: bytes) -> list[PartitionEntry]:
    """Decode a raw ESP-IDF partition table, or return ``[]`` if ``table`` holds none.

    Entries are read until the erased-flash (0xFFFF) or MD5 (0xEBEB) marker. An
    entry with any other unknown magic means this is not a partition table (blank
    or foreign flash), so nothing is returned rather than an untrustworthy prefix.
    """
    entries: list[PartitionEntry] = []
    for start in range(0, len(table) - _PARTITION_ENTRY_SIZE + 1, _PARTITION_ENTRY_SIZE):
        magic, partition_type, subtype, offset, size, raw_name, _flags = struct.unpack_from(
            _PARTITION_ENTRY_FORMAT, table, start
        )
        if magic in (_PARTITION_END_MAGIC, _PARTITION_MD5_MAGIC):
            break
        if magic != _PARTITION_ENTRY_MAGIC:
            return []
        name = raw_name.split(b"\x00", 1)[0].decode("ascii", "replace")
        entries.append(PartitionEntry(name, partition_type, subtype, offset, size))
    return entries


def cancfg_offset_from_table(table: bytes) -> int | None:
    """Return the ``cancfg`` partition offset named by a raw partition table.

    Returns ``None`` when ``table`` holds no valid partition table (e.g. blank
    flash) so the caller can fall back to ``DEFAULT_CANCFG_OFFSET``.

    Raises:
        FlasherError: if the table is valid but has no cancfg data partition —
            the node firmware would never read a block written anywhere else.
    """
    entries = parse_partition_table(table)
    if not entries:
        return None
    for entry in entries:
        if (
            entry.partition_type == PARTITION_TYPE_DATA
            and entry.subtype == CANCFG_PARTITION_SUBTYPE
            and entry.name == CANCFG_PARTITION_NAME
        ):
            return entry.offset
    raise FlasherError(
        f"The node's partition table has no {CANCFG_PARTITION_NAME!r} data partition "
        f"(subtype 0x{CANCFG_PARTITION_SUBTYPE:02X}); is this a CAN node running node_updater?"
    )


PortLister = Callable[[], list[SerialPortInfo]]
# Opens and closes a port at NODE_TOUCH_BAUD; _touch_1200_baud is the real one.
PortTouch = Callable[[str], None]
# Returns the port esptool should use for the board on the given port. Injected so tests
# never list or touch real ports; _enter_node_download_mode is the real one.
DownloadModeEntry = Callable[[str, LogCallback | None], str]


def _touch_1200_baud(port: str) -> None:
    """Open ``port`` at 1200 baud with DTR and RTS low, then close it."""
    import serial

    link = serial.Serial()
    link.port = port
    link.baudrate = NODE_TOUCH_BAUD
    link.dtr = False
    link.rts = False
    try:
        link.open()
        link.close()
    except (serial.SerialException, OSError):
        # The board restarts while the port is open, so open or close failing is expected.
        logger.debug("1200-baud touch on %s ended with an error", port, exc_info=True)


def _enter_node_download_mode(
    port: str,
    log: LogCallback | None,
    *,
    list_ports: PortLister = list_serial_ports,
    touch: PortTouch = _touch_1200_baud,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Return the port esptool should use for the board on ``port``.

    A port that is the board's running app or updater gets a 1200-baud touch, and the
    board is followed to the 303A:1001 ROM download port it restarts as. Two kinds of port
    are running firmware:

    - One whose USB serial is a bare 12-hex-digit MAC: any updater up to
      ``LAST_ESP32_RELEASE_WITHOUT_SERIAL``, and a newer one on a board with no unit
      serial. It is followed, by that MAC only, to the ROM port whose serial is the same
      MAC with colons.
    - An Espressif (303A) port with any other USB serial that is not a ROM port's MAC with
      colons: a newer updater reports the board's unit serial there. The ROM port still
      reports the MAC, which the unit serial does not tell, so the board is followed to
      the one 303A:1001 port that was not in the listing taken before the touch.

    Any other port (already the ROM port, no USB serial, not listed, not an Espressif
    device) is returned unchanged.

    Raises:
        FlashFailedError: no ROM port for the board appeared within
            NODE_ROM_PORT_TIMEOUT_S, or several new ROM ports appeared at once, so the
            board cannot be told apart. Neither message carries a USB serial or a MAC:
            those go to ``log`` only.
    """
    before = list_ports()
    listed = next((info for info in before if info.device == port), None)
    if listed is None or listed.serial_number is None:
        return port
    usb_serial = listed.serial_number
    rom_serial: str | None = None
    if _BARE_MAC_SERIAL.fullmatch(usb_serial):
        rom_serial = ":".join(usb_serial[i : i + 2] for i in range(0, 12, 2)).upper()
    elif listed.vid != ESP_PROG_VID or _ROM_PORT_SERIAL.fullmatch(usb_serial):
        return port
    # The same COM name can come back as another device, so a port is its name and serial.
    listed_before = {(info.device, info.serial_number) for info in before}
    if log:
        log(f"{port} is running firmware (USB serial {usb_serial}); sending a 1200-baud touch")
    touch(port)
    deadline = clock() + NODE_ROM_PORT_TIMEOUT_S
    while True:
        rom_ports = [info for info in list_ports() if info.is_download_mode_candidate]
        if rom_serial is not None:
            found = [p for p in rom_ports if (p.serial_number or "").upper() == rom_serial][:1]
        else:
            found = [p for p in rom_ports if (p.device, p.serial_number) not in listed_before]
        if len(found) > 1:
            raise FlashFailedError(
                f"Several boards entered ROM download mode at once, so the one on {port} "
                "cannot be told apart. Connect one board only, then rerun."
            )
        if found:
            if log:
                log(f"{port} -> ROM download port {found[0].device}")
            return found[0].device
        if clock() >= deadline:
            raise FlashFailedError(
                f"{port} did not restart into ROM download mode: its 303A:1001 port did not "
                f"appear within {NODE_ROM_PORT_TIMEOUT_S:g} s. {_DOWNLOAD_MODE_HINT}"
            )
        sleep(NODE_ROM_PORT_POLL_S)


def _run_node_esptool(
    port: str,
    baud: int,
    command: list[str],
    log: LogCallback | None,
    progress: ProgressCallback | None = None,
    runner: EsptoolRunner = _run_esptool,
    after: ResetMode | None = None,
) -> None:
    reset_args = ["--after", after] if after is not None else []
    esptool_args = ["--port", port, "--baud", str(baud), *reset_args, *command]
    if log:
        log(f"esptool --chip {NODE_CHIP} " + " ".join(esptool_args))
    returncode = runner(_esptool_command(NODE_CHIP) + esptool_args, progress, log)
    if returncode != 0:
        raise FlashFailedError(
            f"esptool exited with code {returncode}. Is the node's ESP32-S3 connected on "
            f"{port} and in download mode? {_DOWNLOAD_MODE_HINT}"
        )


def _reboot_node_board(port: str, log: LogCallback | None, runner: EsptoolRunner) -> None:
    """Reboot the board with a watchdog reset, tolerating the port vanishing mid-call.

    Over USB-Serial-JTAG the chip resets and the port disappears while esptool still
    holds it, so esptool exits non-zero after a successful reset; that is not a failure.
    """
    esptool_args = ["--port", port, "--before", "no-reset", "--after", "watchdog-reset", "chip-id"]
    if log:
        log(f"esptool --chip {NODE_CHIP} " + " ".join(esptool_args))
    returncode = runner(_esptool_command(NODE_CHIP) + esptool_args, None, log)
    if returncode != 0 and log:
        log("board rebooted (the USB port re-enumerates)")


def _read_node_flash(
    port: str,
    baud: int,
    offset: int,
    size: int,
    log: LogCallback | None,
    runner: EsptoolRunner = _run_esptool,
    after: ResetMode | None = None,
) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        out_path = Path(tmp) / "read.bin"
        _run_node_esptool(
            port,
            baud,
            ["read-flash", f"0x{offset:X}", str(size), str(out_path)],
            log,
            runner=runner,
            after=after,
        )
        return out_path.read_bytes()


def _node_cancfg_offset(
    port: str, baud: int, log: LogCallback | None, runner: EsptoolRunner = _run_esptool
) -> int:
    table = _read_node_flash(
        port, baud, PARTITION_TABLE_OFFSET, PARTITION_TABLE_SIZE, log, runner, after="no-reset"
    )
    offset = cancfg_offset_from_table(table)
    if offset is None:
        offset = DEFAULT_CANCFG_OFFSET
        logger.info("No partition table at 0x%X; using 0x%X", PARTITION_TABLE_OFFSET, offset)
        if log:
            log(
                f"No valid partition table at 0x{PARTITION_TABLE_OFFSET:X}; "
                f"using the default cancfg offset 0x{offset:X}"
            )
    elif log:
        log(f"Found {CANCFG_PARTITION_NAME} partition @ 0x{offset:X}")
    return offset


def _read_cancfg_head(
    port: str, baud: int, offset: int, log: LogCallback | None, runner: EsptoolRunner
) -> bytes:
    """Read the start of a cancfg partition: the v2 block and both records after it."""
    return _read_node_flash(port, baud, offset, _CANCFG_HEAD_SIZE, log, runner, after="no-reset")


def _read_cancfg_head_to_keep_serial(
    port: str,
    baud: int,
    offset: int,
    serial: str | None,
    log: LogCallback | None,
    runner: EsptoolRunner,
    clear_serial: bool = False,
) -> bytes | None:
    """Read the start of cancfg for a unit serial record to keep, before a write erases it.

    A failed read is retried once. Still failing with no new ``serial`` and no
    ``clear_serial``, it raises: the write would erase a serial this run could not see, and
    nothing has been erased yet, so stopping is safe. With either the record is replaced
    anyway, so it warns and returns ``None``.

    Raises:
        FlashFailedError: both reads failed and neither a new serial nor a clear was given.
    """
    try:
        return _read_cancfg_head(port, baud, offset, log, runner)
    except FlashFailedError:
        logger.warning("reading the unit serial record failed; retrying once", exc_info=True)
        if log:
            log("Could not read the unit serial record on the board; reading it once more.")
    try:
        return _read_cancfg_head(port, baud, offset, log, runner)
    except FlashFailedError as exc:
        if not serial and not clear_serial:
            raise FlashFailedError(
                "The unit serial record on the board could not be read, so a serial already "
                "on the board would be erased; nothing was erased or written. Rerun, give a "
                "unit serial (--serial) to write one regardless, or clear the serial "
                f"(--clear-serial) to go on regardless. The read failed: {exc}"
            ) from exc
        logger.warning("reading the unit serial record failed twice", exc_info=True)
        if log:
            log(
                "WARNING: could not read the unit serial record on the board; "
                + (
                    "the new unit serial is written regardless and replaces any serial "
                    "already there"
                    if serial
                    else "it is cleared regardless"
                )
            )
        return None


def _serial_record_in(cancfg_head: bytes | None) -> bytes | None:
    """The bytes at the unit serial record's offset of a cancfg read, ``None`` for no read."""
    if cancfg_head is None:
        return None
    return cancfg_head[SERIAL_RECORD_OFFSET : SERIAL_RECORD_OFFSET + SERIAL_RECORD_SIZE]


def _log_node_serial_notes(serial: str | None, log: LogCallback | None) -> None:
    """Say which updaters report a new unit serial, and warn when USB will not show all of it.

    Both depend on the new ``serial`` alone, so they are logged before the board is touched.
    """
    if not serial or log is None:
        return
    log(
        "The unit serial is reported by ESP32 updaters newer than "
        f"{LAST_ESP32_RELEASE_WITHOUT_SERIAL}; older ones ignore it."
    )
    cut = len(serial) - NODE_USB_SERIAL_MAX_LEN
    if cut > 0:
        log(
            f"WARNING: the unit serial has {len(serial)} characters and the updater's USB "
            f"serial number carries only the first {NODE_USB_SERIAL_MAX_LEN}, so the last "
            f"{cut} character{'s' if cut > 1 else ''} will be missing there; CAN reports "
            f"all {len(serial)}"
        )


@contextlib.contextmanager
def _naming_a_kept_serial_on_failure(
    serial_record: bytes | None, serial: str | None, log: LogCallback | None
) -> Iterator[None]:
    """Wrap a cancfg write from its first erase to its verified read-back.

    When a step in it fails while the write was keeping the board's own unit serial (no
    new ``serial``, a ``serial_record`` read off the board), that serial may already be
    erased, and only this run knew it. So the log names it, to be written back; the
    exception passes on unchanged and never carries it.
    """
    try:
        yield
    except Exception:
        kept = parse_serial_record(serial_record) if serial_record and not serial else None
        if kept is not None and log is not None:
            log(
                "WARNING: this write failed after its erase began, so the unit serial the "
                f'board held may be gone; rerun with --serial "{kept}" to write it back'
            )
        raise


def provision_node(
    port: str,
    manufacturer: str,
    product: str,
    boot_cmd_id: int | None = None,
    boot_reply_id: int | None = None,
    baud: int = DEFAULT_BAUD_RATE,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
    profile: BoardProfile | None = None,
    serial: str | None = None,
    clear_serial: bool = False,
    runner: EsptoolRunner = _run_esptool,
    enter_download_mode: DownloadModeEntry = _enter_node_download_mode,
) -> None:
    """Write the DFU config block to an ESP32-S3 CAN node's cancfg partition and verify it.

    The offset comes from the node's partition table (``DEFAULT_CANCFG_OFFSET`` if
    it has none). With a ``profile``, its board-profile record follows the block as
    the full 4 KB cancfg image (board_profile.build_cancfg_image); the block's names
    and IDs still come from the arguments. The record is written as v2 only when the
    node already holds a valid v2 record (so its updater reads v2); otherwise as v1, since
    an older updater rejects v2 and falls back to its default TWAI pins.

    A ``serial`` (this board's text) adds the unit serial record at
    ``dfu_config.SERIAL_RECORD_OFFSET``. The write erases the whole cancfg sector, so the
    start of cancfg is read first: with no ``serial`` (``None`` or ``""``) a valid record
    already there is written back byte for byte, and a new serial replaces it. With
    ``clear_serial`` and no ``serial`` the record area is written erased and covered by the
    read-back. Without a profile, and with no record to write, keep or clear, the image is
    the 80-byte block alone.

    That read failing is handled by what it is needed for. With a profile it raises
    ``FlashFailedError`` at once: the read also tells the node's board-profile record
    version, and guessing v1 could drop the board's safe holds. Without a profile it is
    retried once; still failing, it raises ``FlashFailedError`` before anything is erased
    when neither ``serial`` nor ``clear_serial`` is given (a serial on the board would be
    lost unseen), and with either it logs a warning and writes, since the record is
    replaced anyway.

    Without a profile the write also erases a board-profile record the node holds (the
    sector is erased whole and only the block and the unit serial record are written
    back), so the updater falls back to its default pins with no safe holds; a valid one
    found by the read is named in a warning first, and when that read failed (a write
    going on for ``serial`` or ``clear_serial``) a warning says any one there is erased.

    If the write or its read-back fails while a serial already on the board was being
    kept, the log names that serial, so it can be written back with ``serial``.

    After writing, everything written is read back and compared byte-for-byte. Before the
    first esptool call, a board running its firmware is moved to its ROM download port
    (_enter_node_download_mode), which every esptool call then uses. Every esptool step runs
    with ``--after no-reset`` (a hard reset would drop the USB port mid-sequence); once
    the read-back matches, a final watchdog-reset ``chip-id`` call reboots the board.

    Raises:
        InvalidNameError, InvalidCanIdError, InvalidProfileError: bad names/IDs, a bad
            serial or a bad profile record, before any hardware I/O.
        SerialRefusedError: a ``serial`` together with ``clear_serial``, before any
            hardware I/O.
        FlasherError: a valid partition table without a cancfg partition.
        FlashFailedError: the board did not reach download mode, esptool failed, the
            start of cancfg could not be read (with a profile; without one only when no
            ``serial`` or ``clear_serial`` replaces the record), or the read-back differs
            from what was written.
    """
    from .board_profile import (
        PROFILE_RECORD_OFFSET,
        PROFILE_VERSION_V1,
        PROFILE_VERSION_V2,
        build_cancfg_image,
        parse_profile_record,
        profile_record_version,
    )

    # Fail fast on bad names/IDs, a bad serial and on either record before touching hardware.
    block = build_config_block(manufacturer, product, boot_cmd_id, boot_reply_id)
    validate_serial(serial or "")
    _refuse_serial_with_clear(serial, clear_serial)
    if profile is not None:
        for candidate in (PROFILE_VERSION_V1, PROFILE_VERSION_V2):
            build_cancfg_image(block, profile.record_for(candidate), candidate)
    _log_node_serial_notes(serial, log)
    port = enter_download_mode(port, log)
    offset = _node_cancfg_offset(port, baud, log, runner)
    if profile is not None:
        # A failed read stays an error here: it also tells the node's record version.
        current = _read_cancfg_head(port, baud, offset, log, runner)
        serial_record = _serial_record_to_write(
            _serial_record_in(current), serial, log, clear_serial
        )
        version = profile_record_version(current[PROFILE_RECORD_OFFSET:]) or PROFILE_VERSION_V1
        if log:
            held = "a v2" if version == PROFILE_VERSION_V2 else "no v2"
            log(f"Writing board-profile record v{version} (the node holds {held} record)")
        image = build_cancfg_image(block, profile.record_for(version), version, serial_record)
    else:
        head = _read_cancfg_head_to_keep_serial(
            port, baud, offset, serial, log, runner, clear_serial
        )
        serial_record = _serial_record_to_write(_serial_record_in(head), serial, log, clear_serial)
        image = block if serial_record is None else with_serial_record(block, serial_record)
        if log and head is None:
            # The failed read could not show a board-profile record, but the erase takes it.
            log(
                "WARNING: the board-profile record on the board could not be read either; "
                "this write erases any one there (its TWAI pins and safe pin holds), and the "
                "updater will then use its defaults"
            )
        elif log and head and parse_profile_record(head[PROFILE_RECORD_OFFSET:]) is not None:
            log(
                "WARNING: this write erases the board-profile record on the board (its TWAI "
                "pins and safe pin holds); the updater will use its defaults"
            )

    if log:
        log(f"Writing {_config_content(serial_record)} ({len(image)} bytes) @ 0x{offset:X}")
    with _naming_a_kept_serial_on_failure(serial_record, serial, log):
        with tempfile.TemporaryDirectory() as tmp:
            image_path = Path(tmp) / "cancfg.bin"
            image_path.write_bytes(image)
            _run_node_esptool(
                port,
                baud,
                ["write-flash", f"0x{offset:X}", str(image_path)],
                log,
                progress,
                runner,
                after="no-reset",
            )

        readback = _read_node_flash(port, baud, offset, len(image), log, runner, after="no-reset")
        if readback != image:
            # Never the bytes themselves: they hold the unit serial (see the module Invariants).
            raise FlashFailedError(
                f"Node config read-back mismatch at 0x{offset:X}: first difference at "
                f"+0x{_first_difference(image, readback):X} ({len(image)} bytes written)"
            )
    if log:
        log("Node config verified.")
    _reboot_node_board(port, log, runner)


@dataclass(frozen=True, slots=True)
class NodeConfig:
    """What a node's cancfg partition decodes to; ``None`` parts are unprovisioned or invalid.

    ``serial`` is the unit serial text, ``None`` when the node holds no valid record.
    """

    config: DfuConfig | None
    profile: ProfileRecord | None
    serial: str | None = None


def read_node_config(
    port: str,
    baud: int = DEFAULT_BAUD_RATE,
    log: LogCallback | None = None,
    runner: EsptoolRunner = _run_esptool,
    enter_download_mode: DownloadModeEntry = _enter_node_download_mode,
) -> NodeConfig:
    """Read and decode a node's cancfg: DFU config block, board-profile record, unit serial.

    A ``None`` config means the block is unprovisioned or invalid — the node then
    uses its defaults (0x79E/0x79F, empty name). A ``None`` profile means the
    updater falls back to ``DEFAULT_PROFILE_RECORD``. A ``None`` serial means no valid
    unit serial record. All three parts come from one read.
    A board running its firmware is first moved to its ROM download port
    (_enter_node_download_mode). Every esptool step runs with ``--after no-reset``; a final
    watchdog-reset ``chip-id`` call then reboots the board.

    Raises:
        FlasherError: a valid partition table without a cancfg partition.
        FlashFailedError: the board did not reach download mode, or esptool failed.
    """
    from .board_profile import PROFILE_RECORD_OFFSET, parse_profile_record
    from .dfu_config import parse_config_block

    port = enter_download_mode(port, log)
    offset = _node_cancfg_offset(port, baud, log, runner)
    data = _read_cancfg_head(port, baud, offset, log, runner)
    _reboot_node_board(port, log, runner)
    return NodeConfig(
        parse_config_block(data[:BLOCK_SIZE]),
        parse_profile_record(data[PROFILE_RECORD_OFFSET:]),
        parse_serial_record(data[SERIAL_RECORD_OFFSET:]),
    )


# ---------------------------------------------------------------------------
# SOLO boards (ESP32-S3) — the Embedded-CAN-Bootloaders "one updater" release
# bundle plus a per-board cancfg image, written over the board's own USB port.
# ---------------------------------------------------------------------------

SOLO_BUNDLE_REPO: Final[str] = "XiaoKChen/Embedded-CAN-Bootloaders"
SOLO_BUNDLE_TAG_PREFIX: Final[str] = "c-cpp-esp32-"  # release tags: c-cpp-esp32-vX.Y.Z
# c-cpp-esp32-v1.5.0 carries all three layouts (node-16MB, the IDU Interaction board, since
# v1.4.0) and is the first whose updater reports the unit serial, so every SOLO preset
# flashes from it.
DEFAULT_SOLO_BUNDLE_TAG: Final[str] = "c-cpp-esp32-v1.5.0"
# FROZEN CONTRACT — the first Embedded-CAN-Bootloaders bundle whose bootloader and updater
# read board-profile record v2. Older ones reject v2 and fall back to TX 4/RX 5 with no holds.
PROFILE_V2_MIN_BUNDLE_VERSION: Final[tuple[int, int, int]] = (1, 3, 0)
# manifest.json "version": the release tag minus "c-cpp-esp32-v" ("1.2.1"), or a git-describe
# snapshot ("1.2.1-4-gabc1234-dirty") whose leading X.Y.Z is the last release before it.
_BUNDLE_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:\D|$)")
SOLO_BUNDLE_ASSET_PATTERN: Final[str] = "esp32s3-can-updater-*.zip"
SOLO_MANIFEST_NAME: Final[str] = "manifest.json"
SOLO_MANIFEST_FORMAT: Final[int] = 1
SOLO_FLASH_MODE: Final[str] = "dio"
SOLO_FLASH_FREQ: Final[str] = "80m"
# A stock Arduino-ESP32 layout keeps its app at 0x10000; "migrate from stock" erases
# what it left where the new phy_init, cancfg and bootcnt partitions now live.
STOCK_MIGRATION_ERASE_OFFSET: Final[int] = 0x10000
STOCK_MIGRATION_ERASE_SIZE: Final[int] = 0x10000
OTADATA_SIZE: Final[int] = 0x2000  # two 4 KB otadata sectors
# esp_ota_select_entry_t (esp_flash_partitions.h): ota_seq, seq_label[20], ota_state,
# crc. The bootloader boots slot (ota_seq - 1) % <slot count>, so sequence 1 is ota_0.
_OTA_SEQ_OTA_0: Final[int] = 1
_OTA_SEQ_LABEL_SIZE: Final[int] = 20
# UNDEFINED, not PENDING_VERIFY: a USB install is not a rollback candidate.
_OTA_IMG_UNDEFINED: Final[int] = 0xFFFFFFFF
_ESP_IMAGE_MAGIC: Final[bytes] = b"\xe9"
_SOLO_FILE_KEYS: Final[tuple[str, ...]] = ("bootloader", "updater", "otadata")
_HEX_PREFIX: Final[str] = "0x"

GhRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class SoloLayout:
    """One flash layout of a bundle's manifest: its partition-table image, size and offsets."""

    table: Path
    flash_size: str
    bootloader: int
    table_offset: int
    otadata: int
    cancfg: int
    factory: int
    ota_0: int


@dataclass(frozen=True, slots=True)
class SoloBundle:
    """A validated release bundle: its version, the shared images and its flash layouts."""

    version: str
    bootloader: Path
    updater: Path
    otadata: Path
    layouts: dict[str, SoloLayout]


def _manifest_name(parent: str, key: str) -> str:
    return f"{parent}.{key}" if parent else key


def _manifest_field(table: dict[str, object], key: str, parent: str) -> object:
    if key not in table:
        raise BundleError(f"manifest.json has no {_manifest_name(parent, key)!r}")
    return table[key]


def _manifest_table(value: object, name: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise BundleError(f"manifest.json {name!r} must be an object")
    return value


def _manifest_str(table: dict[str, object], key: str, parent: str) -> str:
    value = _manifest_field(table, key, parent)
    if not isinstance(value, str):
        raise BundleError(f"manifest.json {_manifest_name(parent, key)!r} must be a string")
    return value


def _manifest_offset(table: dict[str, object], key: str, parent: str) -> int:
    text = _manifest_str(table, key, parent)
    try:
        if not text.lower().startswith(_HEX_PREFIX):
            raise ValueError(text)
        return int(text, 16)
    except ValueError:
        raise BundleError(
            f"manifest.json {_manifest_name(parent, key)!r} must be a hex offset like "
            f"'0x8000', got {text!r}"
        ) from None


def _bundle_file(bundle_dir: Path, table: dict[str, object], key: str, parent: str) -> Path:
    name = _manifest_str(table, key, parent)
    # Bare file names only: a manifest must not point outside its own bundle.
    if not name or Path(name).name != name or name in (".", ".."):
        raise BundleError(
            f"manifest.json {_manifest_name(parent, key)!r} must be a file name in the bundle, "
            f"got {name!r}"
        )
    path = bundle_dir / name
    if not path.is_file():
        raise BundleError(f"Bundle file {name!r} ({_manifest_name(parent, key)}) is missing")
    return path


def _parse_solo_layout(bundle_dir: Path, name: str, value: object) -> SoloLayout:
    parent = f"layouts.{name}"
    table = _manifest_table(value, parent)
    layout = SoloLayout(
        table=_bundle_file(bundle_dir, table, "table", parent),
        flash_size=_manifest_str(table, "flash_size", parent),
        bootloader=_manifest_offset(table, "bootloader", parent),
        table_offset=_manifest_offset(table, "table_offset", parent),
        otadata=_manifest_offset(table, "otadata", parent),
        cancfg=_manifest_offset(table, "cancfg", parent),
        factory=_manifest_offset(table, "factory", parent),
        ota_0=_manifest_offset(table, "ota_0", parent),
    )
    # The firmware reads cancfg at this fixed offset; a bundle moving it is incompatible.
    if layout.cancfg != DEFAULT_CANCFG_OFFSET:
        raise BundleError(
            f"manifest.json {parent}.cancfg is 0x{layout.cancfg:X}; the SOLO firmware reads "
            f"cancfg at 0x{DEFAULT_CANCFG_OFFSET:X}"
        )
    return layout


def load_solo_bundle(bundle_dir: Path) -> SoloBundle:
    """Read and validate an unzipped SOLO release bundle's ``manifest.json``.

    The manifest must be format 1 for the esp32s3 with dio/80m flash, name existing
    bare files for the bootloader, updater and otadata, and give every layout an
    existing partition-table image, a flash size and hex offsets, with cancfg at
    ``DEFAULT_CANCFG_OFFSET``.

    Raises:
        BundleError: the manifest is missing, not JSON, or breaks any rule above.
    """
    bundle_dir = Path(bundle_dir)
    manifest_path = bundle_dir / SOLO_MANIFEST_NAME
    if not manifest_path.is_file():
        raise BundleError(
            f"No {SOLO_MANIFEST_NAME} in {bundle_dir}; is this an unzipped "
            f"{SOLO_BUNDLE_ASSET_PATTERN} bundle?"
        )
    try:
        raw: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
        raise BundleError(f"{manifest_path} is not valid JSON: {exc}") from exc
    manifest = _manifest_table(raw, "manifest")

    supported: dict[str, object] = {
        "format": SOLO_MANIFEST_FORMAT,
        "chip": NODE_CHIP,
        "flash_mode": SOLO_FLASH_MODE,
        "flash_freq": SOLO_FLASH_FREQ,
    }
    for key, expected in supported.items():
        value = _manifest_field(manifest, key, "")
        # type() check too: JSON true must not pass for format 1.
        if type(value) is not type(expected) or value != expected:
            raise BundleError(
                f"manifest.json {key!r} is {value!r}; this tool supports {expected!r}"
            )

    files = _manifest_table(_manifest_field(manifest, "files", ""), "files")
    bootloader, updater, otadata = (
        _bundle_file(bundle_dir, files, key, "files") for key in _SOLO_FILE_KEYS
    )
    layouts = _manifest_table(_manifest_field(manifest, "layouts", ""), "layouts")
    return SoloBundle(
        version=_manifest_str(manifest, "version", ""),
        bootloader=bootloader,
        updater=updater,
        otadata=otadata,
        layouts={
            name: _parse_solo_layout(bundle_dir, name, value) for name, value in layouts.items()
        },
    )


def bundle_profile_version(bundle_version: str) -> ProfileVersion:
    """The board-profile record version a bundle's bootloader and updater read.

    2 when ``bundle_version`` (manifest.json's ``version``) is at least
    ``PROFILE_V2_MIN_BUNDLE_VERSION``; 1 otherwise, including a version that does not
    parse, because v1 is the record every bundle reads.
    """
    from .board_profile import PROFILE_VERSION_V1

    return _release_profile_version(bundle_version) or PROFILE_VERSION_V1


def read_bundle_version(bundle_dir: Path) -> str | None:
    """manifest.json's ``version`` in an unzipped bundle, or ``None`` if it cannot be read.

    For display only: flash_solo still validates the whole bundle with load_solo_bundle.
    """
    try:
        raw: object = json.loads((Path(bundle_dir) / SOLO_MANIFEST_NAME).read_text("utf-8"))
    except (OSError, ValueError):  # missing or unreadable file, bad JSON or encoding
        return None
    version = raw.get("version") if isinstance(raw, dict) else None
    return version if isinstance(version, str) else None


def release_tag_profile_version(tag: str) -> ProfileVersion | None:
    """The record version release ``tag`` (``c-cpp-esp32-vX.Y.Z``) will take, if it parses.

    A prediction for display: flash_solo decides from the fetched manifest's version.
    """
    return _release_profile_version(tag.removeprefix(SOLO_BUNDLE_TAG_PREFIX))


def _release_profile_version(version: str) -> ProfileVersion | None:
    from .board_profile import PROFILE_VERSION_V1, PROFILE_VERSION_V2

    match = _BUNDLE_VERSION_PATTERN.match(version)
    if match is None:
        return None
    release = (int(match[1]), int(match[2]), int(match[3]))
    return PROFILE_VERSION_V2 if release >= PROFILE_V2_MIN_BUNDLE_VERSION else PROFILE_VERSION_V1


def otadata_selecting_ota0() -> bytes:
    """Return an 8 KB otadata image whose first entry selects ota_0; the rest is erased.

    A port of Airform-SOLO-ODU-Controller/scripts/ota_slot_upload.py: ota_seq 1,
    seq_label 0xFF, ota_state UNDEFINED and crc32(ota_seq, 0xFFFFFFFF).
    """
    ota_seq = struct.pack("<I", _OTA_SEQ_OTA_0)
    # bootloader_common_ota_select_crc() is esp_rom_crc32_le(UINT32_MAX, &ota_seq, 4). The
    # ROM function inverts on entry and exit as zlib does, so the same seed gives the same
    # value (IDF's otatool.py: binascii.crc32(seq, 0xFFFFFFFF)).
    crc = zlib.crc32(ota_seq, 0xFFFFFFFF) & 0xFFFFFFFF
    entry = ota_seq + b"\xff" * _OTA_SEQ_LABEL_SIZE + struct.pack("<II", _OTA_IMG_UNDEFINED, crc)
    return entry.ljust(OTADATA_SIZE, b"\xff")


def _checked_app_image(app: Path, slot_size: int) -> Path:
    app = Path(app)
    if not app.is_file():
        raise FileNotFoundError(f"Application file not found: {app}")
    with app.open("rb") as image:
        magic = image.read(len(_ESP_IMAGE_MAGIC))
    if magic != _ESP_IMAGE_MAGIC:
        raise FlasherError(f"{app} is not an ESP app image (first byte must be 0xE9)")
    size = app.stat().st_size
    if size > slot_size:
        raise FlasherError(
            f"{app} is {size} bytes (0x{size:X}); the ota_0 slot holds 0x{slot_size:X}"
        )
    return app


def _first_difference(expected: bytes, actual: bytes) -> int:
    for index, (want, got) in enumerate(zip(expected, actual, strict=False)):
        if want != got:
            return index
    return min(len(expected), len(actual))


def flash_solo(
    profile: BoardProfile,
    port: str,
    bundle_dir: Path,
    app: Path | None = None,
    migrate_stock: bool = False,
    manufacturer: str = DEFAULT_MANUFACTURER,
    baud: int = DEFAULT_BAUD_RATE,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
    serial: str | None = None,
    clear_serial: bool = False,
    runner: EsptoolRunner = _run_esptool,
    enter_download_mode: DownloadModeEntry = _enter_node_download_mode,
) -> None:
    """Flash a SOLO board from an unzipped release bundle, verify cancfg, then reset it.

    Steps, over the board's own USB port:

    1. Read the start of cancfg at 0x11000 for a unit serial record already on the
       board. An invalid record, or whatever a blank or stock board holds there, counts
       as no serial. A failed read is retried once; still failing, the flash stops here,
       before anything is erased, when neither ``serial`` nor ``clear_serial`` is given
       (a serial on the board would be lost unseen), and with either it logs a warning
       and goes on, since the record is replaced anyway.
    2. With ``migrate_stock``, or always for a layout in STOCK_MIGRATION_LAYOUTS
       (node-16MB), erase 0x10000..0x1FFFF (a stock Arduino app's leftovers).
    3. One ``write-flash --flash-mode dio --flash-freq 80m --flash-size <layout>`` of the
       bootloader, the layout's partition table, the blank otadata, the CAN updater at
       the layout's ``factory`` offset and the board's cancfg image (v2 block + profile
       record, 4 KB) at 0x11000. The record is v2 when the bundle reads it
       (bundle_profile_version), else the preset's v1 record, with a warning when that
       drops the preset's v2-only safe holds or I2C safe writes. The image also holds
       the unit serial record: the one for ``serial`` (this board's text), or with no
       ``serial`` (``None`` or ``""``) the valid one read in step 1, byte for byte. With
       ``clear_serial`` and no ``serial`` the record area stays erased (0xFF).
    4. Read cancfg back and compare it byte-for-byte.
    5. With ``app``, write it at ``ota_0`` plus an otadata image selecting ota_0;
       without it the board boots the CAN updater.

    Every step runs with ``--after no-reset``; a final ``chip-id`` call then reboots the
    board with ``--after watchdog-reset`` and its exit code is ignored. Everything is
    validated before the first esptool call; then a board running its firmware is moved to
    its ROM download port (_enter_node_download_mode), which every step uses. If a step
    from the first erase to the cancfg read-back fails while a serial already on the board
    was being kept, the log names that serial, so it can be written back with ``serial``.

    Raises:
        BundleError: the bundle is invalid or lacks the profile's layout.
        FileNotFoundError, FlasherError: ``app`` is missing, not an ESP image, or larger
            than the layout's ota_0 slot.
        InvalidNameError: ``manufacturer`` or ``serial`` violates its contract.
        SerialRefusedError: a ``serial`` together with ``clear_serial``.
        FlashFailedError: the board did not reach download mode, esptool failed, the
            start of cancfg could not be read and no ``serial`` or ``clear_serial``
            replaces the record, or the cancfg read-back differs.
    """
    from .board_profile import build_cancfg_image

    bundle = load_solo_bundle(bundle_dir)
    layout = bundle.layouts.get(profile.layout)
    if layout is None:
        raise BundleError(
            f"Bundle {bundle.version} has no {profile.layout!r} layout "
            f"(it has: {', '.join(bundle.layouts) or 'none'})"
        )
    if layout.flash_size != profile.flash_size:
        raise BundleError(
            f"Bundle layout {profile.layout!r} is {layout.flash_size}; "
            f"{profile.product} needs {profile.flash_size}"
        )
    app_path = _checked_app_image(app, profile.app_slot_size) if app is not None else None
    record_version = bundle_profile_version(bundle.version)
    record = profile.record_for(record_version)
    block = profile.config_block(manufacturer)
    cancfg = build_cancfg_image(block, record, record_version)
    validate_serial(serial or "")
    _refuse_serial_with_clear(serial, clear_serial)

    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    _log_node_serial_notes(serial, log)
    port = enter_download_mode(port, log)
    _log(f"Flashing {profile.product} ({profile.layout}, bundle {bundle.version}) on {port}")
    _log(f"Board-profile record v{record_version}")
    if record != profile.record:
        minimum = ".".join(str(part) for part in PROFILE_V2_MIN_BUNDLE_VERSION)
        _log(
            f"WARNING: bundle {bundle.version} predates c-cpp-esp32-v{minimum}, so "
            f"{profile.product} gets its v1 record without its early safe holds and I2C "
            f"safe writes; use bundle {minimum} or later for them"
        )
    # Before the first erase or write: both wipe a unit serial record already on the board.
    board_cancfg = _read_cancfg_head_to_keep_serial(
        port, baud, layout.cancfg, serial, log, runner, clear_serial
    )
    serial_record = _serial_record_to_write(
        _serial_record_in(board_cancfg), serial, log, clear_serial
    )
    if serial_record is not None:
        cancfg = build_cancfg_image(block, record, record_version, serial_record)
    with tempfile.TemporaryDirectory() as tmp:
        cancfg_path = Path(tmp) / "cancfg.bin"
        cancfg_path.write_bytes(cancfg)
        with _naming_a_kept_serial_on_failure(serial_record, serial, log):
            if migrate_stock or profile.always_migrates_stock:
                _log("Erasing the stock layout's leftovers")
                _run_node_esptool(
                    port,
                    baud,
                    [
                        "erase-region",
                        f"0x{STOCK_MIGRATION_ERASE_OFFSET:X}",
                        f"0x{STOCK_MIGRATION_ERASE_SIZE:X}",
                    ],
                    log,
                    runner=runner,
                    after="no-reset",
                )
            _log("Writing bootloader, partition table, otadata, CAN updater and cancfg")
            _run_node_esptool(
                port,
                baud,
                [
                    "write-flash",
                    "--flash-mode",
                    SOLO_FLASH_MODE,
                    "--flash-freq",
                    SOLO_FLASH_FREQ,
                    "--flash-size",
                    layout.flash_size,
                    f"0x{layout.bootloader:X}",
                    str(bundle.bootloader),
                    f"0x{layout.table_offset:X}",
                    str(layout.table),
                    f"0x{layout.otadata:X}",
                    str(bundle.otadata),
                    f"0x{layout.factory:X}",
                    str(bundle.updater),
                    f"0x{layout.cancfg:X}",
                    str(cancfg_path),
                ],
                log,
                progress,
                runner,
                after="no-reset",
            )
            readback = _read_node_flash(
                port,
                baud,
                layout.cancfg,
                len(cancfg),
                log,
                runner,
                after="no-reset",
            )
            if readback != cancfg:
                raise FlashFailedError(
                    f"cancfg read-back mismatch at 0x{layout.cancfg:X}: first difference at "
                    f"+0x{_first_difference(cancfg, readback):X} ({len(readback)} bytes read)"
                )
        _log("cancfg verified.")
        if app_path is not None:
            otadata_path = Path(tmp) / "otadata_ota0.bin"
            otadata_path.write_bytes(otadata_selecting_ota0())
            _log(f"Writing {app_path.name} @ ota_0 and otadata selecting ota_0")
            _run_node_esptool(
                port,
                baud,
                [
                    "write-flash",
                    f"0x{layout.ota_0:X}",
                    str(app_path),
                    f"0x{layout.otadata:X}",
                    str(otadata_path),
                ],
                log,
                progress,
                runner,
                after="no-reset",
            )
        _reboot_node_board(port, log, runner)
    _log("Done.")


def _run_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=False)


def _bundle_root(extract_dir: Path) -> Path:
    """Return the directory holding manifest.json: the zip's root or its one top folder."""
    if (extract_dir / SOLO_MANIFEST_NAME).is_file():
        return extract_dir
    nested = [d for d in extract_dir.iterdir() if (d / SOLO_MANIFEST_NAME).is_file()]
    if len(nested) != 1:
        raise BundleError(f"No {SOLO_MANIFEST_NAME} at the top of the bundle in {extract_dir}")
    return nested[0]


def fetch_solo_bundle(
    tag: str,
    dest: Path,
    log: LogCallback | None = None,
    run_gh: GhRunner = _run_gh,
) -> Path:
    """Download release ``tag``'s SOLO bundle with the GitHub CLI and unzip it under ``dest``.

    Runs ``gh release download -R XiaoKChen/Embedded-CAN-Bootloaders <tag> -p
    "esp32s3-can-updater-*.zip"`` into ``dest/download`` and extracts the one zip next
    to it. Returns the directory holding ``manifest.json``, ready for flash_solo.

    Raises:
        BundleError: gh is not installed, the release or asset does not exist (e.g. a
            tag not yet published), the download fails, or the zip is unusable.
    """
    dest = Path(dest)
    download_dir = dest / "download"
    download_dir.mkdir(parents=True, exist_ok=True)
    args = [
        "release",
        "download",
        "-R",
        SOLO_BUNDLE_REPO,
        tag,
        "-p",
        SOLO_BUNDLE_ASSET_PATTERN,
        "-D",
        str(download_dir),
    ]
    if log:
        log("gh " + " ".join(args))
    try:
        result = run_gh(args)
    except FileNotFoundError:
        raise BundleError(
            "The GitHub CLI (gh) is not on PATH. Install it and run `gh auth login`, or pass "
            "a local bundle directory."
        ) from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if "release not found" in detail.lower():
            raise BundleError(
                f"Release {tag!r} not found in {SOLO_BUNDLE_REPO}; it may not be published yet. "
                "Pass a local bundle directory instead."
            )
        raise BundleError(
            f"gh release download of {tag!r} failed (exit {result.returncode}): {detail}"
        )
    zips = sorted(download_dir.glob("*.zip"))
    if len(zips) != 1:
        raise BundleError(
            f"Expected one {SOLO_BUNDLE_ASSET_PATTERN} asset in release {tag!r}, got {len(zips)}"
        )
    extract_dir = dest / zips[0].stem
    try:
        with zipfile.ZipFile(zips[0]) as archive:
            # extractall drops absolute paths and ".." components, so nothing lands
            # outside extract_dir.
            archive.extractall(extract_dir)
    except zipfile.BadZipFile as exc:
        raise BundleError(f"{zips[0].name} is not a valid zip: {exc}") from exc
    if log:
        log(f"Unzipped {zips[0].name} to {extract_dir}")
    return _bundle_root(extract_dir)

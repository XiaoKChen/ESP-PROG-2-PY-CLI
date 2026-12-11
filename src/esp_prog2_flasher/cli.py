"""Command-line entry point: headless flash/detect flags, or the Textual TUI when run bare.

Parses arguments with argparse and drives flasher.py for the RA4M1 bootloader, application
and DFU config block, the PSoC 6 image, the ESP-Prog-2's own firmware, and the DFU config
block of an ESP32-S3 CAN node (--provision-node / --read-node-config, over the node's own
port), and a SOLO board's CAN bootloader bundle plus cancfg (--flash-solo, over the board's own
port). With no flags it launches the TUI in app.py.

Owns:        the flag set and the interactive/headless DFU-config resolution (names plus boot
             CAN ID pair); where --serial is allowed, its prompt and its off-scheme warning;
             the --flash-solo board keys (SOLO_BOARDS) and board prompt; the
             hidden ESPTOOL_SHIM_FLAG dispatch that lets a frozen build re-exec itself as esptool.
Not here:    the flashing engine and the SOLO bundle (flasher.py), the TUI (app.py),
             config-block encoding/decoding and the device/CAN-ID table (dfu_config.py), the
             SOLO presets (board_profile.py).
Invariants:  the node flags and --flash-solo never auto-detect a port — auto-detect finds the
             ESP-Prog-2, not the board — so --port is mandatory for them. A SOLO preset's CAN
             ID pair is fixed, so --boot-cmd-id/--boot-reply-id and --product are rejected
             with --flash-solo. --flash-probe without --port only takes the running bridge: when
             just 303A:1001 ports exist (ESP-Prog-2 in download mode or a SOLO board) it lists
             them and exits 2. --serial is written, and --clear-serial clears the record,
             only by --flash, --provision-node and --flash-solo, together with the config
             block, so each is rejected without one of them, with --read-node-config (which
             only reads), with a flag that runs instead of them
             (_RUN_INSTEAD_OF_A_CONFIG_WRITER), and when no device is selected; the two
             flags exclude each other. The three share one rule (_resolve_serial). Which of
             the three runs when several are given is decided in one place
             (_config_writer), for main() and for that refusal alike. The unit naming
             scheme only warns: an off-scheme serial is still written. A unit serial read
             off a board is printed in double quotes, so one reading "none" cannot pass for
             an absent one.
Errors:      invalid or conflicting arguments exit with code 2, as do --app-address
             without --flash-app, an empty --flash-app image, and an image or address outside the
             bootloader's app range; a failed flash, download, bundle
             fetch or node read logs the exception, prints to stderr and exits with code 1; --detect
             exits 2 only when no probe is found, otherwise 0; --read-node-config exits 0 for
             both a provisioned and an unprovisioned node.
Depends on:  flasher.py, dfu_config.py, and app.py (imported lazily, only for the TUI).
See also:    __main__.py, tests/test_cli.py, tests/test_dfu_config.py
"""

from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from pathlib import Path
from typing import Final, Literal

from . import __version__, flasher
from .board_profile import SOLO_PROFILES, describe_read_profile
from .dfu_config import (
    DEFAULT_BOOT_CMD_ID,
    DEFAULT_BOOT_REPLY_ID,
    DEFAULT_MANUFACTURER,
    DEVICE_CAN_IDS,
    DEVICE_NAMES,
    ESP32_SERIAL_SCHEME_EXAMPLE,
    LAST_ESP32_RELEASE_WITHOUT_SERIAL,
    LAST_RA4M1_RELEASE_WITHOUT_SERIAL,
    MAX_CAN_ID,
    MAX_SERIAL_LEN,
    NODE_USB_SERIAL_MAX_LEN,
    RA4M1_SERIAL_SCHEME_EXAMPLE,
    InvalidNameError,
    boot_ids_for_device,
    serial_follows_scheme,
    validate_serial,
)
from .flasher import TargetState

logger = logging.getLogger(__name__)

# --flash-solo board keys, each naming a SOLO_PROFILES preset.
SOLO_BOARDS: Final[dict[str, str]] = {
    "odu": "SOLO ODU Controller",
    "idu": "SOLO IDU Controller",
    "interaction": "SOLO IDU Interaction",
}
# What --flash-solo holds when given without a board: prompt for one. Not a str, so
# argparse neither type-converts nor choice-checks it.
_ASK_FOR_BOARD: Final = object()
DOWNLOAD_MODE_LABEL: Final[str] = "ESP32-S3 download mode — ESP-Prog-2 or a SOLO board"
# The commands that write a config block, and with it a unit serial, as argparse dests. Given
# together, the first one here is the one that runs.
ConfigWriter = Literal["flash_solo", "provision_node", "flash"]
_CONFIG_WRITERS: Final[tuple[ConfigWriter, ...]] = ("flash_solo", "provision_node", "flash")
# The args main() acts on before any config writer, in its order: each runs and returns, so a
# config writer given with it never runs. Some of them write too (an app, the PSoC 6, the
# probe), but never a config block or a serial.
_RUN_INSTEAD_OF_A_CONFIG_WRITER: Final[tuple[str, ...]] = (
    "list",
    "detect",
    "update_probe_fw",
    "flash_app",
    "flash_psoc6",
    "flash_probe",
)


def _can_id(text: str) -> int:
    """Parse a CLI CAN ID accepting hex (``0x700``) or decimal (``1792``)."""
    try:
        value = int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid CAN ID {text!r}: use hex like 0x700 or decimal"
        ) from None
    if not 0 <= value <= MAX_CAN_ID:
        raise argparse.ArgumentTypeError(f"CAN ID must be 0x000..0x{MAX_CAN_ID:03X}, got {text!r}")
    return value


def _flag(dest: str) -> str:
    """The command-line flag of an argparse dest: ``flash_solo`` -> ``--flash-solo``."""
    return f"--{dest.replace('_', '-')}"


def _config_writer(args: argparse.Namespace) -> ConfigWriter | None:
    """The config-writing command main() runs for ``args``, or ``None`` when none is given.

    The single place that orders them: main() dispatches on it and the --serial refusal
    names it, so the two cannot disagree.
    """
    # --flash-solo holds a board key or _ASK_FOR_BOARD when given; the other two are flags.
    return next(
        (name for name in _CONFIG_WRITERS if getattr(args, name) not in (None, False)), None
    )


def _serial_arg(text: str) -> str:
    """Return a --serial value or prompt answer after checking it (``""`` = none)."""
    try:
        validate_serial(text)
    except InvalidNameError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return text


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="esp-prog2-flasher",
        description="Flash the RA4M1 bootloader (and, once flashed, an application .bin) "
        "or the PSoC 6 (IDU Radar) full image, through an ESP-Prog-2 (CMSIS-DAP), or reflash "
        "the ESP-Prog-2's own firmware. With "
        "no options, launches the interactive TUI.",
    )
    p.add_argument("--version", action="version", version=f"esp-prog2-flasher {__version__}")
    p.add_argument(
        "--list", action="store_true", help="List connected probes and serial ports, then exit."
    )
    p.add_argument(
        "--detect", action="store_true", help="Detect probe + RA4M1 target, print status, exit."
    )
    p.add_argument(
        "--flash", action="store_true", help="Flash the RA4M1 bootloader headlessly, then exit."
    )
    p.add_argument(
        "--psoc6",
        action="store_true",
        help="With --detect: look for a PSoC 6 target (IDU Radar) instead of the RA4M1.",
    )
    p.add_argument(
        "--flash-psoc6",
        action="store_true",
        help="Flash the PSoC 6 (CY8C6245) main flash over SWD, then exit (default: bundled "
        "hex/psoc6_radar_full_image.hex; override with --hex).",
    )
    p.add_argument(
        "--flash-app",
        type=Path,
        default=None,
        metavar="BIN",
        help="Flash an application .bin to the RA4M1 target over SWD, then exit. Programs "
        "the application region only: the bootloader (C or Embassy) below "
        f"0x{flasher.APP_BASE_ADDRESS:X} is kept. Flash the bootloader with "
        "--flash first. At the default --app-address it also erases the "
        f"bootloader's metadata block at 0x{flasher.RA4M1_METADATA_ADDRESS:X} so the bootloader "
        "boots the new app; other addresses skip that erase (the image itself may still cover "
        "the block).",
    )
    p.add_argument(
        "--app-address",
        type=lambda text: int(text, 0),
        default=None,
        metavar="ADDR",
        help="Base address for --flash-app (hex like 0x4000 or decimal). Default: "
        f"0x{flasher.APP_BASE_ADDRESS:X} (the ArduinoCore-renesas UNO R4 Minima sketch "
        "load address, where the C and the Embassy bootloader both expect the app). Must be "
        f"at least 0x{flasher.APP_BASE_ADDRESS:X}, and the image must end by "
        f"0x{flasher.RA4M1_CODE_FLASH_END:X}. A board still running the first 32 KB Embassy "
        "bootloader needs 0x8000.",
    )
    p.add_argument(
        "--flash-probe",
        action="store_true",
        help="Flash the ESP-Prog-2's own firmware (esp-prog2.bin) via esptool, then exit. "
        "Put the board in download mode first (hold BOOT, tap RESET).",
    )
    p.add_argument(
        "--update-probe-fw",
        action="store_true",
        help="Download Espressif's OFFICIAL (JTAG) esp-prog2.bin for reference, saved as "
        "esp-prog2-official-jtag.bin (does NOT replace the bundled SWD build), then exit.",
    )
    p.add_argument(
        "--hex",
        type=Path,
        default=None,
        help=f"Path to the .hex for --flash (default: bundled hex/{flasher.HEX_NAME}, "
        f"Embedded-CAN-Bootloaders {flasher.BUNDLED_BOOTLOADER_TAG}) or "
        "--flash-psoc6 (default: bundled hex/psoc6_radar_full_image.hex).",
    )
    p.add_argument(
        "--probe-bin",
        type=Path,
        default=None,
        help="Path to the ESP-Prog-2 firmware (default: bundled firmware/esp-prog2.bin).",
    )
    p.add_argument(
        "--provision-node",
        action="store_true",
        help="Write the DFU config block (--product required; --manufacturer, --boot-cmd-id/"
        "--boot-reply-id as for --flash) to an ESP32-S3 CAN node's cancfg partition via "
        "esptool, verify it by read-back, then exit. --serial also writes this board's unit "
        "serial record and --clear-serial clears it; without either a serial already on the "
        "node is kept. Requires --port (the node's port).",
    )
    p.add_argument(
        "--read-node-config",
        action="store_true",
        help="Read and print the DFU config block, the board profile and the unit serial "
        "from an ESP32-S3 CAN node's cancfg partition, then exit. Requires --port (the node's "
        "port).",
    )
    p.add_argument(
        "--flash-solo",
        nargs="?",
        choices=tuple(SOLO_BOARDS),
        const=_ASK_FOR_BOARD,
        default=None,
        help="Flash a SOLO board (ESP32-S3) over its own USB port: the Embedded-CAN-Bootloaders "
        "bundle (bootloader, partition table, otadata, CAN updater) plus the board's cancfg "
        "(DFU config + board profile, and with --serial this board's unit serial; "
        "--clear-serial clears it, and without either a serial already on the board is "
        "kept), verified by read-back, then a separate "
        "watchdog-reset call. "
        + ", ".join(f"{board} = {product!r}" for board, product in SOLO_BOARDS.items())
        + "; omit the board to pick it interactively. Requires --port.",
    )
    p.add_argument(
        "--bundle",
        type=Path,
        default=None,
        metavar="DIR",
        help="With --flash-solo: an unzipped esp32s3-can-updater bundle directory (holding "
        "manifest.json). Default: fetch --bundle-tag.",
    )
    p.add_argument(
        "--bundle-tag",
        default=None,
        metavar="TAG",
        help="With --flash-solo: the Embedded-CAN-Bootloaders release to fetch the bundle from "
        f"with the GitHub CLI (default: {flasher.DEFAULT_SOLO_BUNDLE_TAG}).",
    )
    p.add_argument(
        "--app",
        type=Path,
        default=None,
        metavar="BIN",
        help="With --flash-solo: also write this app image to ota_0 and select it in otadata. "
        "Without it the board boots the CAN updater.",
    )
    p.add_argument(
        "--migrate-stock",
        action="store_true",
        help="With --flash-solo: first erase 0x10000..0x1FFFF, left over from a stock "
        "Arduino-ESP32 layout. The interaction preset (node-16MB) always does this.",
    )
    p.add_argument(
        "--port",
        default=None,
        help="Serial port for --flash-probe (default: auto-detect), or the board's port for "
        "--provision-node/--read-node-config/--flash-solo (required there, never "
        "auto-detected). A board running its firmware is restarted into ROM download mode "
        "with a 1200-baud touch and followed to its new port; a blank board needs BOOT held "
        "while plugging it in, then its download-mode port.",
    )
    p.add_argument(
        "--manufacturer",
        default=DEFAULT_MANUFACTURER,
        help="USB manufacturer name for the DFU config block (max 32 ASCII chars). "
        f"Default: {DEFAULT_MANUFACTURER!r}.",
    )
    p.add_argument(
        "--product",
        default=None,
        metavar="DEVICE",
        help="USB device name for the DFU config block. A KNOWN device — one of: "
        + ", ".join(DEVICE_NAMES)
        + " — has its bootloader CAN IDs fixed from the board table (--boot-cmd-id/"
        "--boot-reply-id are rejected). Any other value is a CUSTOM device whose CAN "
        "IDs you may set. Omit to keep the bootloader's compiled-in default "
        "(interactive runs prompt).",
    )
    p.add_argument(
        "--boot-cmd-id",
        type=_can_id,
        default=None,
        metavar="ID",
        help="Per-device bootloader CAN ID for host->boot frames (hex like 0x700 or decimal, "
        f"0x000..0x{MAX_CAN_ID:03X}). Must be paired with --boot-reply-id. "
        f"Omit both to keep the bootloader default 0x{DEFAULT_BOOT_CMD_ID:03X}.",
    )
    p.add_argument(
        "--boot-reply-id",
        type=_can_id,
        default=None,
        metavar="ID",
        help="Per-device bootloader CAN ID for boot->host frames (hex or decimal, "
        f"0x000..0x{MAX_CAN_ID:03X}). Must be paired with --boot-cmd-id. "
        f"Omit both to keep the bootloader default 0x{DEFAULT_BOOT_REPLY_ID:03X}.",
    )
    serial_choice = p.add_mutually_exclusive_group()
    serial_choice.add_argument(
        "--serial",
        type=_serial_arg,
        default=None,
        metavar="TEXT",
        help="With --flash and a device (--product), --provision-node or --flash-solo: this "
        f"board's serial text (max {MAX_SERIAL_LEN} printable ASCII chars, no comma, no space "
        f"at either end), e.g. {RA4M1_SERIAL_SCHEME_EXAMPLE} (RA4M1) or "
        f"{ESP32_SERIAL_SCHEME_EXAMPLE} "
        "(ESP32-S3); another form only warns. It is written as a separate unit serial record "
        "beside the DFU config block, which stays unchanged, and replaces a serial already on "
        "the board. Only a C RA4M1 bootloader newer than "
        f"{LAST_RA4M1_RELEASE_WITHOUT_SERIAL} or an ESP32 updater newer than "
        f"{LAST_ESP32_RELEASE_WITHOUT_SERIAL} reports it; older ones ignore it. An ESP32 "
        f"updater's USB serial number carries only its first {NODE_USB_SERIAL_MAX_LEN} "
        "characters. Omit it, or pass an empty one, to write no new serial: one already on "
        "the board is kept. Without --serial, --flash asks for it only when the device was "
        "picked at its interactive prompt, and --flash-solo only when the board was.",
    )
    serial_choice.add_argument(
        "--clear-serial",
        action="store_true",
        help="With --flash and a device (--product), --provision-node or --flash-solo: remove "
        "this board's unit serial, so it goes back to its default identity. The config block "
        "and board profile are written as without it, and the unit serial record is left "
        "erased and verified by the same read-back. Works whether the board holds a valid "
        "record, an invalid one or none, and a failed read of the old record does not stop it "
        "(except where --provision-node needs that read for a SOLO board profile). Not with "
        "--serial; nothing is asked.",
    )
    p.add_argument(
        "--freq",
        type=int,
        default=flasher.DEFAULT_FREQUENCY_HZ,
        help=f"SWD clock in Hz for target flashing (default: {flasher.DEFAULT_FREQUENCY_HZ}).",
    )
    p.add_argument(
        "--no-state",
        action="store_true",
        help="TUI only: do not load or save the remembered settings, recent runs and files.",
    )
    return p


def _exit_if_boot_ids_unpaired(boot_cmd_id: int | None, boot_reply_id: int | None) -> None:
    if (boot_cmd_id is None) != (boot_reply_id is None):
        print(
            "--boot-cmd-id and --boot-reply-id must be given together (or both omitted).",
            file=sys.stderr,
        )
        sys.exit(2)


def _exit_if_serial_misplaced(args: argparse.Namespace) -> None:
    """Exit 2 when a --serial or --clear-serial is given to a run that would not apply it."""
    if args.clear_serial:
        flag, not_applied = "--clear-serial", "would clear nothing"
    elif args.serial:
        flag, not_applied = "--serial", "would not be written"
    else:
        return
    if args.read_node_config:
        print(
            f"{flag} is not allowed with --read-node-config: it prints the unit serial on "
            "the board and writes nothing.",
            file=sys.stderr,
        )
        sys.exit(2)
    writer = _config_writer(args)
    if writer is None:
        print(
            f"{flag} only applies with --flash, --provision-node or --flash-solo.",
            file=sys.stderr,
        )
        sys.exit(2)
    run_instead = next(
        (name for name in _RUN_INSTEAD_OF_A_CONFIG_WRITER if getattr(args, name)), None
    )
    if run_instead is not None:
        print(
            f"{flag} {not_applied}: {_flag(run_instead)} runs instead of "
            f"{_flag(writer)} when both are given. Run {_flag(writer)} and {flag} without "
            f"{_flag(run_instead)}.",
            file=sys.stderr,
        )
        sys.exit(2)


def _resolve_serial(
    serial: str | None, product: str | None, ask: bool, example: str, clear: bool = False
) -> str | None:
    """Resolve the unit serial of a config write: prompt when ``ask``, then gate and warn.

    The one rule for --flash, --provision-node and --flash-solo; ``example`` is the
    standard-form serial the prompt and the warning show. A serial, or a ``clear``
    (--clear-serial, which is never asked and resolves to no new serial), with no device
    exits 2, because the record is only written together with the config block. A serial
    outside the unit naming scheme only warns: the scheme is never enforced.
    """
    if serial is None and ask and not clear:
        serial = _prompt_serial(example)
    if (serial or clear) and product is None:
        flag, done = ("--clear-serial", "cleared") if clear else ("--serial", "written")
        print(
            f"{flag} requires a device (--product): the serial is only {done} together "
            "with the config block, and no block is written without a device.",
            file=sys.stderr,
        )
        sys.exit(2)
    if not serial:
        return None
    if not serial_follows_scheme(serial):
        print(
            f"Warning: serial {serial!r} is not in the standard form (like "
            f"{example}); writing it as given.",
            file=sys.stderr,
        )
    return serial


def _prompt_serial(example: str) -> str:
    """Ask for the unit serial once; blank or end-of-input = none."""
    prompt = f"  Unit serial, e.g. {example} (blank = none; one already on the board is kept): "
    try:
        raw = input(prompt).strip()
    except EOFError:  # Ctrl+Z / Ctrl+D: no serial, like a blank answer.
        raw = ""
    try:
        return _serial_arg(raw)
    except argparse.ArgumentTypeError as exc:
        print(f"Invalid serial: {exc}", file=sys.stderr)
        sys.exit(2)


def _provision_node(args: argparse.Namespace) -> None:
    """Handle --provision-node: resolve the config like --flash, then write it to the node."""
    if args.product is None:
        print(
            "--provision-node requires --product (the device name the node reports).",
            file=sys.stderr,
        )
        sys.exit(2)
    _exit_if_boot_ids_unpaired(args.boot_cmd_id, args.boot_reply_id)
    manufacturer, product, boot_cmd_id, boot_reply_id = _resolve_dfu_config(
        args.manufacturer, args.product, args.boot_cmd_id, args.boot_reply_id
    )
    # A product is given, so _resolve_dfu_config always returns both names.
    assert manufacturer is not None and product is not None
    unit_serial = _resolve_serial(
        args.serial,
        product,
        ask=False,
        example=ESP32_SERIAL_SCHEME_EXAMPLE,
        clear=args.clear_serial,
    )
    try:
        flasher.provision_node(
            args.port,
            manufacturer,
            product,
            boot_cmd_id=boot_cmd_id,
            boot_reply_id=boot_reply_id,
            # A SOLO product rewrites the whole cancfg sector, so keep its board profile.
            profile=SOLO_PROFILES.get(product),
            serial=unit_serial,
            clear_serial=args.clear_serial,
            log=print,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Node provisioning failed")
        print(f"Node provisioning failed: {exc}", file=sys.stderr)
        sys.exit(1)


def _prompt_solo_board() -> str:
    """Ask which SOLO preset to flash; exits 2 when stdin is not a terminal."""
    if not sys.stdin.isatty():
        print(
            f"--flash-solo needs a board ({', '.join(SOLO_BOARDS)}) when not run interactively.",
            file=sys.stderr,
        )
        sys.exit(2)
    boards = tuple(SOLO_BOARDS)
    print("SOLO board:")
    for i, board in enumerate(boards, 1):
        print(f"    {i}) {SOLO_BOARDS[board]}")
    try:
        choice = input(f"  Select 1-{len(boards)}: ").strip()
    except EOFError:  # Windows reports NUL as a terminal, so isatty() alone is not enough.
        choice = ""
    if not choice.isdigit() or not 1 <= int(choice) <= len(boards):
        print(f"Invalid selection: {choice!r}", file=sys.stderr)
        sys.exit(2)
    return boards[int(choice) - 1]


def _flash_solo(args: argparse.Namespace) -> None:
    """Handle --flash-solo: resolve the preset and bundle, then flash the board."""
    board = _prompt_solo_board() if args.flash_solo is _ASK_FOR_BOARD else args.flash_solo
    product = SOLO_BOARDS[board]
    if args.product is not None:
        print(
            f"--product is not allowed with --flash-solo; the {board} preset is {product!r}.",
            file=sys.stderr,
        )
        sys.exit(2)
    if args.bundle is not None and args.bundle_tag is not None:
        print("Give --bundle or --bundle-tag, not both.", file=sys.stderr)
        sys.exit(2)
    # A preset is a KNOWN device, so this rejects any --boot-cmd-id/--boot-reply-id.
    manufacturer, _, _, _ = _resolve_dfu_config(
        args.manufacturer, product, args.boot_cmd_id, args.boot_reply_id
    )
    assert manufacturer is not None
    # Asked like --flash's: only when the board itself was picked at the prompt just above.
    unit_serial = _resolve_serial(
        args.serial,
        product,
        ask=args.flash_solo is _ASK_FOR_BOARD,
        example=ESP32_SERIAL_SCHEME_EXAMPLE,
        clear=args.clear_serial,
    )
    try:
        with tempfile.TemporaryDirectory() as tmp:
            bundle_dir = args.bundle or flasher.fetch_solo_bundle(
                args.bundle_tag or flasher.DEFAULT_SOLO_BUNDLE_TAG, Path(tmp), log=print
            )
            flasher.flash_solo(
                SOLO_PROFILES[product],
                args.port,
                bundle_dir,
                app=args.app,
                migrate_stock=args.migrate_stock,
                manufacturer=manufacturer,
                serial=unit_serial,
                clear_serial=args.clear_serial,
                log=print,
            )
    except Exception as exc:  # noqa: BLE001
        logger.exception("SOLO flash failed")
        print(f"SOLO flash failed: {exc}", file=sys.stderr)
        sys.exit(1)


def _read_node_config(port: str) -> None:
    """Handle --read-node-config: print the node's config block, board profile and unit serial."""
    try:
        node = flasher.read_node_config(port, log=print)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Node config read failed")
        print(f"Node config read failed: {exc}", file=sys.stderr)
        sys.exit(1)
    config = node.config
    if config is None:
        print(
            "Node config: unprovisioned/invalid (node uses defaults "
            f"0x{DEFAULT_BOOT_CMD_ID:03X}/0x{DEFAULT_BOOT_REPLY_ID:03X})"
        )
    else:
        print(f"Manufacturer: {config.manufacturer}")
        print(f"Product:      {config.product}")
        print(
            f"Boot CAN IDs: host->boot=0x{config.boot_cmd_id:03X} "
            f"boot->host=0x{config.boot_reply_id:03X}"
        )
    print(f"Board profile: {describe_read_profile(node.profile)}")
    # Device text goes in quotes: a serial reading "none" must not pass for an absent one.
    print("Unit serial: none" if node.serial is None else f'Unit serial: "{node.serial}"')


def _probe_port_or_exit() -> str:
    """Return the running bridge's port; exit 2 when only ambiguous (or no) ports exist."""
    probe_serial = flasher.find_probe_serial()
    if probe_serial:
        return probe_serial.device
    candidates = flasher.find_download_mode_candidates()
    if not candidates:
        print("No ESP-Prog-2 serial port found. Plug it in, or pass --port.", file=sys.stderr)
        sys.exit(2)
    print(
        "Refusing to guess the ESP-Prog-2 port: only ESP32-S3 download-mode ports were found, "
        "and a SOLO board looks the same:",
        file=sys.stderr,
    )
    for candidate in candidates:
        print(f"  {candidate.device}  {DOWNLOAD_MODE_LABEL}", file=sys.stderr)
    print("Pass --port <port> to choose the ESP-Prog-2.", file=sys.stderr)
    sys.exit(2)


def _resolve_dfu_config(
    manufacturer: str,
    product: str | None,
    boot_cmd_id: int | None,
    boot_reply_id: int | None,
) -> tuple[str | None, str | None, int | None, int | None]:
    """Resolve the DFU config (USB names + optional CAN ID pair) for a headless flash.

    Writing a config block is gated on the *device* (product): with a device
    selected the block carries ``manufacturer`` (default "Normal Corporation"),
    that device, and its boot CAN ID pair. A KNOWN device (in ``DEVICE_NAMES``)
    takes its pair from the frozen board table and rejects any explicit
    ``--boot-cmd-id``/``--boot-reply-id`` (its IDs are not editable). A CUSTOM name
    may carry a user-supplied pair (all-or-nothing; omitted → bootloader defaults).
    With no device given, an interactive stdin prompts for one; non-interactive
    writes no block (the bootloader keeps its compiled-in defaults).
    """
    if product is not None:
        known_ids = boot_ids_for_device(product)
        if known_ids is not None:
            if boot_cmd_id is not None or boot_reply_id is not None:
                print(
                    f"--boot-cmd-id/--boot-reply-id are not allowed for the known device "
                    f"{product!r}; its bootloader CAN IDs are fixed at "
                    f"0x{known_ids[0]:03X}/0x{known_ids[1]:03X}. Use a custom device name "
                    "to set your own.",
                    file=sys.stderr,
                )
                sys.exit(2)
            return manufacturer, product, known_ids[0], known_ids[1]
        return manufacturer, product, boot_cmd_id, boot_reply_id
    if boot_cmd_id is not None or boot_reply_id is not None:
        print(
            "--boot-cmd-id/--boot-reply-id require a device (--product); no config block "
            "is written without one.",
            file=sys.stderr,
        )
        sys.exit(2)
    if not sys.stdin.isatty():
        return None, None, None, None
    return _prompt_dfu_config(manufacturer)


def _prompt_dfu_config(
    default_mfr: str,
) -> tuple[str | None, str | None, int | None, int | None]:
    """Interactively pick a manufacturer, a device, and its CAN ID pair.

    A KNOWN device's CAN IDs come from the board table and are shown (not
    prompted); the trailing "Custom…" option prompts for a name and an editable
    CAN ID pair.
    """
    print("Custom USB names for DFU mode:")
    entered_mfr = input(f"  Manufacturer [{default_mfr}]: ").strip() or default_mfr
    print("  Device:")
    for i, name in enumerate(DEVICE_NAMES, 1):
        print(f"    {i}) {name}")
    custom_index = len(DEVICE_NAMES) + 1
    print(f"    {custom_index}) Custom…")
    choice = input(f"  Select 1-{custom_index} (blank = keep bootloader default): ").strip()
    if not choice:
        return None, None, None, None
    if not choice.isdigit() or not 1 <= int(choice) <= custom_index:
        print(f"Invalid selection: {choice!r}", file=sys.stderr)
        sys.exit(2)
    index = int(choice)
    if index == custom_index:
        name = input("  Custom device name: ").strip()
        if not name:
            print("Custom device name must not be empty.", file=sys.stderr)
            sys.exit(2)
        cmd_id, reply_id = _prompt_boot_ids()
        return entered_mfr, name, cmd_id, reply_id
    device = DEVICE_NAMES[index - 1]
    cmd_id, reply_id = DEVICE_CAN_IDS[device]
    print(
        f"  Bootloader CAN IDs (fixed for {device}): "
        f"host->boot=0x{cmd_id:03X} boot->host=0x{reply_id:03X}"
    )
    return entered_mfr, device, cmd_id, reply_id


def _prompt_boot_ids() -> tuple[int | None, int | None]:
    """Prompt for the boot CAN ID pair; blank both = keep bootloader defaults."""
    print(
        "  Bootloader CAN IDs (hex like 0x700 or decimal; blank = keep defaults "
        f"0x{DEFAULT_BOOT_CMD_ID:03X}/0x{DEFAULT_BOOT_REPLY_ID:03X}):"
    )
    cmd_raw = input("    host->boot ID: ").strip()
    reply_raw = input("    boot->host ID: ").strip()
    if not cmd_raw and not reply_raw:
        return None, None
    if not cmd_raw or not reply_raw:
        print("Both boot CAN IDs must be set together (or both left blank).", file=sys.stderr)
        sys.exit(2)
    try:
        return _can_id(cmd_raw), _can_id(reply_raw)
    except argparse.ArgumentTypeError as exc:
        print(f"Invalid CAN ID: {exc}", file=sys.stderr)
        sys.exit(2)


def main() -> None:
    # Hidden dispatch for frozen builds: flash_probe() re-execs this bundle with
    # this flag instead of "python -m esptool" (no such script exists when frozen).
    if len(sys.argv) > 1 and sys.argv[1] == flasher.ESPTOOL_SHIM_FLAG:
        import esptool

        esptool.main(sys.argv[2:])
        return

    args = _build_parser().parse_args()

    if args.app_address is not None and not args.flash_app:
        print("--app-address only applies with --flash-app.", file=sys.stderr)
        sys.exit(2)
    _exit_if_serial_misplaced(args)

    if args.list:
        probes = flasher.list_probes()
        if probes:
            for pr in probes:
                tag = " [ESP-Prog-2]" if pr.is_esp_prog else ""
                print(f"probe   {pr.unique_id}\t{pr.description}{tag}")
        else:
            print("probe   none connected")
        serial = flasher.find_probe_serial()
        candidates = flasher.find_download_mode_candidates()
        if serial:
            print(f"serial  {serial.device}\tpid 0x{serial.pid:04X} (ESP-Prog-2 bridge running)")
        for candidate in candidates:
            print(f"serial  {candidate.device}\tpid 0x{candidate.pid:04X} ({DOWNLOAD_MODE_LABEL})")
        if not serial and not candidates:
            print("serial  none connected")
        return

    if args.detect:
        detect = flasher.detect_psoc6 if args.psoc6 else flasher.detect
        result = detect(frequency=args.freq)
        print(result.detail)
        sys.exit(0 if result.state is not TargetState.NO_PROBE else 2)

    if args.update_probe_fw:
        try:
            dest = flasher.download_probe_firmware(args.probe_bin, log=print)
            print(f"Saved: {dest}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Probe firmware download failed")
            print(f"Download failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.flash_app:
        base_address = args.app_address
        if base_address is None:
            base_address = flasher.APP_BASE_ADDRESS
        try:
            flasher.flash_app(
                args.flash_app,
                frequency=args.freq,
                base_address=base_address,
                log=print,
            )
        except flasher.AppRangeError as exc:
            print(f"Application flash refused: {exc}", file=sys.stderr)
            sys.exit(2)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Application flash failed")
            print(f"Application flash failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.flash_psoc6:
        hex_path = args.hex or flasher.find_default_psoc6_hex()
        if hex_path is None:
            print("No firmware specified and no bundled PSoC 6 hex found.", file=sys.stderr)
            sys.exit(2)
        try:
            flasher.flash_psoc6(hex_path, frequency=args.freq, log=print)
        except Exception as exc:  # noqa: BLE001
            logger.exception("PSoC 6 flash failed")
            print(f"PSoC 6 flash failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.flash_probe:
        fw = args.probe_bin or flasher.find_probe_firmware()
        if fw is None:
            print("No esp-prog2.bin found. Run --update-probe-fw first.", file=sys.stderr)
            sys.exit(2)
        port = args.port or _probe_port_or_exit()
        try:
            flasher.flash_probe(fw, port=port, log=print)
        except Exception as exc:  # noqa: BLE001
            logger.exception("ESP-Prog-2 flash failed")
            print(f"ESP-Prog-2 flash failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    writer = _config_writer(args)
    if writer in ("flash_solo", "provision_node") or args.read_node_config:
        if not args.port:
            print(
                "--provision-node/--read-node-config/--flash-solo require --port (the board's "
                "serial port); it is not auto-detected because auto-detect finds the ESP-Prog-2, "
                "not the board.",
                file=sys.stderr,
            )
            sys.exit(2)
        if writer == "flash_solo":
            _flash_solo(args)
        elif writer == "provision_node":
            _provision_node(args)
        else:
            _read_node_config(args.port)
        return

    if writer == "flash":
        hex_path = args.hex or flasher.find_default_hex()
        if hex_path is None:
            print("No firmware specified and no bundled hex found.", file=sys.stderr)
            sys.exit(2)
        _exit_if_boot_ids_unpaired(args.boot_cmd_id, args.boot_reply_id)
        manufacturer, product, boot_cmd_id, boot_reply_id = _resolve_dfu_config(
            args.manufacturer, args.product, args.boot_cmd_id, args.boot_reply_id
        )
        # A device that was not given as --product was picked at the prompt just above.
        picked_at_prompt = args.product is None and product is not None
        unit_serial = _resolve_serial(
            args.serial,
            product,
            ask=picked_at_prompt,
            example=RA4M1_SERIAL_SCHEME_EXAMPLE,
            clear=args.clear_serial,
        )
        try:
            flasher.flash(
                hex_path,
                frequency=args.freq,
                log=print,
                manufacturer=manufacturer,
                product=product,
                boot_cmd_id=boot_cmd_id,
                boot_reply_id=boot_reply_id,
                serial=unit_serial,
                clear_serial=args.clear_serial,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Target flash failed")
            print(f"Flash failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    # Default: interactive TUI.
    from .app import run

    run(hex_path=args.hex, frequency=args.freq, no_state=args.no_state)


if __name__ == "__main__":
    main()

"""Encode and decode the DFU config block read by the RA4M1 bootloader and ESP32-S3 CAN nodes.

Builds the 80-byte v2 block (USB manufacturer/product names plus an optional per-device
bootloader CAN ID pair) that the bootloader reads at boot, and validates its inputs at the
boundary. flasher.py programs the result to CONFIG_ADDRESS (RA4M1) or a node's cancfg
partition; cli.py and app.py offer the names. parse_config_block decodes a block read back
from a device exactly as the firmware's dfu_config_parse/dfu_config_can_ids do.

It also encodes and decodes the 44-byte unit serial record: a per-board serial text (e.g.
A7-1000-IDU) kept apart from the block, SERIAL_RECORD_OFFSET bytes above the config base (the
RA4M1's CONFIG_ADDRESS, or the start of an ESP32-S3 board's cancfg partition), so the block
stays v2 and a reader that does not know the record just ignores it. build_config_image lays
out both for the RA4M1 data flash; with_serial_record places the record for either target.

Owns:        the block layout, CONFIG_ADDRESS, DEVICE_CAN_IDS (the single source of truth for
             known devices and their fixed CAN ID pairs; DEVICE_NAMES derives from its keys),
             the provisioning defaults (DEFAULT_MANUFACTURER); the unit serial record layout,
             its offset and what a cleared one holds (ERASED_SERIAL_RECORD), the RA4M1
             data-flash image that holds block and record, the rule a new serial must pass
             (validate_serial), the unit naming scheme it is checked against
             (serial_follows_scheme), the last RA4M1 bootloader and ESP32 updater
             releases that do not report the serial (LAST_RA4M1_RELEASE_WITHOUT_SERIAL,
             LAST_ESP32_RELEASE_WITHOUT_SERIAL), and how much of the serial an ESP32
             updater's USB serial number carries (NODE_USB_SERIAL_MAX_LEN).
Not here:    programming and read-back verification of the block (flasher.py); the bootloader's
             own default CAN IDs (it owns 0x79E/0x79F — they are only mirrored here for help
             text and the decoder's fallback); reading the block off a device (flasher.py);
             which flash paths write a serial, and keeping or clearing the one already on
             a board (flasher.py, cli.py); the ESP32 cancfg image the record shares with the
             board-profile record (board_profile.py).
Invariants:  FROZEN CONTRACT — the layout, magic, version, CRC, CONFIG_ADDRESS and field limits
             are shared byte-for-byte with the bootloader that reads this block. Do not change
             any of them without changing the bootloader too. The provisioning defaults and
             DATA_FLASH_ENABLE_ADDR are not part of the contract. The encoder writes v2 only;
             the decoder, like the firmware, also accepts a legacy v1 block (76 bytes, no CAN
             IDs, CRC over the first 72 bytes at 0x48). The unit serial record (layout, magic,
             version, CRC, offset) is frozen the same way and never changes the block: a serial
             adds bytes after it, and no serial leaves today's 80 bytes. The naming scheme
             is advice, never enforced. validate_serial is the one rule for a serial this
             tool writes; it is narrower than what parse_serial_record reads back (any
             printable ASCII), and neither is part of the frozen contract. Text decoded
             from a device is printable ASCII only, because it reaches terminals, the TUI
             and its saved state: a name byte outside 0x20..0x7E decodes to "?", and a
             serial holding one decodes to no serial.
Errors:      raises DfuConfigError or a subclass: InvalidNameError for a bad name or serial,
             InvalidCanIdError for an out-of-range or half-specified CAN ID pair,
             DfuConfigError itself from with_serial_record for bytes that do not fit the
             layout. parse_config_block and parse_serial_record never raise: an invalid
             block or record decodes to None, as does a record whose serial is not
             printable ASCII.
Depends on:  the standard library only.
See also:    tests/test_dfu_config.py, flasher.py

Block layout v2 (little-endian, 80 bytes, every unused/tail byte padded with 0xFF):

    0x00  u32       magic         = 0xDF0C0FDF
    0x04  u8        version       = 2
    0x05  u8        mfr_len       (0..32)
    0x06  u8        prod_len      (0..32)
    0x07  u8        reserved      = 0xFF
    0x08  char[32]  manufacturer  (ASCII; bytes past mfr_len = 0xFF)
    0x28  char[32]  product       (ASCII; bytes past prod_len = 0xFF)
    0x48  u16       boot_cmd_id   host→boot CAN ID (11-bit 0x000..0x7FF);
                                  0xFFFF = unset → bootloader default 0x79E
    0x4A  u16       boot_reply_id boot→host CAN ID (11-bit 0x000..0x7FF);
                                  0xFFFF = unset → bootloader default 0x79F
    0x4C  u32       crc32         = zlib.crc32 over the first 76 bytes (0x00..0x4B)

Unit serial record v1 (little-endian, 44 bytes, at config base + 0x100; RA4M1: 0x40101D00,
ESP32-S3: cancfg + 0x100):

    0x00  u32       magic         = 0xDF5E71A1
    0x04  u8        version       = 1
    0x05  u8        serial_len    (0..32; 0 = no serial)
    0x06  u16       reserved      = 0xFFFF (ignored on read)
    0x08  char[32]  serial        (ASCII; bytes past serial_len = 0xFF, not NUL-terminated)
    0x28  u32       crc32         = zlib.crc32 over the first 40 bytes (0x00..0x27)
"""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass
from typing import Final

# FROZEN CONTRACT — mirrored in the bootloader; never change without changing both.
CONFIG_ADDRESS: Final[int] = 0x40101C00  # RA4M1 data flash, last 1 KB block.
# R_FACI_LP->DFLCTL (R_FACI_LP_BASE 0x407EC000 + 0x90). Writing 1 enables reads of
# the 0x40100000 data-flash region; reads return garbage while it is 0. Not part of
# the frozen contract — a hardware quirk of the read-back path (see flasher.py).
DATA_FLASH_ENABLE_ADDR: Final[int] = 0x407EC090
CONFIG_MAGIC: Final[int] = 0xDF0C0FDF
CONFIG_VERSION: Final[int] = 2
# Legacy layout the firmware still accepts on read: no CAN-ID fields, CRC at 0x48.
CONFIG_VERSION_V1: Final[int] = 1
MAX_STRING_LEN: Final[int] = 32
BLOCK_SIZE: Final[int] = 80
_PAD_BYTE: Final[int] = 0xFF
_RESERVED_BYTE: Final[int] = 0xFF
# magic, version, mfr_len, prod_len, reserved.
_HEADER_FORMAT: Final[str] = "<IBBBB"
_HEADER_SIZE: Final[int] = struct.calcsize(_HEADER_FORMAT)  # 8
_MFR_OFFSET: Final[int] = _HEADER_SIZE  # 0x08
_PROD_OFFSET: Final[int] = _MFR_OFFSET + MAX_STRING_LEN  # 0x28
_CAN_IDS_OFFSET: Final[int] = _PROD_OFFSET + MAX_STRING_LEN  # 0x48
# CRC covers everything before the trailing u32 crc field.
_CRC_COVERAGE: Final[int] = BLOCK_SIZE - 4  # 76
_CRC_COVERAGE_V1: Final[int] = _CAN_IDS_OFFSET  # 72 — v1 has no CAN-ID fields
_MIN_ASCII: Final[int] = 0x20
_MAX_ASCII: Final[int] = 0x7E

# --- Per-device bootloader CAN ID pair (block offsets 0x48/0x4A) -------------
# Sentinel written when the provisioner leaves an ID unset; the bootloader then
# falls back to its compiled-in defaults below. 11-bit classic-CAN IDs only.
UNSET_CAN_ID: Final[int] = 0xFFFF
MAX_CAN_ID: Final[int] = 0x7FF  # 11-bit standard CAN identifier ceiling.
# Bootloader fallback IDs when an ID is unset or out of range — mirrored here for the
# CLI/TUI help text and parse_config_block; the *bootloader* owns these values.
DEFAULT_BOOT_CMD_ID: Final[int] = 0x79E  # host→boot
DEFAULT_BOOT_REPLY_ID: Final[int] = 0x79F  # boot→host

# --- Unit serial record (its own record, apart from the block) ----------------
# FROZEN CONTRACT — mirrored in the bootloader, like the block above.
# From the config base: the RA4M1's CONFIG_ADDRESS, or the start of an ESP32 cancfg partition.
SERIAL_RECORD_OFFSET: Final[int] = 0x100
SERIAL_RECORD_MAGIC: Final[int] = 0xDF5E71A1
SERIAL_RECORD_VERSION: Final[int] = 1
SERIAL_RECORD_SIZE: Final[int] = 44
# Not part of the contract. A cleared record: erased flash, which reads as no serial.
ERASED_SERIAL_RECORD: Final[bytes] = bytes([_PAD_BYTE]) * SERIAL_RECORD_SIZE
# The firmware's SERIAL_RECORD_STR_MAX: the record's own limit, apart from the names'.
MAX_SERIAL_LEN: Final[int] = 32
# magic, version, serial_len, reserved.
_SERIAL_HEADER_FORMAT: Final[str] = "<IBBH"
_SERIAL_HEADER_SIZE: Final[int] = struct.calcsize(_SERIAL_HEADER_FORMAT)  # 8
_SERIAL_RESERVED: Final[int] = 0xFFFF
_SERIAL_CRC_COVERAGE: Final[int] = SERIAL_RECORD_SIZE - 4  # 40
# Not part of the contract. The last Embedded-CAN-Bootloaders C RA4M1 and ESP32 releases that
# do not know the record; they and every other older reader ignore the serial.
LAST_RA4M1_RELEASE_WITHOUT_SERIAL: Final[str] = "c-cpp-ra4m1-v1.2.0"
LAST_ESP32_RELEASE_WITHOUT_SERIAL: Final[str] = "c-cpp-esp32-v1.4.0"
# Not part of the contract. An ESP32 updater that knows the record shows this many characters
# of the serial as its USB serial-number string; the record, and the updater's CAN report of
# it, carry all of MAX_SERIAL_LEN.
NODE_USB_SERIAL_MAX_LEN: Final[int] = 31
# The unit naming scheme: letter, digit, "-", three or more digits, "-", letter + "DU".
RA4M1_SERIAL_SCHEME_EXAMPLE: Final[str] = "A7-1000-IDU"
ESP32_SERIAL_SCHEME_EXAMPLE: Final[str] = "S3-001-IDU"
# Not part of the contract. The bootloader shows the serial as the USB serial-number string,
# and Windows ignores a USB serial number that contains a comma.
_SERIAL_FORBIDDEN_CHAR: Final[str] = ","
_SERIAL_SCHEME: Final[re.Pattern[str]] = re.compile(r"[A-Z][0-9]-[0-9]{3,}-[A-Z]DU")

# ---------------------------------------------------------------------------
# Provisioning defaults — the values the flasher OFFERS in its CLI/TUI. NOT part
# of the frozen block contract; safe to edit here without touching the bootloader
# (they are just what gets encoded into the block above). Every entry must satisfy
# _validate_name (printable ASCII, <= MAX_STRING_LEN) — guarded by a host test.
# ---------------------------------------------------------------------------
DEFAULT_MANUFACTURER: Final[str] = "Normal Corporation"

# Single source of truth for the KNOWN devices and their fixed bootloader CAN ID
# pairs. Mirrors airform-server-dev's BOARDS table: boot_cmd_id = board.rx
# (host->boot), boot_reply_id = board.tx (boot->host). ODU and IDU sit on separate
# buses, so both reuse the low IDs — each named device still maps to exactly one
# pair. A KNOWN device's pair is not user-editable (fixed here); a CUSTOM name has
# no entry and the provisioner supplies its own pair. Every key must satisfy
# _validate_name and every value must be a valid pair — guarded by host tests.
DEVICE_CAN_IDS: Final[dict[str, tuple[int, int]]] = {
    "ODU Controller": (0x05, 0x06),
    "ODU Superheat": (0x03, 0x04),
    "ODU Air Sensor": (0x01, 0x02),
    "ODU Power Board": (0x07, 0x08),
    "IDU Controller": (0x07, 0x08),
    "IDU Power Board": (0x09, 0x0A),
    "IDU Radar": (0x01, 0x02),
    "IDU Articulation": (0x05, 0x06),
    "IDU Air Sensor": (0x03, 0x04),
    "SOLO ODU Controller": (0x03, 0x04),
    "SOLO IDU Controller": (0x05, 0x06),
    "SOLO IDU Interaction": (0x07, 0x08),
}
# Derived, never stored separately: the ordered device list is just these keys.
DEVICE_NAMES: Final[tuple[str, ...]] = tuple(DEVICE_CAN_IDS)


class DfuConfigError(Exception):
    """Base error for this module — callers catch this, not Exception."""


class InvalidNameError(DfuConfigError):
    """Raised when a manufacturer/product name or a serial fails validation at the boundary."""


class InvalidCanIdError(DfuConfigError):
    """Raised when a boot CAN ID is out of range or the pair is half-specified."""


@dataclass(frozen=True, slots=True)
class DfuConfig:
    """A decoded, CRC-valid config block as the firmware applies it.

    ``manufacturer`` and ``product`` are for display: a stored byte outside printable
    ASCII (0x20..0x7E) reads as ``?``, so they are not always the bytes on the device.
    ``boot_cmd_id``/``boot_reply_id`` are the IDs the device will actually use:
    each falls back to its default (0x79E/0x79F) independently when the stored
    field is unset or not an 11-bit ID, and both are defaults for a v1 block.
    """

    manufacturer: str
    product: str
    boot_cmd_id: int
    boot_reply_id: int


def boot_ids_for_device(name: str) -> tuple[int, int] | None:
    """Return the fixed ``(boot_cmd_id, boot_reply_id)`` for a KNOWN device.

    A device is KNOWN when it appears in ``DEVICE_CAN_IDS`` (equivalently
    ``DEVICE_NAMES``); its pair is fixed and not user-editable. Any other name is
    a CUSTOM device and returns ``None`` — the caller then supplies its own pair.
    """
    return DEVICE_CAN_IDS.get(name)


def _validate_name(field: str, value: str, max_len: int = MAX_STRING_LEN) -> bytes:
    """Return the ASCII bytes of ``value`` after checking it against the contract.

    Raises:
        InvalidNameError: if the name exceeds ``max_len`` or contains a
            byte outside printable ASCII (0x20..0x7E).
    """
    if len(value) > max_len:
        raise InvalidNameError(f"{field} must be at most {max_len} characters, got {len(value)}")
    for char in value:
        code = ord(char)
        if code < _MIN_ASCII or code > _MAX_ASCII:
            raise InvalidNameError(
                f"{field} must be printable ASCII (0x20..0x7E); found U+{code:04X} ({char!r})"
            )
    return value.encode("ascii")


def _pad(data: bytes, size: int = MAX_STRING_LEN) -> bytes:
    return data + bytes([_PAD_BYTE]) * (size - len(data))


def _validate_can_id(field: str, value: int) -> int:
    """Return ``value`` after checking it is an 11-bit CAN identifier.

    Raises:
        InvalidCanIdError: if ``value`` is not an int (bools are rejected) or
            lies outside 0x000..0x7FF.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidCanIdError(f"{field} must be an integer, got {value!r}")
    if not 0 <= value <= MAX_CAN_ID:
        raise InvalidCanIdError(
            f"{field} must be an 11-bit CAN ID (0x000..0x{MAX_CAN_ID:03X}), got 0x{value:X}"
        )
    return value


def _resolve_can_id_pair(boot_cmd_id: int | None, boot_reply_id: int | None) -> tuple[int, int]:
    """Resolve the CAN ID pair to the two u16 words written into the block.

    Rule: the pair is all-or-nothing. Both ``None`` → both words are
    ``UNSET_CAN_ID`` (bootloader keeps its defaults). Supplying exactly one is an
    error — a half-configured device would silently use one custom ID and one
    default, which is never what the provisioner meant.

    Raises:
        InvalidCanIdError: if exactly one of the pair is given, or either ID is
            out of range.
    """
    if (boot_cmd_id is None) != (boot_reply_id is None):
        raise InvalidCanIdError(
            "boot_cmd_id and boot_reply_id must be set together (or both omitted)."
        )
    if boot_cmd_id is None or boot_reply_id is None:
        return UNSET_CAN_ID, UNSET_CAN_ID
    return (
        _validate_can_id("boot_cmd_id", boot_cmd_id),
        _validate_can_id("boot_reply_id", boot_reply_id),
    )


def build_config_block(
    manufacturer: str,
    product: str,
    boot_cmd_id: int | None = None,
    boot_reply_id: int | None = None,
) -> bytes:
    """Encode the 80-byte v2 DFU config block.

    Carries the USB ``manufacturer``/``product`` names plus an optional per-device
    bootloader CAN ID pair. Both names (printable ASCII, ≤ 32 chars) and both IDs
    (11-bit, all-or-nothing) are validated before any bytes are produced, so bad
    input fails loudly instead of writing a corrupt block. Leaving the pair unset
    writes ``UNSET_CAN_ID`` (0xFFFF) so the bootloader falls back to 0x79E/0x79F.

    Raises:
        InvalidNameError: if either name violates the contract.
        InvalidCanIdError: if the ID pair is half-specified or out of range.
    """
    mfr = _validate_name("manufacturer", manufacturer)
    prod = _validate_name("product", product)
    cmd_id, reply_id = _resolve_can_id_pair(boot_cmd_id, boot_reply_id)

    header = struct.pack(
        _HEADER_FORMAT,
        CONFIG_MAGIC,
        CONFIG_VERSION,
        len(mfr),
        len(prod),
        _RESERVED_BYTE,
    )
    body = header + _pad(mfr) + _pad(prod) + struct.pack("<HH", cmd_id, reply_id)
    assert len(body) == _CRC_COVERAGE  # noqa: S101 — guards the frozen layout.

    crc = zlib.crc32(body) & 0xFFFFFFFF
    block = body + struct.pack("<I", crc)
    assert len(block) == BLOCK_SIZE  # noqa: S101 — guards the frozen layout.
    return block


def _effective_can_id(stored: int, default: int) -> int:
    return stored if stored <= MAX_CAN_ID else default


def _display_text(name: bytes) -> str:
    """``name`` as printable ASCII, with ``?`` for every byte outside 0x20..0x7E."""
    return "".join(chr(byte) if _MIN_ASCII <= byte <= _MAX_ASCII else "?" for byte in name)


def parse_config_block(data: bytes) -> DfuConfig | None:
    """Decode a config block read from a device, or ``None`` if it is invalid.

    Mirrors the firmware's ``dfu_config_parse``/``dfu_config_can_ids``: the block
    is valid only when the magic matches, the version is 1 or 2, both name
    lengths are <= 32 and that version's CRC32 matches. ``None`` means
    unprovisioned (e.g. erased 0xFF flash) or corrupt, and the device then uses
    its defaults (0x79E/0x79F, empty name). Bytes past ``BLOCK_SIZE`` are ignored.

    The names come back for display only: every byte outside printable ASCII
    (0x20..0x7E) is replaced with ``?``, so a control character on a device never
    reaches a terminal, the TUI or its saved state. Nothing writes them back.
    """
    if len(data) < BLOCK_SIZE:
        return None
    magic, version, mfr_len, prod_len, _reserved = struct.unpack_from(_HEADER_FORMAT, data)
    if magic != CONFIG_MAGIC:
        return None
    if version == CONFIG_VERSION:
        crc_coverage = _CRC_COVERAGE
    elif version == CONFIG_VERSION_V1:
        crc_coverage = _CRC_COVERAGE_V1
    else:
        return None
    if mfr_len > MAX_STRING_LEN or prod_len > MAX_STRING_LEN:
        return None
    (stored_crc,) = struct.unpack_from("<I", data, crc_coverage)
    if zlib.crc32(data[:crc_coverage]) & 0xFFFFFFFF != stored_crc:
        return None

    cmd_id, reply_id = DEFAULT_BOOT_CMD_ID, DEFAULT_BOOT_REPLY_ID
    if version == CONFIG_VERSION:
        stored_cmd, stored_reply = struct.unpack_from("<HH", data, _CAN_IDS_OFFSET)
        cmd_id = _effective_can_id(stored_cmd, DEFAULT_BOOT_CMD_ID)
        reply_id = _effective_can_id(stored_reply, DEFAULT_BOOT_REPLY_ID)
    # The firmware does not re-check the name bytes once the CRC authenticates them;
    # replace any unprintable byte rather than reject a block the device accepts.
    return DfuConfig(
        manufacturer=_display_text(data[_MFR_OFFSET : _MFR_OFFSET + mfr_len]),
        product=_display_text(data[_PROD_OFFSET : _PROD_OFFSET + prod_len]),
        boot_cmd_id=cmd_id,
        boot_reply_id=reply_id,
    )


def _validate_serial(serial: str) -> bytes:
    """Return the ASCII bytes of ``serial`` after checking it; see ``validate_serial``."""
    text = _validate_name("serial", serial, MAX_SERIAL_LEN)
    if serial != serial.strip(" "):
        raise InvalidNameError("serial must not start or end with a space")
    if _SERIAL_FORBIDDEN_CHAR in serial:
        raise InvalidNameError(
            "serial must not contain a comma: the bootloader shows it as the USB serial "
            "number, and Windows ignores a USB serial number that has one"
        )
    return text


def validate_serial(serial: str) -> None:
    """Check a serial text this tool is asked to write: the one rule every entry point uses.

    Free text, up to ``MAX_SERIAL_LEN`` printable ASCII characters. An empty serial
    passes: it is the caller's "no serial" case.

    Raises:
        InvalidNameError: if the serial exceeds ``MAX_SERIAL_LEN``, contains a byte
            outside printable ASCII (0x20..0x7E), starts or ends with a space (so text
            of spaces only is refused too) or contains a comma.
    """
    _validate_serial(serial)


def serial_follows_scheme(serial: str) -> bool:
    """Whether ``serial`` follows the unit naming scheme, e.g. ``A7-000-IDU``.

    One uppercase letter, one digit, ``-``, three or more digits, ``-``, one
    uppercase letter followed by ``DU``. Advice only: any valid serial is written.
    """
    return _SERIAL_SCHEME.fullmatch(serial) is not None


def build_serial_record(serial: str) -> bytes:
    """Encode the 44-byte unit serial record for a non-empty ``serial``.

    Raises:
        InvalidNameError: if the serial is empty (no serial means no record, which is
            the caller's case) or breaks the ``validate_serial`` rule.
    """
    text = _validate_serial(serial)
    if not text:
        raise InvalidNameError("serial must not be empty: write no record for no serial")
    header = struct.pack(
        _SERIAL_HEADER_FORMAT,
        SERIAL_RECORD_MAGIC,
        SERIAL_RECORD_VERSION,
        len(text),
        _SERIAL_RESERVED,
    )
    body = header + _pad(text, MAX_SERIAL_LEN)
    assert len(body) == _SERIAL_CRC_COVERAGE  # noqa: S101 — guards the frozen layout.

    record = body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
    assert len(record) == SERIAL_RECORD_SIZE  # noqa: S101 — guards the frozen layout.
    return record


def parse_serial_record(data: bytes) -> str | None:
    """Decode a unit serial record read from a device, or ``None`` when it holds no serial.

    The record is valid only when the magic matches, the version is 1, the serial
    length is <= 32, the CRC32 matches and every serial byte is printable ASCII
    (0x20..0x7E). ``None`` means no record (e.g. erased flash), a corrupt one, or a
    valid one with serial_len 0. Bytes past ``SERIAL_RECORD_SIZE`` are ignored.

    The spaces and comma that ``validate_serial`` refuses still decode: this reads
    what is on a board, it does not judge what may be written.
    """
    if len(data) < SERIAL_RECORD_SIZE:
        return None
    magic, version, serial_len, _reserved = struct.unpack_from(_SERIAL_HEADER_FORMAT, data)
    if magic != SERIAL_RECORD_MAGIC or version != SERIAL_RECORD_VERSION:
        return None
    if serial_len > MAX_SERIAL_LEN:
        return None
    (stored_crc,) = struct.unpack_from("<I", data, _SERIAL_CRC_COVERAGE)
    if zlib.crc32(data[:_SERIAL_CRC_COVERAGE]) & 0xFFFFFFFF != stored_crc:
        return None
    if serial_len == 0:
        return None
    serial = data[_SERIAL_HEADER_SIZE : _SERIAL_HEADER_SIZE + serial_len]
    # Unlike the names, reject rather than replace: the encoder never emits such a byte, and
    # this text reaches logs and terminals, where a control character must not.
    if any(byte < _MIN_ASCII or byte > _MAX_ASCII for byte in serial):
        return None
    return serial.decode("ascii")


def build_config_image(
    manufacturer: str,
    product: str,
    boot_cmd_id: int | None = None,
    boot_reply_id: int | None = None,
    serial: str | None = None,
) -> bytes:
    """The bytes written at the RA4M1 config base: the v2 block, plus the serial record.

    Without a serial (``None`` or ``""``) this is the 80-byte block alone, exactly as
    ``build_config_block`` returns it. With one, the block is followed by 0xFF up to
    ``SERIAL_RECORD_OFFSET`` and then the unit serial record (300 bytes in all).

    The image replaces the whole data-flash erase block it is written to, so an image
    without a record erases a serial already there: a caller that must keep one reads
    its record first and lays it out with ``with_serial_record`` (flasher.flash does).

    Raises:
        InvalidNameError: if a name or the serial violates the contract.
        InvalidCanIdError: if the ID pair is half-specified or out of range.
    """
    block = build_config_block(manufacturer, product, boot_cmd_id, boot_reply_id)
    if not serial:
        return block
    return with_serial_record(block, build_serial_record(serial))


def with_serial_record(below_record: bytes, record: bytes) -> bytes:
    """Lay ``record`` out at ``SERIAL_RECORD_OFFSET``: ``below_record``, 0xFF, then the record.

    ``below_record`` is what sits below the record: the 80-byte config block, on an ESP32
    cancfg image followed by the board-profile record. ``record`` is a 44-byte unit serial
    record, as built by ``build_serial_record`` or read off a board; only its size is
    checked, so one this tool would not write is laid out as it is.

    Raises:
        DfuConfigError: if ``below_record`` is longer than ``SERIAL_RECORD_OFFSET`` (it
            would push the record off its offset) or ``record`` is not
            ``SERIAL_RECORD_SIZE`` bytes.
    """
    if len(below_record) > SERIAL_RECORD_OFFSET:
        raise DfuConfigError(
            f"the bytes below the unit serial record must fit in {SERIAL_RECORD_OFFSET}, "
            f"got {len(below_record)}"
        )
    if len(record) != SERIAL_RECORD_SIZE:
        raise DfuConfigError(
            f"a unit serial record is {SERIAL_RECORD_SIZE} bytes, got {len(record)}"
        )
    gap = bytes([_PAD_BYTE]) * (SERIAL_RECORD_OFFSET - len(below_record))
    return below_record + gap + record

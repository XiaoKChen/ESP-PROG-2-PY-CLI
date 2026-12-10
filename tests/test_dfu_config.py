"""Tests for dfu_config — golden vectors, layout invariants, validation, and decoding.

Checks build_config_block against hand-computed golden vectors and an independent re-encoding,
plus the name and CAN ID validation rules and the frozen device-to-CAN-ID table; round-trips
blocks through parse_config_block; does the same for the unit serial record and the RA4M1
data-flash image that holds block and record; and checks how flasher.py finds a node's cancfg
partition in a synthetic ESP-IDF partition table.

Covers:       the 80-byte block layout and CRC, name and CAN ID validation errors, unset-ID
              encoding, the DEVICE_CAN_IDS / DEVICE_NAMES / boot_ids_for_device contract,
              parse_config_block (round-trips, v1 acceptance, bad magic/version/length/CRC,
              erased flash, per-ID fallback for out-of-range IDs, a control or non-ASCII
              name byte under a valid CRC decoding to "?"), the 44-byte unit serial
              record (a golden vector pinned as literal bytes, the firmware's own, layout,
              round-trips up to a 32-character serial, the serial rule: too long, not
              printable ASCII, a space at either end, spaces only, a comma; an empty serial
              refused, parse_serial_record returning None for erased or all-zero bytes, bad
              magic/version/length/CRC, serial_len 0, a short read and a control or non-ASCII
              byte under a valid CRC, while still reading a comma or an outer space),
              build_config_image and with_serial_record (block, 0xFF gap, record at 0x100; the
              unchanged 80-byte block without a serial; with_serial_record refusing bytes
              below the record that run past 0x100 and a record that is not 44 bytes),
              serial_follows_scheme, the RA4M1
              and ESP32 example serials (valid and in the scheme), and
              flasher.parse_partition_table / cancfg_offset_from_table.
Not covered:  programming the block to hardware, the RA4M1 data-flash read-back, and the
              esptool reads/writes of a node's flash (flasher.py).
See also:     src/esp_prog2_flasher/dfu_config.py, src/esp_prog2_flasher/flasher.py
"""

from __future__ import annotations

import struct
import zlib

import pytest

from esp_prog2_flasher.dfu_config import (
    BLOCK_SIZE,
    CONFIG_MAGIC,
    CONFIG_VERSION,
    DEFAULT_BOOT_CMD_ID,
    DEFAULT_BOOT_REPLY_ID,
    DEFAULT_MANUFACTURER,
    DEVICE_CAN_IDS,
    DEVICE_NAMES,
    ESP32_SERIAL_SCHEME_EXAMPLE,
    MAX_CAN_ID,
    MAX_SERIAL_LEN,
    MAX_STRING_LEN,
    RA4M1_SERIAL_SCHEME_EXAMPLE,
    SERIAL_RECORD_MAGIC,
    SERIAL_RECORD_OFFSET,
    SERIAL_RECORD_SIZE,
    SERIAL_RECORD_VERSION,
    UNSET_CAN_ID,
    DfuConfig,
    DfuConfigError,
    InvalidCanIdError,
    InvalidNameError,
    boot_ids_for_device,
    build_config_block,
    build_config_image,
    build_serial_record,
    parse_config_block,
    parse_serial_record,
    serial_follows_scheme,
    validate_serial,
    with_serial_record,
)
from esp_prog2_flasher.flasher import (
    DEFAULT_CANCFG_OFFSET,
    PARTITION_TABLE_SIZE,
    FlasherError,
    PartitionEntry,
    cancfg_offset_from_table,
    parse_partition_table,
)


def _expected_block(
    manufacturer: bytes,
    product: bytes,
    boot_cmd_id: int = UNSET_CAN_ID,
    boot_reply_id: int = UNSET_CAN_ID,
) -> bytes:
    """Rebuild the expected 80-byte v2 block independently of the module."""
    body = struct.pack("<IBBBB", 0xDF0C0FDF, 2, len(manufacturer), len(product), 0xFF)
    body += manufacturer + b"\xff" * (32 - len(manufacturer))
    body += product + b"\xff" * (32 - len(product))
    body += struct.pack("<HH", boot_cmd_id, boot_reply_id)
    assert len(body) == 76
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return body + struct.pack("<I", crc)


def test_golden_vector_with_ids() -> None:
    # Hand-computed golden vector (CRC 0x529C5DBF over the first 76 bytes).
    expected = bytes.fromhex(
        "df0f0cdf020408ff"
        + ("41636d65" + "ff" * 28)  # "Acme" + pad
        + ("5769646765742d31" + "ff" * 24)  # "Widget-1" + pad
        + "00070107"  # boot_cmd_id=0x0700, boot_reply_id=0x0701 (LE u16 each)
        + "bf5d9c52"  # crc32 little-endian
    )
    assert len(expected) == BLOCK_SIZE
    assert build_config_block("Acme", "Widget-1", 0x700, 0x701) == expected


def test_golden_vector_ids_unset() -> None:
    # Hand-computed golden vector (CRC 0x0E17CF3B over the first 76 bytes).
    expected = bytes.fromhex(
        "df0f0cdf020408ff"
        + ("41636d65" + "ff" * 28)  # "Acme" + pad
        + ("5769646765742d31" + "ff" * 24)  # "Widget-1" + pad
        + "ffffffff"  # boot_cmd_id=0xFFFF, boot_reply_id=0xFFFF (unset)
        + "3bcf170e"  # crc32 little-endian
    )
    assert len(expected) == BLOCK_SIZE
    # Omitting the IDs must produce the unset (0xFFFF/0xFFFF) block.
    assert build_config_block("Acme", "Widget-1") == expected


def test_empty_names_produce_valid_block() -> None:
    block = build_config_block("", "")
    assert block == _expected_block(b"", b"")
    assert block[5] == 0  # mfr_len
    assert block[6] == 0  # prod_len


def test_matches_independent_encoding() -> None:
    block = build_config_block("Normal Lab", "RA4M1 DFU", 0x123, 0x456)
    assert block == _expected_block(b"Normal Lab", b"RA4M1 DFU", 0x123, 0x456)


def test_layout_invariants() -> None:
    block = build_config_block("Acme", "Widget-1", 0x700, 0x701)
    assert len(block) == BLOCK_SIZE == 80
    magic, version = struct.unpack_from("<IB", block, 0)
    assert magic == CONFIG_MAGIC
    assert version == CONFIG_VERSION == 2
    assert block[7] == 0xFF  # reserved
    cmd_id, reply_id = struct.unpack_from("<HH", block, 0x48)
    assert (cmd_id, reply_id) == (0x700, 0x701)
    # CRC field matches a fresh CRC over the leading 76 bytes.
    stored_crc = struct.unpack_from("<I", block, 0x4C)[0]
    assert stored_crc == (zlib.crc32(block[:76]) & 0xFFFFFFFF)


def test_max_length_names_are_accepted() -> None:
    name = "A" * MAX_STRING_LEN
    block = build_config_block(name, name)
    assert block[5] == MAX_STRING_LEN
    assert block[6] == MAX_STRING_LEN
    assert block == _expected_block(name.encode(), name.encode())


def test_boundary_can_ids_are_accepted() -> None:
    block = build_config_block("ok", "ok", 0x000, MAX_CAN_ID)
    cmd_id, reply_id = struct.unpack_from("<HH", block, 0x48)
    assert (cmd_id, reply_id) == (0x000, MAX_CAN_ID)


@pytest.mark.parametrize("field", ["manufacturer", "product"])
def test_rejects_too_long_name(field: str) -> None:
    long_name = "x" * (MAX_STRING_LEN + 1)
    args = {"manufacturer": "ok", "product": "ok", field: long_name}
    with pytest.raises(InvalidNameError, match=field):
        build_config_block(args["manufacturer"], args["product"])


@pytest.mark.parametrize("bad", ["café", "tab\tname", "new\nline", "nul\x00", "ctrl\x7f"])
def test_rejects_non_ascii_or_nonprintable(bad: str) -> None:
    with pytest.raises(InvalidNameError):
        build_config_block(bad, "ok")
    with pytest.raises(InvalidNameError):
        build_config_block("ok", bad)


@pytest.mark.parametrize("bad_id", [MAX_CAN_ID + 1, 0x800, 0x1000, -1])
def test_rejects_out_of_range_can_id(bad_id: int) -> None:
    with pytest.raises(InvalidCanIdError):
        build_config_block("ok", "ok", bad_id, 0x100)
    with pytest.raises(InvalidCanIdError):
        build_config_block("ok", "ok", 0x100, bad_id)


def test_rejects_half_specified_pair() -> None:
    with pytest.raises(InvalidCanIdError, match="together"):
        build_config_block("ok", "ok", 0x100, None)
    with pytest.raises(InvalidCanIdError, match="together"):
        build_config_block("ok", "ok", None, 0x100)


def test_rejects_bool_can_id() -> None:
    with pytest.raises(InvalidCanIdError):
        build_config_block("ok", "ok", True, 0x100)  # type: ignore[arg-type]


def test_default_manufacturer_encodes() -> None:
    build_config_block(DEFAULT_MANUFACTURER, DEVICE_NAMES[0])  # must not raise


def test_device_names_are_unique_and_encode() -> None:
    assert len(DEVICE_NAMES) == len(set(DEVICE_NAMES)), "device names must be unique"
    for name in DEVICE_NAMES:
        block = build_config_block(DEFAULT_MANUFACTURER, name)
        assert len(block) == BLOCK_SIZE


# The frozen board->CAN-ID table (boot_cmd_id = board.rx, boot_reply_id = board.tx).
_FROZEN_DEVICE_CAN_IDS = {
    "ODU Air Sensor": (0x01, 0x02),
    "ODU Superheat": (0x03, 0x04),
    "ODU Controller": (0x05, 0x06),
    "ODU Power Board": (0x07, 0x08),
    "IDU Radar": (0x01, 0x02),
    "IDU Air Sensor": (0x03, 0x04),
    "IDU Articulation": (0x05, 0x06),
    "IDU Controller": (0x07, 0x08),
    "IDU Power Board": (0x09, 0x0A),
    "SOLO ODU Controller": (0x03, 0x04),
    "SOLO IDU Controller": (0x05, 0x06),
    "SOLO IDU Interaction": (0x07, 0x08),
}


def test_device_names_match_can_id_keys() -> None:
    # DEVICE_NAMES is derived from DEVICE_CAN_IDS — every name has exactly one pair.
    assert set(DEVICE_NAMES) == set(DEVICE_CAN_IDS)
    assert tuple(DEVICE_CAN_IDS) == DEVICE_NAMES


def test_device_can_ids_match_frozen_table() -> None:
    assert DEVICE_CAN_IDS == _FROZEN_DEVICE_CAN_IDS


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("IDU Controller", (0x07, 0x08)),
        ("IDU Power Board", (0x09, 0x0A)),
        ("ODU Air Sensor", (0x01, 0x02)),
        ("ODU Power Board", (0x07, 0x08)),
    ],
)
def test_boot_ids_for_known_device(name: str, expected: tuple[int, int]) -> None:
    assert boot_ids_for_device(name) == expected


@pytest.mark.parametrize("name", ["Custom Gadget", "unknown", "", "ODU controller"])
def test_boot_ids_for_custom_device_is_none(name: str) -> None:
    assert boot_ids_for_device(name) is None


def test_known_device_ids_round_trip_in_block() -> None:
    cmd_id, reply_id = DEVICE_CAN_IDS["IDU Power Board"]
    block = build_config_block(DEFAULT_MANUFACTURER, "IDU Power Board", cmd_id, reply_id)
    assert len(block) == BLOCK_SIZE
    got_cmd, got_reply = struct.unpack_from("<HH", block, 0x48)
    assert (got_cmd, got_reply) == (cmd_id, reply_id) == (0x09, 0x0A)


def test_every_device_pair_round_trips() -> None:
    for name, (cmd_id, reply_id) in DEVICE_CAN_IDS.items():
        block = build_config_block(DEFAULT_MANUFACTURER, name, cmd_id, reply_id)
        assert struct.unpack_from("<HH", block, 0x48) == (cmd_id, reply_id)


# --- parse_config_block ------------------------------------------------------


def _reseal(body: bytes) -> bytes:
    """Append a correct CRC32 so a crafted body fails only on the field under test."""
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def _v2_body(version: int = 2, mfr_len: int = 4, prod_len: int = 8) -> bytes:
    """A 76-byte v2 body with arbitrary header fields, CAN IDs 0x700/0x711."""
    body = struct.pack("<IBBBB", 0xDF0C0FDF, version, mfr_len, prod_len, 0xFF)
    body += b"Acme" + b"\xff" * 28 + b"Widget-1" + b"\xff" * 24
    return body + struct.pack("<HH", 0x700, 0x711)


def _flip_byte(data: bytes, index: int) -> bytes:
    return data[:index] + bytes([data[index] ^ 0x01]) + data[index + 1 :]


_GOOD_BLOCK = build_config_block("Acme", "Widget-1", 0x700, 0x711)


@pytest.mark.parametrize(("name", "ids"), list(DEVICE_CAN_IDS.items()))
def test_known_device_block_round_trips(name: str, ids: tuple[int, int]) -> None:
    block = build_config_block(DEFAULT_MANUFACTURER, name, *ids)
    assert parse_config_block(block) == DfuConfig(DEFAULT_MANUFACTURER, name, *ids)


@pytest.mark.parametrize(
    ("manufacturer", "product", "cmd_id", "reply_id"),
    [
        ("Acme", "Widget-1", 0x700, 0x711),
        ("", "", 0x000, MAX_CAN_ID),
        ("M" * MAX_STRING_LEN, "P" * MAX_STRING_LEN, 0x123, 0x456),
    ],
)
def test_custom_block_round_trips(
    manufacturer: str, product: str, cmd_id: int, reply_id: int
) -> None:
    block = build_config_block(manufacturer, product, cmd_id, reply_id)
    assert parse_config_block(block) == DfuConfig(manufacturer, product, cmd_id, reply_id)


def test_unset_ids_decode_to_firmware_defaults() -> None:
    block = build_config_block("Acme", "Widget-1")
    assert parse_config_block(block) == DfuConfig(
        "Acme", "Widget-1", DEFAULT_BOOT_CMD_ID, DEFAULT_BOOT_REPLY_ID
    )


def test_bytes_past_the_block_are_ignored() -> None:
    expected = DfuConfig("Acme", "Widget-1", 0x700, 0x711)
    assert parse_config_block(_GOOD_BLOCK + b"\xff" * 16) == expected


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"\xff" * BLOCK_SIZE, id="erased-flash"),
        pytest.param(b"\x00" * BLOCK_SIZE, id="all-zero"),
        pytest.param(_flip_byte(_GOOD_BLOCK, 0), id="bad-magic"),
        pytest.param(_flip_byte(_GOOD_BLOCK, BLOCK_SIZE - 1), id="bad-crc"),
        pytest.param(_flip_byte(_GOOD_BLOCK, 0x10), id="corrupt-name"),
        pytest.param(_flip_byte(_GOOD_BLOCK, 0x48), id="corrupt-can-id"),
        pytest.param(_reseal(_v2_body(version=0)), id="version-0"),
        pytest.param(_reseal(_v2_body(version=3)), id="version-3"),
        pytest.param(_reseal(_v2_body(version=0xFF)), id="version-ff"),
        pytest.param(_reseal(_v2_body(mfr_len=MAX_STRING_LEN + 1)), id="mfr-len-33"),
        pytest.param(_reseal(_v2_body(prod_len=MAX_STRING_LEN + 1)), id="prod-len-33"),
        pytest.param(_GOOD_BLOCK[:-1], id="short-read"),
        pytest.param(b"", id="empty"),
    ],
)
def test_invalid_block_decodes_to_none(data: bytes) -> None:
    assert parse_config_block(data) is None


@pytest.mark.parametrize(
    ("cmd_id", "reply_id", "expected"),
    [
        (0x800, 0x123, (DEFAULT_BOOT_CMD_ID, 0x123)),
        (0x123, 0xFFFF, (0x123, DEFAULT_BOOT_REPLY_ID)),
        (0xFFFF, 0x7FF, (DEFAULT_BOOT_CMD_ID, 0x7FF)),
        (0x8000, 0x0800, (DEFAULT_BOOT_CMD_ID, DEFAULT_BOOT_REPLY_ID)),
    ],
)
def test_out_of_range_id_falls_back_per_id(
    cmd_id: int, reply_id: int, expected: tuple[int, int]
) -> None:
    # Mirrors dfu_config_can_ids: each ID falls back to its default independently,
    # while the names of the CRC-valid block are still used.
    body = _v2_body()[:0x48] + struct.pack("<HH", cmd_id, reply_id)
    config = parse_config_block(_reseal(body))
    assert config is not None
    assert (config.boot_cmd_id, config.boot_reply_id) == expected
    assert (config.manufacturer, config.product) == ("Acme", "Widget-1")


def test_v1_block_keeps_names_and_uses_default_ids() -> None:
    # The firmware still accepts the legacy v1 block (CRC over 72 bytes, stored at 0x48).
    v1 = _reseal(_v2_body(version=1)[:0x48]) + b"\xff" * 4
    assert len(v1) == BLOCK_SIZE
    assert parse_config_block(v1) == DfuConfig(
        "Acme", "Widget-1", DEFAULT_BOOT_CMD_ID, DEFAULT_BOOT_REPLY_ID
    )


@pytest.mark.parametrize(
    "byte", [0x1B, 0x0D, 0x0A, 0x07, 0x00, 0x7F, 0x80, 0xFF], ids=lambda byte: f"0x{byte:02X}"
)
def test_a_name_byte_outside_printable_ascii_decodes_to_a_question_mark(byte: int) -> None:
    # The firmware accepts any name bytes under a valid CRC, and the names are printed:
    # an escape, a line break or a bell must never reach the terminal or the saved state.
    body = struct.pack("<IBBBB", 0xDF0C0FDF, 2, 4, 8, 0xFF)
    body += bytes([0x41, byte, 0x6D, 0x65]) + b"\xff" * 28
    body += b"Widget" + bytes([byte, byte]) + b"\xff" * 24
    body += struct.pack("<HH", 0x700, 0x711)
    assert parse_config_block(_reseal(body)) == DfuConfig("A?me", "Widget??", 0x700, 0x711)


def test_printable_name_bytes_decode_unchanged() -> None:
    printable = bytes(range(0x20, 0x7F))
    for start in range(0, len(printable), MAX_STRING_LEN):
        name = printable[start : start + MAX_STRING_LEN].decode("ascii")
        config = parse_config_block(build_config_block(name, name))
        assert config is not None and (config.manufacturer, config.product) == (name, name)


# --- unit serial record ---------------------------------------------------------


def _expected_record(
    serial: bytes, magic: int = 0xDF5E71A1, version: int = 1, serial_len: int | None = None
) -> bytes:
    """Rebuild a 44-byte unit serial record independently of the module."""
    length = len(serial) if serial_len is None else serial_len
    body = struct.pack("<IBBH", magic, version, length, 0xFFFF)
    body += serial + b"\xff" * (32 - len(serial))
    assert len(body) == 40
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def test_serial_record_golden_vector() -> None:
    # Every byte is a literal, the CRC included: the same 44 bytes as k_golden_record in the
    # bootloader's tests/test_serial_record.c, so neither side can drift without failing.
    expected = bytes.fromhex(
        "a1715edf"  # magic 0xDF5E71A1, little-endian
        + "01"  # version
        + "0a"  # serial_len 10
        + "ffff"  # reserved
        + ("41372d3030302d494455" + "ff" * 22)  # "A7-000-IDU" + pad
        + "31b31fe1"  # crc32 0xE11FB331, little-endian
    )
    assert len(expected) == SERIAL_RECORD_SIZE == 44
    assert build_serial_record("A7-000-IDU") == expected
    assert parse_serial_record(expected) == "A7-000-IDU"
    assert _expected_record(b"A7-000-IDU") == expected  # the helper the other tests use


def test_serial_record_layout_invariants() -> None:
    record = build_serial_record("A7-1000-IDU")
    magic, version, serial_len, reserved = struct.unpack_from("<IBBH", record, 0)
    assert magic == SERIAL_RECORD_MAGIC == 0xDF5E71A1
    assert version == SERIAL_RECORD_VERSION == 1
    assert serial_len == len("A7-1000-IDU")
    assert reserved == 0xFFFF
    assert record[0x08:0x28] == b"A7-1000-IDU" + b"\xff" * 21  # padded, not NUL-terminated
    assert struct.unpack_from("<I", record, 0x28)[0] == zlib.crc32(record[:0x28])


@pytest.mark.parametrize(
    "serial",
    ["A7-000-IDU", "A7-1000-IDU", "A7-999999-ODU", "rig 7", "x", "S" * MAX_SERIAL_LEN],
)
def test_serial_record_round_trips(serial: str) -> None:
    record = build_serial_record(serial)
    assert record == _expected_record(serial.encode())
    assert parse_serial_record(record) == serial


def test_bytes_past_the_serial_record_are_ignored() -> None:
    assert parse_serial_record(build_serial_record("A7-000-IDU") + b"\xff" * 16) == "A7-000-IDU"


def test_reserved_bytes_of_a_serial_record_are_ignored_on_read() -> None:
    record = build_serial_record("A7-000-IDU")
    body = record[:6] + b"\x00\x00" + record[8:0x28]
    assert parse_serial_record(_reseal(body)) == "A7-000-IDU"


_GOOD_RECORD = build_serial_record("A7-000-IDU")


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"\xff" * SERIAL_RECORD_SIZE, id="erased-flash"),
        pytest.param(b"\x00" * SERIAL_RECORD_SIZE, id="all-zero"),
        pytest.param(_expected_record(b"A7-000-IDU", magic=0xDF5E71A0), id="bad-magic"),
        pytest.param(_expected_record(b"A7-000-IDU", magic=CONFIG_MAGIC), id="config-block-magic"),
        pytest.param(_expected_record(b"A7-000-IDU", version=0), id="version-0"),
        pytest.param(_expected_record(b"A7-000-IDU", version=2), id="version-2"),
        pytest.param(
            _expected_record(b"A7-000-IDU", serial_len=MAX_SERIAL_LEN + 1), id="serial-len-33"
        ),
        pytest.param(_flip_byte(_GOOD_RECORD, SERIAL_RECORD_SIZE - 1), id="bad-crc"),
        pytest.param(_flip_byte(_GOOD_RECORD, 0x08), id="corrupt-serial"),
        pytest.param(_expected_record(b""), id="serial-len-0"),
        pytest.param(_GOOD_RECORD[:-1], id="short-read"),
        pytest.param(b"", id="empty"),
    ],
)
def test_invalid_or_empty_serial_record_decodes_to_none(data: bytes) -> None:
    assert parse_serial_record(data) is None


@pytest.mark.parametrize(
    "byte",
    [0x1B, 0x0D, 0x0A, 0x00, 0x7F, 0x80],
    ids=["esc", "cr", "lf", "nul", "del", "non-ascii"],
)
@pytest.mark.parametrize("index", [0, 5, 9], ids=["first", "middle", "last"])
def test_a_serial_record_with_a_nonprintable_byte_decodes_to_none(byte: int, index: int) -> None:
    # The CRC is valid, so only the byte itself can be what refuses the record: this text
    # reaches logs and terminals.
    serial = bytearray(b"A7-000-IDU")
    serial[index] = byte
    assert parse_serial_record(_expected_record(bytes(serial))) is None


@pytest.mark.parametrize("serial", [" A7-000-IDU", "A7-000-IDU ", "A7,000-IDU", " ", "~"])
def test_a_printable_serial_record_decodes_even_when_it_could_not_be_written(serial: str) -> None:
    # The parser reads what is on a board; only validate_serial judges what may be written.
    assert parse_serial_record(_expected_record(serial.encode())) == serial


def test_serial_record_rejects_an_empty_serial() -> None:
    # No serial means no record: that is the caller's case, not an encoding.
    with pytest.raises(InvalidNameError, match="serial"):
        build_serial_record("")


def test_the_serial_limit_is_the_records_own_and_matches_the_firmware() -> None:
    assert MAX_SERIAL_LEN == 32  # SERIAL_RECORD_STR_MAX in the bootloader's serial_record.h


def test_rejects_too_long_serial() -> None:
    long_serial = "x" * (MAX_SERIAL_LEN + 1)
    with pytest.raises(InvalidNameError, match="serial"):
        build_serial_record(long_serial)
    with pytest.raises(InvalidNameError, match="serial"):
        validate_serial(long_serial)
    with pytest.raises(InvalidNameError, match="serial"):
        build_config_image("ok", "ok", serial=long_serial)


@pytest.mark.parametrize("bad", ["A7-000-IDÜ", "tab\tserial", "new\nline", "nul\x00", "ctrl\x7f"])
def test_rejects_non_ascii_or_nonprintable_serial(bad: str) -> None:
    with pytest.raises(InvalidNameError, match="serial"):
        build_serial_record(bad)
    with pytest.raises(InvalidNameError, match="serial"):
        validate_serial(bad)
    with pytest.raises(InvalidNameError, match="serial"):
        build_config_image("ok", "ok", serial=bad)


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (" A7-000-IDU", "must not start or end with a space"),
        ("A7-000-IDU ", "must not start or end with a space"),
        (" ", "must not start or end with a space"),
        ("    ", "must not start or end with a space"),
        ("A7,000-IDU", "must not contain a comma"),
        (",", "must not contain a comma"),
    ],
    ids=["leading-space", "trailing-space", "one-space", "spaces-only", "comma", "comma-only"],
)
def test_rejects_a_serial_with_an_outer_space_or_a_comma(bad: str, reason: str) -> None:
    # One rule for every entry point: the checker, the record and the image all refuse it.
    with pytest.raises(InvalidNameError, match=f"serial {reason}"):
        validate_serial(bad)
    with pytest.raises(InvalidNameError, match=f"serial {reason}"):
        build_serial_record(bad)
    with pytest.raises(InvalidNameError, match=f"serial {reason}"):
        build_config_image("ok", "ok", serial=bad)


@pytest.mark.parametrize("serial", ["", "rig 7", "A7-000-IDU", "S" * MAX_SERIAL_LEN])
def test_validate_serial_accepts_free_text_and_blank(serial: str) -> None:
    validate_serial(serial)  # must not raise


def test_config_image_is_the_block_a_gap_and_the_record_at_0x100() -> None:
    image = build_config_image("Acme", "Widget-1", 0x700, 0x701, "A7-000-IDU")
    assert SERIAL_RECORD_OFFSET == 0x100
    assert len(image) == 0x100 + 44 == 300
    assert image[:BLOCK_SIZE] == _expected_block(b"Acme", b"Widget-1", 0x700, 0x701)
    assert image[BLOCK_SIZE:0x100] == b"\xff" * (0x100 - BLOCK_SIZE)
    assert image[0x100:] == _expected_record(b"A7-000-IDU")
    # Each half still decodes on its own, as the firmware reads them.
    assert parse_config_block(image) == DfuConfig("Acme", "Widget-1", 0x700, 0x701)
    assert parse_serial_record(image[SERIAL_RECORD_OFFSET:]) == "A7-000-IDU"


def test_with_serial_record_lays_a_record_out_as_read_checking_only_its_size() -> None:
    block = build_config_block("Acme", "Widget-1", 0x700, 0x701)
    # A record this tool would not write (a comma, reserved bytes of zero) is kept as it is.
    record = _reseal(struct.pack("<IBBH", 0xDF5E71A1, 1, 6, 0) + b"rig, 7" + b"\xff" * 26)
    image = with_serial_record(block, record)
    assert image == block + b"\xff" * (0x100 - BLOCK_SIZE) + record
    assert parse_serial_record(image[SERIAL_RECORD_OFFSET:]) == "rig, 7"
    assert build_config_image("Acme", "Widget-1", 0x700, 0x701, "A7-000-IDU") == (
        with_serial_record(block, build_serial_record("A7-000-IDU"))
    )


def test_with_serial_record_refuses_bytes_that_run_past_the_record_offset() -> None:
    record = build_serial_record("A7-000-IDU")
    at_the_offset = b"\xff" * SERIAL_RECORD_OFFSET
    assert with_serial_record(at_the_offset, record) == at_the_offset + record  # no gap left
    with pytest.raises(DfuConfigError, match="must fit in 256, got 257"):
        with_serial_record(at_the_offset + b"\xff", record)


@pytest.mark.parametrize("size", [0, SERIAL_RECORD_SIZE - 1, SERIAL_RECORD_SIZE + 1])
def test_with_serial_record_refuses_a_record_of_the_wrong_size(size: int) -> None:
    block = build_config_block("Acme", "Widget-1")
    with pytest.raises(DfuConfigError, match=f"record is 44 bytes, got {size}"):
        with_serial_record(block, b"\xff" * size)


@pytest.mark.parametrize("serial", [None, ""])
def test_config_image_without_a_serial_is_the_unchanged_80_byte_block(serial: str | None) -> None:
    image = build_config_image("Acme", "Widget-1", 0x700, 0x701, serial)
    assert image == build_config_block("Acme", "Widget-1", 0x700, 0x701)
    assert image == _expected_block(b"Acme", b"Widget-1", 0x700, 0x701)
    assert len(image) == BLOCK_SIZE == 80


def test_config_image_validates_names_and_ids_like_the_block() -> None:
    with pytest.raises(InvalidNameError, match="product"):
        build_config_image("ok", "x" * (MAX_STRING_LEN + 1), serial="A7-000-IDU")
    with pytest.raises(InvalidCanIdError, match="together"):
        build_config_image("ok", "ok", 0x100, None, "A7-000-IDU")


@pytest.mark.parametrize(
    "serial", ["A7-000-IDU", "A7-1000-IDU", "A7-999999-ODU", "S3-001-IDU", "Z0-12345-XDU"]
)
def test_serial_in_the_unit_naming_scheme(serial: str) -> None:
    assert serial_follows_scheme(serial)


@pytest.mark.parametrize("example", [RA4M1_SERIAL_SCHEME_EXAMPLE, ESP32_SERIAL_SCHEME_EXAMPLE])
def test_the_example_serials_are_valid_and_in_the_scheme(example: str) -> None:
    validate_serial(example)
    assert serial_follows_scheme(example)


@pytest.mark.parametrize(
    "serial",
    [
        "",
        "a7-000-IDU",  # lowercase model letter
        "A7-00-IDU",  # two digits
        "AA-000-IDU",  # no model digit
        "A77-000-IDU",  # two model digits
        "A7-000-IDX",  # does not end in DU
        "A7-000-iDU",  # lowercase unit letter
        "A7-000-DU",  # no unit letter
        "A7_000_IDU",  # wrong separator
        "A7-00a-IDU",  # letter among the digits
        " A7-000-IDU",
        "A7-000-IDU ",
        "A7-000-IDU\n",
        "A7-٠٠٠-IDU",  # non-ASCII digits
    ],
)
def test_serial_outside_the_unit_naming_scheme(serial: str) -> None:
    assert not serial_follows_scheme(serial)


# --- flasher partition-table parsing (node cancfg lookup) ---------------------

PartitionRow = tuple[str, int, int, int, int]  # name, type, subtype, offset, size


def _entry(name: str, ptype: int, subtype: int, offset: int, size: int) -> bytes:
    raw_name = name.encode().ljust(16, b"\x00")
    return struct.pack("<2sBBII16sI", b"\xaa\x50", ptype, subtype, offset, size, raw_name, 0)


_MD5_ENTRY = b"\xeb\xeb" + b"\xff" * 14 + bytes(range(16))

# Mirrors node_updater/partitions.csv.
_NODE_ROWS: list[PartitionRow] = [
    ("nvs", 0x01, 0x02, 0x9000, 0x5000),
    ("otadata", 0x01, 0x00, 0xE000, 0x2000),
    ("phy_init", 0x01, 0x01, 0x10000, 0x1000),
    ("cancfg", 0x01, 0x40, 0x11000, 0x1000),
    ("bootcnt", 0x01, 0x42, 0x12000, 0x1000),
    ("factory", 0x00, 0x00, 0x20000, 0x60000),
    ("ota_0", 0x00, 0x10, 0x80000, 0x1C0000),
    ("ota_1", 0x00, 0x11, 0x240000, 0x1C0000),
]
_NVS_ROW: PartitionRow = ("nvs", 0x01, 0x02, 0x9000, 0x5000)


def _table(rows: list[PartitionRow], md5: bool = True) -> bytes:
    raw = b"".join(_entry(*row) for row in rows) + (_MD5_ENTRY if md5 else b"")
    return raw.ljust(PARTITION_TABLE_SIZE, b"\xff")


@pytest.mark.parametrize("md5", [True, False])
def test_parses_node_partition_table(md5: bool) -> None:
    entries = parse_partition_table(_table(_NODE_ROWS, md5=md5))
    assert entries == [PartitionEntry(*row) for row in _NODE_ROWS]


def test_parses_sixteen_char_name_without_terminator() -> None:
    entries = parse_partition_table(_table([("abcdefghijklmnop", 0x01, 0x40, 0x11000, 0x1000)]))
    assert entries[0].name == "abcdefghijklmnop"


def test_finds_cancfg_offset_in_node_table() -> None:
    assert cancfg_offset_from_table(_table(_NODE_ROWS)) == DEFAULT_CANCFG_OFFSET == 0x11000


def test_finds_relocated_cancfg_partition() -> None:
    rows = [_NVS_ROW, ("cancfg", 0x01, 0x40, 0x15000, 0x1000)]
    assert cancfg_offset_from_table(_table(rows)) == 0x15000


@pytest.mark.parametrize(
    "table",
    [
        pytest.param(b"\xff" * PARTITION_TABLE_SIZE, id="erased"),
        pytest.param(b"\x00" * PARTITION_TABLE_SIZE, id="garbage"),
        pytest.param(_entry(*_NVS_ROW) + b"\x12\x34" + b"\x00" * 30, id="garbage-after-entry"),
        pytest.param(b"", id="empty"),
    ],
)
def test_no_partition_table_means_fallback(table: bytes) -> None:
    assert parse_partition_table(table) == []
    assert cancfg_offset_from_table(table) is None


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(("cancfg", 0x01, 0x41, 0x11000, 0x1000), id="wrong-subtype"),
        pytest.param(("cancfg", 0x00, 0x40, 0x11000, 0x1000), id="app-type"),
        pytest.param(("cancfg2", 0x01, 0x40, 0x11000, 0x1000), id="wrong-name"),
    ],
)
def test_valid_table_without_cancfg_raises(row: PartitionRow) -> None:
    with pytest.raises(FlasherError, match="cancfg"):
        cancfg_offset_from_table(_table([_NVS_ROW, row]))

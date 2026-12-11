"""Tests for flasher's SOLO path — the esptool command plan, bundle validation, otadata, fetch.

Drives flash_solo, provision_node and read_node_config through an injected esptool runner
that emulates the board's flash (writes land in a dict, reads come back from it), so the exact
command plan, the bytes written and the read-back verification are checked without hardware;
checks load_solo_bundle against a synthetic bundle and every manifest rule; pins the ota_0 otadata
image to the CRC verified on the SOLO bench; and drives fetch_solo_bundle with a fake gh.

Covers:       flash_solo (every preset, the Interaction on a node-16MB bundle and refused by
              one without it, migrate-stock erase (always on for node-16MB, off by default
              for the ODU), an app larger than the layout's ota_0 slot refused before
              esptool and one filling it written, app + otadata, --after modes,
              read-back mismatch, esptool failure, validation before any esptool call, the
              record version a bundle gets), bundle_profile_version, provision_node with and
              without a profile (v1, or v2 over a v2 record), read_node_config, the no-reset
              steps plus final watchdog reset of every node path, the 1200-baud touch through
              the injected port/touch/clock seams (a running board followed by its MAC to its
              ROM port for every esptool call, a ROM port never appearing failing before
              esptool; a board whose updater reports its unit serial touched and followed
              to the one ROM port that was not listed before the touch, also when it comes
              back under the same port name, a ROM port listed before never taken, two new
              ones failing; an already-ROM, serial-less, non-Espressif or unlisted port
              used as given and never touched; no download-mode error carrying a USB
              serial or a MAC),
              the hold-BOOT guidance on an esptool failure, the esptool 5 progress lines that
              drive the progress bar, load_solo_bundle,
              otadata_selecting_ota0, fetch_solo_bundle (success, missing release, missing gh,
              no asset), ra4m1_metadata_action, the RA4M1 app flash's decision to erase, skip
              (the image covers it, at any base) or keep the bootloader's metadata block, and
              _check_metadata_sector refusing a missing region or a sector other than 2 KB,
              check_app_range (below the app base, past code-flash end, an empty image, a
              negative address, and the
              issue #39 metadata-sized image), flash_app refusing each before any probe is chosen
              and before it logs anything,
              flash_app (pyOCD faked) programming the file's bytes at the given base with a
              sector erase, then sector-erasing the metadata block at 0x4000 but not at 0x8000
              nor when the image reaches the block,
              flash refusing a unit serial with no config block to go with, and rejecting an
              invalid serial, each before any probe is chosen and before it logs anything;
              flash (pyOCD faked) programming and reading back the 300-byte block-plus-record
              image at CONFIG_ADDRESS with a serial (the bundled bootloader included) and the
              80-byte block alone without one, logging what it writes and who reports the
              serial; reading the record already on the board before the write and, with no
              new serial, writing a valid one back byte for byte (write_dfu_config too), a
              new serial replacing it, an invalid or unreadable one counting as none; a
              read-back difference in the block or the record failing with a message that
              holds neither the serial nor its hex; clear_serial writing the block and an
              erased (0xFF) record area, read back, whether the board held a valid record
              (named in quotes as removed), none, an invalid one or an unreadable one, and
              refused like a serial without a config block;
              the unit serial record on an ESP32-S3 board through provision_node (with and
              without a profile) and flash_solo: a new serial adding its record with every
              other byte as the path wrote it before, no serial on a blank board writing
              exactly what it always wrote, the cancfg read coming before any erase or write
              (the stock-migration erase included), a valid record kept byte for byte and
              named in double quotes, a new serial replacing it, an invalid record or stock
              leftovers counting as none; an unreadable record read once more, then stopping
              the write before any erase without a new serial and going on with a warning
              with one (provision_node with a profile failing on the first failed read, as
              its record version comes from it); provision_node without a profile warning
              that it erases a valid board-profile record while writing what it always
              wrote; a failure between the first erase and the verified read-back naming a
              kept serial in the log and never in the error; an invalid serial refused
              before the board is moved to download mode; who reports the serial and the
              one warning for a serial longer than the updater's USB string, both logged
              before that move; a read-back difference failing with a message that holds
              neither the serial nor its hex; clear_serial on each ESP32-S3 write leaving
              the record area erased with block and profile unchanged and covered by the
              read-back (valid, absent, invalid or stock bytes on the board), going on with a
              warning when the record cannot be read (provision_node with a profile still
              failing), and a failed clearing write naming no serial; read_node_config
              decoding the unit serial (present, absent, corrupt) in its one read;
              and the bundled RA4M1 bootloader hex (found, and pinned to its release
              by segments and a content digest, below the app base).
Not covered:  real esptool runs against a board, a real 1200-baud touch or port listing, the
              real gh download, the real pyOCD paths (the metadata erase itself included).
See also:     src/esp_prog2_flasher/flasher.py, tests/test_board_profile.py
"""

from __future__ import annotations

import copy
import functools
import hashlib
import io
import json
import struct
import subprocess
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, cast

import pytest
from intelhex import IntelHex

from esp_prog2_flasher import flasher
from esp_prog2_flasher.board_profile import (
    CANCFG_IMAGE_SIZE,
    PROFILE_RECORD_MAX_SIZE,
    PROFILE_RECORD_OFFSET,
    SOLO_PROFILES,
    ProfileVersion,
    build_cancfg_image,
)
from esp_prog2_flasher.dfu_config import (
    BLOCK_SIZE,
    CONFIG_ADDRESS,
    DEFAULT_MANUFACTURER,
    LAST_ESP32_RELEASE_WITHOUT_SERIAL,
    LAST_RA4M1_RELEASE_WITHOUT_SERIAL,
    MAX_SERIAL_LEN,
    NODE_USB_SERIAL_MAX_LEN,
    SERIAL_RECORD_OFFSET,
    SERIAL_RECORD_SIZE,
    InvalidNameError,
    build_config_block,
    build_serial_record,
    with_serial_record,
)
from esp_prog2_flasher.flasher import (
    APP_BASE_ADDRESS,
    DEFAULT_BAUD_RATE,
    ESP32S3_USB_JTAG_PID,
    ESP_PROG_VID,
    ESPTOOL_PROGRESS,
    NODE_CHIP,
    NODE_ROM_PORT_TIMEOUT_S,
    RA4M1_CODE_FLASH_END,
    RA4M1_METADATA_ADDRESS,
    RA4M1_METADATA_SIZE,
    AppRangeError,
    BundleError,
    DownloadModeEntry,
    FlasherError,
    FlashFailedError,
    LogCallback,
    ProgressCallback,
    Ra4m1MetadataAction,
    SerialPortInfo,
    SerialRefusedError,
    _check_metadata_sector,
    _enter_node_download_mode,
    _esptool_command,
    bundle_profile_version,
    check_app_range,
    fetch_solo_bundle,
    flash_app,
    flash_solo,
    load_solo_bundle,
    otadata_selecting_ota0,
    provision_node,
    ra4m1_metadata_action,
    read_bundle_version,
    read_node_config,
    release_tag_profile_version,
)

_PORT = "COM7"
_ODU = SOLO_PROFILES["SOLO ODU Controller"]
_IDU = SOLO_PROFILES["SOLO IDU Controller"]
_WRITE_FLASH_OPTIONS = ("--flash-mode", "--flash-freq", "--flash-size")

_MANIFEST: dict[str, object] = {
    "format": 1,
    "version": "1.2.0",
    "chip": "esp32s3",
    "flash_mode": "dio",
    "flash_freq": "80m",
    "files": {
        "bootloader": "bootloader.bin",
        "updater": "can_updater.bin",
        "otadata": "ota_data_initial.bin",
    },
    "layouts": {
        "node-4MB": {
            "table": "partition-table-node-4MB.bin",
            "flash_size": "4MB",
            "bootloader": "0x0",
            "table_offset": "0x8000",
            "otadata": "0xe000",
            "cancfg": "0x11000",
            "factory": "0x20000",
            "ota_0": "0x80000",
        },
        "idu-16MB": {
            "table": "partition-table-idu-16MB.bin",
            "flash_size": "16MB",
            "bootloader": "0x0",
            "table_offset": "0x8000",
            "otadata": "0xe000",
            "cancfg": "0x11000",
            "factory": "0xfa0000",
            "ota_0": "0x20000",
        },
    },
}
_BUNDLE_FILES = {
    "bootloader.bin": b"\xe9bootloader",
    "can_updater.bin": b"\xe9updater",
    "ota_data_initial.bin": b"\xff" * 0x2000,
    "partition-table-node-4MB.bin": b"\xaa\x50node",
    "partition-table-idu-16MB.bin": b"\xaa\x50idu",
    "partition-table-node-16MB.bin": b"\xaa\x50node16",
}


def _versioned(version: str) -> dict[str, object]:
    return {**_MANIFEST, "version": version}


def _with_node_16mb(version: str = "1.4.0") -> dict[str, object]:
    """A c-cpp-esp32-v1.4.0-style manifest: node-4MB and idu-16MB plus node-16MB."""
    layouts = cast(dict[str, object], _MANIFEST["layouts"])
    node_4mb = cast(dict[str, str], layouts["node-4MB"])
    node_16mb = {**node_4mb, "table": "partition-table-node-16MB.bin", "flash_size": "16MB"}
    return {**_MANIFEST, "version": version, "layouts": {**layouts, "node-16MB": node_16mb}}


def _make_bundle(root: Path, manifest: dict[str, object] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, data in _BUNDLE_FILES.items():
        (root / name).write_bytes(data)
    (root / "manifest.json").write_text(json.dumps(manifest or _MANIFEST), encoding="utf-8")
    return root


def _app(tmp_path: Path, data: bytes = b"\xe9app-image") -> Path:
    path = tmp_path / "app.bin"
    path.write_bytes(data)
    return path


class FakeEsptool:
    """An injected esptool runner that emulates the board's flash and records each command.

    Recorded commands drop the ``python -m esptool --chip esp32s3`` prefix and show
    every absolute path as its bare file name, so plans compare as plain lists.
    """

    def __init__(
        self,
        returncode: int = 0,
        corrupt_reads: bool = False,
        reset_returncode: int = 0,
        corrupt_at: int = 0,
        failing_read_size: int | None = None,
        failing_reads: int = 1,
        failing: str | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.flash: dict[int, bytes] = {}
        self._returncode = returncode
        self._corrupt_reads = corrupt_reads  # every read comes back with one byte flipped,
        self._corrupt_at = corrupt_at  # the one at this offset of the read
        self._reset_returncode = reset_returncode
        # The first ``failing_reads`` read-flash calls of this size exit 1.
        self._failing_read_size = failing_read_size
        self._failing_reads = failing_reads
        self._failing = failing  # every call of this esptool command exits 1, changing nothing

    def __call__(
        self, args: list[str], progress: ProgressCallback | None, log: LogCallback | None
    ) -> int:
        prefix = _esptool_command(NODE_CHIP)
        assert args[: len(prefix)] == prefix
        command = args[len(prefix) :]
        self.calls.append([Path(a).name if Path(a).is_absolute() else a for a in command])
        if command == _RESET_COMMAND:
            return self._reset_returncode
        if self._returncode != 0:
            return self._returncode
        if self._failing is not None and self._failing in command:
            return 1
        if "write-flash" in command:
            self._write(command[command.index("write-flash") + 1 :])
        elif "erase-region" in command:
            first, length = (int(text, 16) for text in command[-2:])
            self.flash = {
                at: data for at, data in self.flash.items() if not first <= at < first + length
            }
        elif "read-flash" in command:
            start = command.index("read-flash")
            offset, size, out = command[start + 1 : start + 4]
            if int(size) == self._failing_read_size and self._failing_reads > 0:
                self._failing_reads -= 1
                return 1
            # Flash past what was written reads as erased, as after the sector erase.
            data = self.flash.get(int(offset, 16), b"")[: int(size)].ljust(int(size), b"\xff")
            if self._corrupt_reads and self._corrupt_at < len(data):
                at = self._corrupt_at
                data = data[:at] + bytes([data[at] ^ 0xFF]) + data[at + 1 :]
            Path(out).write_bytes(data)
        return 0

    def _write(self, rest: list[str]) -> None:
        while rest and rest[0] in _WRITE_FLASH_OPTIONS:
            rest = rest[2:]
        for offset, path in zip(rest[::2], rest[1::2], strict=True):
            self.flash[int(offset, 16)] = Path(path).read_bytes()


def _port_as_is(port: str, _log: LogCallback | None) -> str:
    return port


def _conn(after: str) -> list[str]:
    return ["--port", _PORT, "--baud", str(DEFAULT_BAUD_RATE), "--after", after]


_RESET_COMMAND = [
    "--port",
    _PORT,
    "--before",
    "no-reset",
    "--after",
    "watchdog-reset",
    "chip-id",
]


_HEAD_SIZE = SERIAL_RECORD_OFFSET + SERIAL_RECORD_SIZE
# What every cancfg write starts with: one read that finds a unit serial record to keep.
_READ_CANCFG_HEAD = [*_conn("no-reset"), "read-flash", "0x11000", str(_HEAD_SIZE), "read.bin"]


def _write_bundle(flash_size: str, table: str, factory: str) -> list[str]:
    return [
        *_conn("no-reset"),
        "write-flash",
        "--flash-mode",
        "dio",
        "--flash-freq",
        "80m",
        "--flash-size",
        flash_size,
        "0x0",
        "bootloader.bin",
        "0x8000",
        table,
        "0xE000",
        "ota_data_initial.bin",
        factory,
        "can_updater.bin",
        "0x11000",
        "cancfg.bin",
    ]


def _golden_cancfg(product: str, version: ProfileVersion = 1) -> bytes:
    profile = SOLO_PROFILES[product]
    block = profile.config_block(DEFAULT_MANUFACTURER)
    return build_cancfg_image(block, profile.record_for(version), version)


def test_odu_plan_without_app(tmp_path: Path) -> None:
    fake = FakeEsptool()
    flash_solo(
        _ODU, _PORT, _make_bundle(tmp_path / "bundle"), enter_download_mode=_port_as_is, runner=fake
    )
    assert fake.calls == [
        _READ_CANCFG_HEAD,
        _write_bundle("4MB", "partition-table-node-4MB.bin", "0x20000"),
        [*_conn("no-reset"), "read-flash", "0x11000", "4096", "read.bin"],
        _RESET_COMMAND,
    ]
    assert fake.flash[0x11000] == _golden_cancfg("SOLO ODU Controller")
    assert fake.flash[0xE000] == _BUNDLE_FILES["ota_data_initial.bin"]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.2.0", 1),
        ("1.2.1", 1),
        ("1.2.1-4-gabc1234-dirty", 1),
        ("0.9.9", 1),
        ("1.3.0", 2),
        ("v1.3.0", 2),
        ("1.3.0-2-gabc1234", 2),
        ("1.3.1", 2),
        ("1.10.0", 2),
        ("2.0.0", 2),
        ("1.3", 1),
        ("", 1),
        ("snapshot", 1),
    ],
)
def test_bundle_version_picks_the_record_version(version: str, expected: int) -> None:
    assert bundle_profile_version(version) == expected


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("c-cpp-esp32-v1.2.1", 1),
        ("c-cpp-esp32-v1.3.0", 2),
        ("c-cpp-esp32-v2.0.0", 2),
        ("v9", None),
        ("", None),
    ],
)
def test_release_tag_predicts_the_record_version(tag: str, expected: int | None) -> None:
    assert release_tag_profile_version(tag) == expected


def test_read_bundle_version_reads_the_manifest(tmp_path: Path) -> None:
    assert read_bundle_version(_make_bundle(tmp_path / "b", _versioned("1.3.0"))) == "1.3.0"


@pytest.mark.parametrize(
    "manifest", [None, "{not json", '["list"]', '{"version": 13}', '{"format": 1}']
)
def test_read_bundle_version_without_a_readable_version_is_none(
    tmp_path: Path, manifest: str | None
) -> None:
    if manifest is not None:
        (tmp_path / "manifest.json").write_text(manifest, encoding="utf-8")
    assert read_bundle_version(tmp_path) is None


@pytest.mark.parametrize("product", ["SOLO ODU Controller", "SOLO IDU Controller"])
def test_bundle_with_v2_support_gets_the_v2_record(tmp_path: Path, product: str) -> None:
    fake = FakeEsptool()
    logs: list[str] = []
    bundle = _make_bundle(tmp_path / "b", _versioned("1.3.0"))
    flash_solo(
        SOLO_PROFILES[product],
        _PORT,
        bundle,
        enter_download_mode=_port_as_is,
        runner=fake,
        log=logs.append,
    )
    assert fake.flash[0x11000] == _golden_cancfg(product, 2)
    assert "Board-profile record v2" in logs
    assert not any("WARNING" in line for line in logs)


def test_older_bundle_gets_todays_odu_record_and_a_warning(tmp_path: Path) -> None:
    fake = FakeEsptool()
    logs: list[str] = []
    bundle = _make_bundle(tmp_path / "b", _versioned("1.2.1"))
    flash_solo(_ODU, _PORT, bundle, enter_download_mode=_port_as_is, runner=fake, log=logs.append)
    assert fake.flash[0x11000] == _golden_cancfg("SOLO ODU Controller", 1)
    assert "Board-profile record v1" in logs
    assert any("WARNING: bundle 1.2.1 predates c-cpp-esp32-v1.3.0" in line for line in logs)


def test_older_bundle_gets_the_idu_record_without_a_warning(tmp_path: Path) -> None:
    fake = FakeEsptool()
    logs: list[str] = []
    bundle = _make_bundle(tmp_path / "b", _versioned("1.2.1"))
    flash_solo(_IDU, _PORT, bundle, enter_download_mode=_port_as_is, runner=fake, log=logs.append)
    assert fake.flash[0x11000] == _golden_cancfg("SOLO IDU Controller", 1)
    assert not any("WARNING" in line for line in logs)


def test_idu_plan_with_migration_and_app(tmp_path: Path) -> None:
    fake = FakeEsptool()
    app = _app(tmp_path)
    flash_solo(
        _IDU,
        _PORT,
        _make_bundle(tmp_path / "bundle"),
        app=app,
        migrate_stock=True,
        enter_download_mode=_port_as_is,
        runner=fake,
    )
    assert fake.calls == [
        _READ_CANCFG_HEAD,
        [*_conn("no-reset"), "erase-region", "0x10000", "0x10000"],
        _write_bundle("16MB", "partition-table-idu-16MB.bin", "0xFA0000"),
        [*_conn("no-reset"), "read-flash", "0x11000", "4096", "read.bin"],
        [
            *_conn("no-reset"),
            "write-flash",
            "0x20000",
            "app.bin",
            "0xE000",
            "otadata_ota0.bin",
        ],
        _RESET_COMMAND,
    ]
    assert fake.flash[0x11000] == _golden_cancfg("SOLO IDU Controller")
    assert fake.flash[0xFA0000] == _BUNDLE_FILES["can_updater.bin"]
    assert fake.flash[0x20000] == app.read_bytes()
    assert fake.flash[0xE000] == otadata_selecting_ota0()


def test_odu_app_goes_to_its_own_ota_0(tmp_path: Path) -> None:
    fake = FakeEsptool()
    flash_solo(
        _ODU,
        _PORT,
        _make_bundle(tmp_path / "bundle"),
        app=_app(tmp_path),
        enter_download_mode=_port_as_is,
        runner=fake,
    )
    assert fake.calls[-2][-5:] == [
        "write-flash",
        "0x80000",
        "app.bin",
        "0xE000",
        "otadata_ota0.bin",
    ]


def test_interaction_plan_always_migrates_from_stock_with_app(tmp_path: Path) -> None:
    fake = FakeEsptool()
    app = _app(tmp_path)
    logs: list[str] = []
    # No migrate_stock: node-16MB boards ship on the stock layout, so the erase is always on.
    flash_solo(
        SOLO_PROFILES["SOLO IDU Interaction"],
        _PORT,
        _make_bundle(tmp_path / "bundle", _with_node_16mb()),
        app=app,
        enter_download_mode=_port_as_is,
        runner=fake,
        log=logs.append,
    )
    assert fake.calls == [
        _READ_CANCFG_HEAD,
        [*_conn("no-reset"), "erase-region", "0x10000", "0x10000"],
        _write_bundle("16MB", "partition-table-node-16MB.bin", "0x20000"),
        [*_conn("no-reset"), "read-flash", "0x11000", "4096", "read.bin"],
        [*_conn("no-reset"), "write-flash", "0x80000", "app.bin", "0xE000", "otadata_ota0.bin"],
        _RESET_COMMAND,
    ]
    assert fake.flash[0x11000] == _golden_cancfg("SOLO IDU Interaction", 2)
    assert fake.flash[0x8000] == _BUNDLE_FILES["partition-table-node-16MB.bin"]
    assert fake.flash[0x80000] == app.read_bytes()
    assert "Board-profile record v2" in logs
    assert not any("WARNING" in line for line in logs)


@pytest.mark.parametrize(
    ("product", "table"),
    [
        ("SOLO ODU Controller", "partition-table-node-4MB.bin"),
        ("SOLO IDU Controller", "partition-table-idu-16MB.bin"),
        ("SOLO IDU Interaction", "partition-table-node-16MB.bin"),
    ],
)
def test_every_preset_flashes_from_a_node_16mb_bundle(
    tmp_path: Path, product: str, table: str
) -> None:
    fake = FakeEsptool()
    bundle = _make_bundle(tmp_path / "b", _with_node_16mb())
    flash_solo(SOLO_PROFILES[product], _PORT, bundle, enter_download_mode=_port_as_is, runner=fake)
    assert fake.flash[0x8000] == _BUNDLE_FILES[table]
    assert fake.flash[0x11000] == _golden_cancfg(product, 2)


def test_bundle_without_node_16mb_refuses_the_interaction_before_esptool(tmp_path: Path) -> None:
    fake = FakeEsptool()
    bundle = _make_bundle(tmp_path / "b", _versioned("1.3.0"))
    with pytest.raises(BundleError, match="has no 'node-16MB' layout"):
        flash_solo(
            SOLO_PROFILES["SOLO IDU Interaction"],
            _PORT,
            bundle,
            enter_download_mode=_port_as_is,
            runner=fake,
        )
    assert fake.calls == []


def test_custom_manufacturer_lands_in_cancfg(tmp_path: Path) -> None:
    fake = FakeEsptool()
    flash_solo(
        _ODU,
        _PORT,
        _make_bundle(tmp_path / "b"),
        manufacturer="Acme",
        enter_download_mode=_port_as_is,
        runner=fake,
    )
    assert fake.flash[0x11000] == build_cancfg_image(_ODU.config_block("Acme"), _ODU.record_for(1))


def test_readback_mismatch_fails_before_the_app(tmp_path: Path) -> None:
    fake = FakeEsptool(corrupt_reads=True)
    with pytest.raises(FlashFailedError, match=r"read-back mismatch at 0x11000.*\+0x0"):
        flash_solo(
            _IDU,
            _PORT,
            _make_bundle(tmp_path / "b"),
            app=_app(tmp_path),
            enter_download_mode=_port_as_is,
            runner=fake,
        )
    assert [call[6] for call in fake.calls] == ["read-flash", "write-flash", "read-flash"]


def test_esptool_failure_raises(tmp_path: Path) -> None:
    fake = FakeEsptool(returncode=2)
    with pytest.raises(FlashFailedError, match="exited with code 2.*Hold BOOT"):
        flash_solo(
            _ODU, _PORT, _make_bundle(tmp_path / "b"), enter_download_mode=_port_as_is, runner=fake
        )
    # The read for a unit serial to keep is the first call: it is tried twice, then the flash
    # stops before it erases or writes anything.
    assert [call[6] for call in fake.calls] == ["read-flash", "read-flash"]


def test_failing_final_reset_does_not_fail_the_flash(tmp_path: Path) -> None:
    fake = FakeEsptool(reset_returncode=1)
    logs: list[str] = []
    flash_solo(
        _ODU,
        _PORT,
        _make_bundle(tmp_path / "b"),
        enter_download_mode=_port_as_is,
        runner=fake,
        log=logs.append,
    )
    assert fake.calls[-1] == _RESET_COMMAND
    assert "board rebooted (the USB port re-enumerates)" in logs


def test_failing_write_still_fails_and_skips_the_reset(tmp_path: Path) -> None:
    fake = FakeEsptool(failing="write-flash", reset_returncode=1)
    with pytest.raises(FlashFailedError, match="exited with code 1"):
        flash_solo(
            _ODU, _PORT, _make_bundle(tmp_path / "b"), enter_download_mode=_port_as_is, runner=fake
        )
    assert [call[6] for call in fake.calls] == ["read-flash", "write-flash"]
    assert _RESET_COMMAND not in fake.calls


def _mutated(mutate: Callable[[dict[str, object]], None]) -> dict[str, object]:
    manifest = copy.deepcopy(_MANIFEST)
    mutate(manifest)
    return manifest


def _layout(manifest: dict[str, object], name: str) -> dict[str, object]:
    layouts = manifest["layouts"]
    assert isinstance(layouts, dict)
    layout = layouts[name]
    assert isinstance(layout, dict)
    return layout


def _files(manifest: dict[str, object]) -> dict[str, object]:
    files = manifest["files"]
    assert isinstance(files, dict)
    return files


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        pytest.param(lambda m: m.update(format=2), "'format' is 2", id="format"),
        pytest.param(lambda m: m.update(format=True), "'format' is True", id="format-bool"),
        pytest.param(lambda m: m.update(chip="esp32"), "'chip'", id="chip"),
        pytest.param(lambda m: m.update(flash_mode="qio"), "'flash_mode'", id="flash-mode"),
        pytest.param(lambda m: m.update(flash_freq="40m"), "'flash_freq'", id="flash-freq"),
        pytest.param(lambda m: m.pop("version"), "no 'version'", id="no-version"),
        pytest.param(lambda m: m.pop("files"), "no 'files'", id="no-files"),
        pytest.param(lambda m: m.update(files=[]), "'files' must be an object", id="files-list"),
        pytest.param(lambda m: _files(m).pop("updater"), "no 'files.updater'", id="no-updater"),
        pytest.param(
            lambda m: _files(m).update(updater="missing.bin"), "is missing", id="missing-file"
        ),
        pytest.param(
            lambda m: _files(m).update(updater="../can_updater.bin"),
            "must be a file name",
            id="path-escape",
        ),
        pytest.param(
            lambda m: _layout(m, "node-4MB").pop("factory"),
            "no 'layouts.node-4MB.factory'",
            id="no-factory",
        ),
        pytest.param(
            lambda m: _layout(m, "node-4MB").update(ota_0="80000"),
            "must be a hex offset",
            id="offset-not-hex",
        ),
        pytest.param(
            lambda m: _layout(m, "node-4MB").update(ota_0=0x80000),
            "must be a string",
            id="offset-int",
        ),
        pytest.param(
            lambda m: _layout(m, "node-4MB").update(cancfg="0x12000"),
            "reads cancfg at 0x11000",
            id="cancfg-moved",
        ),
        pytest.param(
            lambda m: _layout(m, "node-4MB").update(flash_size="8MB"),
            "is 8MB",
            id="flash-size-mismatch",
        ),
        pytest.param(
            lambda m: m.update(layouts={"idu-16MB": _layout(m, "idu-16MB")}),
            "no 'node-4MB' layout",
            id="layout-absent",
        ),
    ],
)
def test_bad_manifest_fails_before_esptool(
    tmp_path: Path, mutate: Callable[[dict[str, object]], None], reason: str
) -> None:
    fake = FakeEsptool()
    bundle = _make_bundle(tmp_path / "b", _mutated(mutate))
    with pytest.raises(BundleError, match=reason):
        flash_solo(_ODU, _PORT, bundle, enter_download_mode=_port_as_is, runner=fake)
    assert fake.calls == []


def test_missing_manifest_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(BundleError, match="No manifest.json"):
        load_solo_bundle(tmp_path)


def test_manifest_that_is_not_json_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(BundleError, match="not valid JSON"):
        load_solo_bundle(tmp_path)


def test_valid_bundle_loads(tmp_path: Path) -> None:
    bundle = load_solo_bundle(_make_bundle(tmp_path))
    assert bundle.version == "1.2.0"
    assert bundle.updater == tmp_path / "can_updater.bin"
    idu = bundle.layouts["idu-16MB"]
    assert (idu.flash_size, idu.factory, idu.ota_0, idu.otadata) == (
        "16MB",
        0xFA0000,
        0x20000,
        0xE000,
    )


def test_odu_without_migrate_stock_erases_nothing(tmp_path: Path) -> None:
    fake = FakeEsptool()
    flash_solo(
        _ODU, _PORT, _make_bundle(tmp_path / "b"), enter_download_mode=_port_as_is, runner=fake
    )
    assert not any("erase-region" in call for call in fake.calls)


@pytest.mark.parametrize(
    ("product", "slot_size"),
    [
        ("SOLO ODU Controller", 0x1C0000),
        ("SOLO IDU Interaction", 0x1C0000),
        ("SOLO IDU Controller", 0x300000),
    ],
)
def test_app_larger_than_ota_0_fails_before_esptool(
    tmp_path: Path, product: str, slot_size: int
) -> None:
    fake = FakeEsptool()
    app = _app(tmp_path, b"\xe9" + b"\x00" * slot_size)
    with pytest.raises(FlasherError, match=f"ota_0 slot holds 0x{slot_size:X}"):
        flash_solo(
            SOLO_PROFILES[product],
            _PORT,
            _make_bundle(tmp_path / "b", _with_node_16mb()),
            app=app,
            enter_download_mode=_port_as_is,
            runner=fake,
        )
    assert fake.calls == []


@pytest.mark.parametrize("product", ["SOLO ODU Controller", "SOLO IDU Interaction"])
def test_app_filling_the_node_ota_0_slot_is_written(tmp_path: Path, product: str) -> None:
    fake = FakeEsptool()
    app = _app(tmp_path, b"\xe9" + b"\x00" * (0x1C0000 - 1))
    flash_solo(
        SOLO_PROFILES[product],
        _PORT,
        _make_bundle(tmp_path / "b", _with_node_16mb()),
        app=app,
        enter_download_mode=_port_as_is,
        runner=fake,
    )
    assert fake.flash[0x80000] == app.read_bytes()


def test_non_esp_app_fails_before_esptool(tmp_path: Path) -> None:
    fake = FakeEsptool()
    with pytest.raises(FlasherError, match="not an ESP app image"):
        flash_solo(
            _ODU,
            _PORT,
            _make_bundle(tmp_path / "b"),
            app=_app(tmp_path, b"PK"),
            enter_download_mode=_port_as_is,
            runner=fake,
        )
    assert fake.calls == []


def test_missing_app_fails_before_esptool(tmp_path: Path) -> None:
    fake = FakeEsptool()
    with pytest.raises(FileNotFoundError):
        flash_solo(
            _ODU,
            _PORT,
            _make_bundle(tmp_path / "b"),
            app=tmp_path / "x.bin",
            enter_download_mode=_port_as_is,
            runner=fake,
        )
    assert fake.calls == []


def test_bad_manufacturer_fails_before_esptool(tmp_path: Path) -> None:
    fake = FakeEsptool()
    with pytest.raises(InvalidNameError):
        flash_solo(
            _ODU,
            _PORT,
            _make_bundle(tmp_path / "b"),
            manufacturer="café",
            enter_download_mode=_port_as_is,
            runner=fake,
        )
    assert fake.calls == []


def test_otadata_selects_ota0_with_bench_crc() -> None:
    image = otadata_selecting_ota0()
    assert len(image) == 0x2000
    expected_entry = bytes.fromhex("01000000" + "ff" * 20 + "ffffffff" + "9a984347")
    assert image[:32] == expected_entry
    assert image[32:] == b"\xff" * (0x2000 - 32)
    (crc,) = struct.unpack_from("<I", image, 28)
    assert crc == 0x4743989A == zlib.crc32(b"\x01\x00\x00\x00", 0xFFFFFFFF)


def test_provision_node_without_profile_writes_the_block_only() -> None:
    fake = FakeEsptool()
    provision_node(
        _PORT,
        DEFAULT_MANUFACTURER,
        "SOLO ODU Controller",
        0x03,
        0x04,
        enter_download_mode=_port_as_is,
        runner=fake,
    )
    assert fake.flash[0x11000] == _ODU.config_block(DEFAULT_MANUFACTURER)
    assert [call[6] for call in fake.calls[:-1]] == [
        "read-flash",
        "read-flash",
        "write-flash",
        "read-flash",
    ]
    assert fake.calls[1] == _READ_CANCFG_HEAD
    assert fake.calls[-2][-3:] == ["0x11000", "80", "read.bin"]


def test_provision_node_with_profile_writes_the_cancfg_image() -> None:
    fake = FakeEsptool()
    provision_node(
        _PORT,
        DEFAULT_MANUFACTURER,
        "SOLO IDU Controller",
        0x05,
        0x06,
        profile=_IDU,
        enter_download_mode=_port_as_is,
        runner=fake,
    )
    assert fake.flash[0x11000] == _golden_cancfg("SOLO IDU Controller")
    assert [call[6] for call in fake.calls[:-1]] == [
        "read-flash",
        "read-flash",
        "write-flash",
        "read-flash",
    ]
    assert fake.calls[1] == _READ_CANCFG_HEAD
    assert fake.calls[-2][-3:] == ["0x11000", "4096", "read.bin"]


@pytest.mark.parametrize(("held", "written"), [(1, 1), (2, 2)])
def test_provision_node_keeps_the_nodes_record_version(
    held: ProfileVersion, written: ProfileVersion
) -> None:
    fake = FakeEsptool()
    fake.flash[0x11000] = _golden_cancfg("SOLO ODU Controller", held)
    logs: list[str] = []
    provision_node(
        _PORT,
        DEFAULT_MANUFACTURER,
        "SOLO ODU Controller",
        0x03,
        0x04,
        profile=_ODU,
        enter_download_mode=_port_as_is,
        runner=fake,
        log=logs.append,
    )
    assert fake.flash[0x11000] == _golden_cancfg("SOLO ODU Controller", written)
    assert any(f"Writing board-profile record v{written}" in line for line in logs)


def _node_with_cancfg(image: bytes) -> FakeEsptool:
    fake = FakeEsptool()
    fake.flash[0x11000] = image
    return fake


def test_read_node_config_decodes_block_and_profile_in_one_read() -> None:
    fake = _node_with_cancfg(_golden_cancfg("SOLO IDU Controller"))
    node = read_node_config(_PORT, enter_download_mode=_port_as_is, runner=fake)
    assert _HEAD_SIZE >= PROFILE_RECORD_OFFSET + PROFILE_RECORD_MAX_SIZE
    assert [call[6] for call in fake.calls] == ["read-flash", "read-flash", "chip-id"]
    assert fake.calls[1] == _READ_CANCFG_HEAD
    assert node.config is not None and node.config.product == "SOLO IDU Controller"
    assert node.profile == _IDU.record
    assert node.serial is None


def test_read_node_config_decodes_a_v2_profile() -> None:
    node = read_node_config(
        _PORT,
        enter_download_mode=_port_as_is,
        runner=_node_with_cancfg(_golden_cancfg("SOLO ODU Controller", 2)),
    )
    assert node.profile == _ODU.record


def test_read_node_config_reports_an_erased_partition_as_undecoded() -> None:
    node = read_node_config(
        _PORT,
        enter_download_mode=_port_as_is,
        runner=_node_with_cancfg(bytes([0xFF]) * CANCFG_IMAGE_SIZE),
    )
    assert node.config is None and node.profile is None and node.serial is None


# Each node path, run on ``port`` with the given download-mode entry; tmp_path holds a bundle.
NodeRun = Callable[[FakeEsptool, str, DownloadModeEntry, Path], None]


def _run_read_node_config(
    fake: FakeEsptool, port: str, entry: DownloadModeEntry, _tmp: Path
) -> None:
    read_node_config(port, enter_download_mode=entry, runner=fake)


def _run_provision_node_without_profile(
    fake: FakeEsptool, port: str, entry: DownloadModeEntry, _tmp: Path
) -> None:
    provision_node(
        port,
        DEFAULT_MANUFACTURER,
        "SOLO ODU Controller",
        0x03,
        0x04,
        enter_download_mode=entry,
        runner=fake,
    )


def _run_provision_node_with_profile(
    fake: FakeEsptool, port: str, entry: DownloadModeEntry, _tmp: Path
) -> None:
    provision_node(
        port,
        DEFAULT_MANUFACTURER,
        "SOLO IDU Controller",
        0x05,
        0x06,
        profile=_IDU,
        enter_download_mode=entry,
        runner=fake,
    )


def _run_flash_solo(fake: FakeEsptool, port: str, entry: DownloadModeEntry, tmp: Path) -> None:
    flash_solo(_ODU, port, _make_bundle(tmp / "bundle"), enter_download_mode=entry, runner=fake)


_NODE_RUNS = pytest.mark.parametrize(
    "run",
    [
        _run_read_node_config,
        _run_provision_node_without_profile,
        _run_provision_node_with_profile,
        _run_flash_solo,
    ],
)


@_NODE_RUNS
def test_node_calls_never_reset_until_the_final_watchdog_reset(
    tmp_path: Path, run: NodeRun
) -> None:
    fake = FakeEsptool()
    run(fake, _PORT, _port_as_is, tmp_path)
    *steps, last = fake.calls
    assert steps
    assert all(call[call.index("--after") + 1] == "no-reset" for call in steps)
    assert last == _RESET_COMMAND


_APP_PORT = "COM71"
_ROM_PORT = "COM63"
_MAC = "94A990F0DB1C"
_ROM_SERIAL = "94:A9:90:F0:DB:1C"
_ROM_APPEARS_AT_S = 3.0
_NODE_SERIAL = "S3-001-IDU"
_TINYUSB_CDC_PID = 0x4001  # the running updater: Espressif's VID, TinyUSB's default CDC PID
_FTDI_VID = 0x0403


def _usb_port(device: str, serial_number: str | None) -> SerialPortInfo:
    return SerialPortInfo(device, "USB Serial", ESP_PROG_VID, ESP32S3_USB_JTAG_PID, serial_number)


def _firmware_port(device: str, serial_number: str | None) -> SerialPortInfo:
    """A board running its updater, which reports the given USB serial."""
    return SerialPortInfo(device, "USB Serial", ESP_PROG_VID, _TINYUSB_CDC_PID, serial_number)


class FakePorts:
    """The port-listing, 1200-baud-touch, sleep and clock seams of a board on USB.

    ``listed`` is always there; ``rom`` (and ``second_rom``, another board answering the
    same moment) joins it once the board was touched and the fake clock reaches
    ``_ROM_APPEARS_AT_S``, or with ``rom_replaces_listed`` takes its place. Sleeping only
    advances the fake clock.
    """

    def __init__(
        self,
        listed: list[SerialPortInfo],
        rom: SerialPortInfo | None,
        second_rom: SerialPortInfo | None = None,
        rom_replaces_listed: bool = False,
    ) -> None:
        self.listed = listed
        self.appearing = [port for port in (rom, second_rom) if port is not None]
        self.rom_replaces_listed = rom_replaces_listed
        self.touched: list[str] = []
        self.now = 0.0

    def list_ports(self) -> list[SerialPortInfo]:
        if self.touched and self.now >= _ROM_APPEARS_AT_S:
            return [*([] if self.rom_replaces_listed else self.listed), *self.appearing]
        return list(self.listed)

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def clock(self) -> float:
        return self.now

    def entry(self) -> DownloadModeEntry:
        return functools.partial(
            _enter_node_download_mode,
            list_ports=self.list_ports,
            touch=self.touched.append,
            sleep=self.sleep,
            clock=self.clock,
        )


@_NODE_RUNS
@pytest.mark.parametrize("rom_serial", [_ROM_SERIAL, _ROM_SERIAL.lower()])
def test_running_board_is_touched_and_followed_to_its_rom_port(
    tmp_path: Path, run: NodeRun, rom_serial: str
) -> None:
    ports = FakePorts([_usb_port(_APP_PORT, _MAC)], _usb_port(_ROM_PORT, rom_serial))
    fake = FakeEsptool()
    run(fake, _APP_PORT, ports.entry(), tmp_path)
    assert ports.touched == [_APP_PORT]
    assert fake.calls
    assert all(call[call.index("--port") + 1] == _ROM_PORT for call in fake.calls)
    assert fake.calls[-1][-1] == "chip-id"


def test_switch_to_the_rom_port_is_logged() -> None:
    ports = FakePorts([_usb_port(_APP_PORT, _MAC)], _usb_port(_ROM_PORT, _ROM_SERIAL))
    logs: list[str] = []
    assert ports.entry()(_APP_PORT, logs.append) == _ROM_PORT
    assert f"{_APP_PORT} -> ROM download port {_ROM_PORT}" in logs


@_NODE_RUNS
def test_rom_port_never_appearing_fails_before_esptool(tmp_path: Path, run: NodeRun) -> None:
    # Another board's ROM port is listed: a 303A:1001 port alone is never followed.
    other_board = _usb_port("COM9", "AA:BB:CC:DD:EE:FF")
    ports = FakePorts([_usb_port(_APP_PORT, _MAC), other_board], rom=None)
    fake = FakeEsptool()
    with pytest.raises(
        FlashFailedError, match=r"Hold BOOT while plugging in or resetting.*different COM number"
    ):
        run(fake, _APP_PORT, ports.entry(), tmp_path)
    assert ports.touched == [_APP_PORT]
    assert fake.calls == []
    assert NODE_ROM_PORT_TIMEOUT_S <= ports.now < NODE_ROM_PORT_TIMEOUT_S + 1


@pytest.mark.parametrize(
    "listed",
    [
        pytest.param([_usb_port(_PORT, _ROM_SERIAL)], id="already-rom-port"),
        pytest.param([_usb_port(_PORT, None)], id="no-serial"),
        pytest.param([_firmware_port(_PORT, None)], id="espressif-without-a-serial"),
        pytest.param(
            [SerialPortInfo(_PORT, "USB Serial", _FTDI_VID, 0x6001, "A50285BI")],
            id="not-espressif-odd-serial",
        ),
        pytest.param(
            [SerialPortInfo(_PORT, "USB Serial", None, None, _NODE_SERIAL)],
            id="no-usb-id-odd-serial",
        ),
        pytest.param([_usb_port("COM9", _MAC)], id="port-not-listed"),
    ],
)
def test_other_ports_are_used_as_given_without_a_touch(
    tmp_path: Path, listed: list[SerialPortInfo]
) -> None:
    ports = FakePorts(listed, _usb_port(_ROM_PORT, _ROM_SERIAL))
    fake = FakeEsptool()
    _run_read_node_config(fake, _PORT, ports.entry(), tmp_path)
    assert ports.touched == []
    assert fake.calls
    assert all(call[call.index("--port") + 1] == _PORT for call in fake.calls)


@_NODE_RUNS
def test_board_reporting_its_unit_serial_is_touched_and_followed_to_the_new_rom_port(
    tmp_path: Path, run: NodeRun
) -> None:
    # An updater that knows the record reports the unit serial, not the MAC, over USB.
    ports = FakePorts([_firmware_port(_APP_PORT, _NODE_SERIAL)], _usb_port(_ROM_PORT, _ROM_SERIAL))
    fake = FakeEsptool()
    run(fake, _APP_PORT, ports.entry(), tmp_path)
    assert ports.touched == [_APP_PORT]
    assert fake.calls
    assert all(call[call.index("--port") + 1] == _ROM_PORT for call in fake.calls)
    assert fake.calls[-1][-1] == "chip-id"


@pytest.mark.parametrize("usb_serial", [_NODE_SERIAL, "rig 7", "none", "94A990F0DB1"])
def test_any_other_usb_serial_on_an_espressif_port_is_running_firmware(usb_serial: str) -> None:
    ports = FakePorts([_firmware_port(_APP_PORT, usb_serial)], _usb_port(_ROM_PORT, _ROM_SERIAL))
    logs: list[str] = []
    assert ports.entry()(_APP_PORT, logs.append) == _ROM_PORT
    assert ports.touched == [_APP_PORT]
    assert logs == [
        f"{_APP_PORT} is running firmware (USB serial {usb_serial}); sending a 1200-baud touch",
        f"{_APP_PORT} -> ROM download port {_ROM_PORT}",
    ]


def test_rom_port_that_was_there_before_the_touch_is_not_the_board() -> None:
    other_board = _usb_port("COM9", "AA:BB:CC:DD:EE:FF")
    listed = [_firmware_port(_APP_PORT, _NODE_SERIAL), other_board]

    ports = FakePorts(listed, _usb_port(_ROM_PORT, _ROM_SERIAL))
    assert ports.entry()(_APP_PORT, None) == _ROM_PORT

    # With no new port the other board's is still not taken: the call times out.
    ports = FakePorts(listed, rom=None)
    with pytest.raises(FlashFailedError, match="did not restart into ROM download mode"):
        ports.entry()(_APP_PORT, None)
    assert ports.touched == [_APP_PORT]
    assert NODE_ROM_PORT_TIMEOUT_S <= ports.now < NODE_ROM_PORT_TIMEOUT_S + 1


def test_rom_port_coming_back_under_the_same_port_name_is_followed() -> None:
    # Where the OS reuses the name (/dev/ttyACM0), the port is new by its USB serial.
    name = "/dev/ttyACM0"
    ports = FakePorts(
        [_firmware_port(name, _NODE_SERIAL)],
        _usb_port(name, _ROM_SERIAL),
        rom_replaces_listed=True,
    )
    assert ports.entry()(name, None) == name
    assert ports.touched == [name]
    assert ports.now >= _ROM_APPEARS_AT_S


def test_two_new_rom_ports_at_once_fail_instead_of_guessing() -> None:
    ports = FakePorts(
        [_firmware_port(_APP_PORT, _NODE_SERIAL)],
        _usb_port(_ROM_PORT, _ROM_SERIAL),
        second_rom=_usb_port("COM64", "AA:BB:CC:DD:EE:FF"),
    )
    with pytest.raises(FlashFailedError) as failure:
        ports.entry()(_APP_PORT, None)
    assert str(failure.value) == (
        f"Several boards entered ROM download mode at once, so the one on {_APP_PORT} cannot be "
        "told apart. Connect one board only, then rerun."
    )
    assert ports.touched == [_APP_PORT]


def test_a_mac_is_still_followed_by_the_mac_when_another_rom_port_appears_with_it() -> None:
    ports = FakePorts(
        [_usb_port(_APP_PORT, _MAC)],
        _usb_port("COM64", "AA:BB:CC:DD:EE:FF"),
        second_rom=_usb_port(_ROM_PORT, _ROM_SERIAL),
    )
    assert ports.entry()(_APP_PORT, None) == _ROM_PORT


@pytest.mark.parametrize(
    ("usb_serial", "second_rom"),
    [
        pytest.param(_MAC, None, id="mac-times-out"),
        pytest.param(_NODE_SERIAL, None, id="unit-serial-times-out"),
        pytest.param(_NODE_SERIAL, _usb_port("COM64", "AA:BB:CC:DD:EE:FF"), id="several-boards"),
    ],
)
def test_download_mode_errors_carry_no_usb_serial_and_no_mac(
    usb_serial: str, second_rom: SerialPortInfo | None
) -> None:
    # The TUI saves error text in its state file; USB serials and MACs go to the log only.
    rom = _usb_port(_ROM_PORT, _ROM_SERIAL) if second_rom is not None else None
    ports = FakePorts([_firmware_port(_APP_PORT, usb_serial)], rom, second_rom)
    logs: list[str] = []
    with pytest.raises(FlashFailedError) as failure:
        ports.entry()(_APP_PORT, logs.append)
    for text in (str(failure.value), repr(failure.value)):
        for secret in (usb_serial, _MAC, _ROM_SERIAL, "AA:BB:CC:DD:EE:FF"):
            assert secret.lower() not in text.lower()
    assert any(usb_serial in line for line in logs)


def _fake_gh(
    returncode: int = 0, stderr: str = "", zip_members: dict[str, bytes] | None = None
) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    def run(args: list[str]) -> subprocess.CompletedProcess[str]:
        if zip_members is not None:
            out_dir = Path(args[args.index("-D") + 1])
            with zipfile.ZipFile(out_dir / "esp32s3-can-updater-1.2.0.zip", "w") as archive:
                for name, data in zip_members.items():
                    archive.writestr(name, data)
        return subprocess.CompletedProcess(["gh", *args], returncode, "", stderr)

    return run


@pytest.mark.parametrize("folder", ["", "esp32s3-can-updater-1.2.0/"])
def test_fetch_downloads_and_unzips_the_bundle(tmp_path: Path, folder: str) -> None:
    members = {folder + name: data for name, data in _BUNDLE_FILES.items()}
    members[folder + "manifest.json"] = json.dumps(_MANIFEST).encode()
    calls: list[list[str]] = []
    gh = _fake_gh(zip_members=members)

    def recording_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return gh(args)

    bundle_dir = fetch_solo_bundle("c-cpp-esp32-v1.2.1", tmp_path, run_gh=recording_gh)
    assert calls[0][:7] == [
        "release",
        "download",
        "-R",
        "XiaoKChen/Embedded-CAN-Bootloaders",
        "c-cpp-esp32-v1.2.1",
        "-p",
        "esp32s3-can-updater-*.zip",
    ]
    assert load_solo_bundle(bundle_dir).version == "1.2.0"


def test_fetch_reports_a_missing_release(tmp_path: Path) -> None:
    gh = _fake_gh(returncode=1, stderr="release not found")
    with pytest.raises(BundleError, match="'c-cpp-esp32-v9.9.9' not found.*not be published"):
        fetch_solo_bundle("c-cpp-esp32-v9.9.9", tmp_path, run_gh=gh)


def test_fetch_reports_missing_gh(tmp_path: Path) -> None:
    def no_gh(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("gh")

    with pytest.raises(BundleError, match="not on PATH"):
        fetch_solo_bundle("c-cpp-esp32-v1.2.1", tmp_path, run_gh=no_gh)


def test_fetch_reports_no_asset(tmp_path: Path) -> None:
    with pytest.raises(BundleError, match="got 0"):
        fetch_solo_bundle("c-cpp-esp32-v1.2.1", tmp_path, run_gh=_fake_gh())


@pytest.mark.parametrize(
    ("line", "percent"),
    [
        ("Writing at 0x00020000 [                              ]   0.0% 0/146216 bytes...", 0.0),
        (
            "Writing at 0x0002c88d [==>                           ]  11.2% 16384/146216 bytes...",
            11.2,
        ),
        (
            "Writing at 0x00fe23b0 [==============================] 100.0% 146216/146216 bytes...",
            100.0,
        ),
        ("Reading from 0x00011088 [==============================] 100.0% 136/136 bytes...", 100.0),
    ],
)
def test_esptool_progress_reads_esptool_5_progress_lines(line: str, percent: float) -> None:
    match = ESPTOOL_PROGRESS.search(line)
    assert match is not None
    assert float(match.group(1)) == percent


@pytest.mark.parametrize(
    "line",
    [
        "Wrote 271280 bytes (146216 compressed) at 0x00020000 in 1.6 seconds (1352.7 kbit/s).",
        "Hash of data verified.",
    ],
)
def test_esptool_progress_ignores_other_esptool_lines(line: str) -> None:
    assert ESPTOOL_PROGRESS.search(line) is None


@pytest.mark.parametrize(
    ("base_address", "image_size", "action"),
    [
        (APP_BASE_ADDRESS, 1024, "erase"),
        (APP_BASE_ADDRESS, RA4M1_METADATA_ADDRESS - APP_BASE_ADDRESS, "erase"),
        (APP_BASE_ADDRESS, RA4M1_METADATA_ADDRESS - APP_BASE_ADDRESS + 1, "covered"),
        (0x8000, 1024, "keep"),
        (0x8000, RA4M1_METADATA_ADDRESS - 0x8000, "keep"),
        (0x8000, 0x38000, "covered"),
        (RA4M1_METADATA_ADDRESS, RA4M1_METADATA_SIZE, "covered"),
    ],
)
def test_app_flash_erases_the_metadata_block_only_at_the_default_address_unless_covered(
    base_address: int, image_size: int, action: Ra4m1MetadataAction
) -> None:
    assert ra4m1_metadata_action(base_address, image_size) == action


def _session_with_region(region: SimpleNamespace | None) -> SimpleNamespace:
    memory_map = SimpleNamespace(get_region_for_address=lambda address: region)
    return SimpleNamespace(target=SimpleNamespace(memory_map=memory_map))


def _flash_region(sector_size: int) -> SimpleNamespace:
    flash = SimpleNamespace(get_sector_info=lambda address: SimpleNamespace(size=sector_size))
    return SimpleNamespace(is_flash=True, flash=flash)


def test_metadata_sector_check_accepts_one_2kb_flash_sector() -> None:
    _check_metadata_sector(_session_with_region(_flash_region(RA4M1_METADATA_SIZE)))


@pytest.mark.parametrize(
    "region",
    [None, _flash_region(0x1000)],
    ids=["no-region", "4kb-sector"],
)
def test_metadata_sector_check_refuses_a_wrong_flash_geometry(
    region: SimpleNamespace | None,
) -> None:
    with pytest.raises(FlashFailedError):
        _check_metadata_sector(_session_with_region(region))


@pytest.mark.parametrize(
    ("base_address", "image_size"),
    [
        (0x0, 0x100),
        (APP_BASE_ADDRESS - 1, 0x100),
        (-0x4000, 0x100),
        (APP_BASE_ADDRESS, RA4M1_CODE_FLASH_END - APP_BASE_ADDRESS + 1),
        (APP_BASE_ADDRESS, 0),
    ],
    ids=["zero", "just-below-app-base", "negative", "past-code-flash-end", "empty-image"],
)
def test_check_app_range_refuses_an_image_outside_the_app_region(
    base_address: int, image_size: int
) -> None:
    with pytest.raises(AppRangeError):
        check_app_range(base_address, image_size)


def test_check_app_range_says_a_low_address_would_overwrite_the_bootloader() -> None:
    with pytest.raises(FlasherError, match="below 0x4000 would overwrite the bootloader"):
        check_app_range(0x0, 0x100)


def test_check_app_range_formats_a_negative_address_without_a_minus_in_hex() -> None:
    with pytest.raises(FlasherError) as raised:
        check_app_range(-0x4000, 0x100)
    assert "0x-" not in str(raised.value)


@pytest.mark.parametrize(
    ("base_address", "image_size"),
    [
        (APP_BASE_ADDRESS, 0x100),
        (0x8000, 0x100),
        (APP_BASE_ADDRESS, RA4M1_CODE_FLASH_END - APP_BASE_ADDRESS),
        (RA4M1_METADATA_ADDRESS, RA4M1_METADATA_SIZE),
    ],
    ids=[
        "default-base",
        "first-embassy-bootloader-base",
        "ends-exactly-at-code-flash-end",
        "issue-39-ff-bin",
    ],
)
def test_check_app_range_accepts_an_image_inside_the_app_region(
    base_address: int, image_size: int
) -> None:
    check_app_range(base_address, image_size)


@pytest.mark.parametrize(
    ("base_address", "image_size"),
    [
        (0x0, 16),
        (RA4M1_METADATA_ADDRESS, RA4M1_METADATA_SIZE + 1),
        (APP_BASE_ADDRESS, 0),
    ],
    ids=["below-app-base", "oversized", "empty"],
)
def test_flash_app_refuses_a_bad_address_before_choosing_a_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    base_address: int,
    image_size: int,
) -> None:
    def fail_if_called(*args: object, **kwargs: object) -> None:
        pytest.fail("flash_app reached the probe despite a bad app address")

    monkeypatch.setattr("esp_prog2_flasher.flasher._choose_raw", fail_if_called)
    image = tmp_path / "app.bin"
    image.write_bytes(bytes(image_size))
    logged: list[str] = []

    with pytest.raises(AppRangeError):
        flash_app(image, base_address=base_address, log=logged.append)
    assert logged == []


_METADATA_RANGE = (RA4M1_METADATA_ADDRESS, RA4M1_METADATA_ADDRESS + RA4M1_METADATA_SIZE)
_METADATA_ERASE = ("erase", "sector", [_METADATA_RANGE])


@pytest.mark.parametrize(
    ("base_address", "image_size", "after_program"),
    [
        (APP_BASE_ADDRESS, 1024, [_METADATA_ERASE]),
        (0x8000, 1024, []),
        (APP_BASE_ADDRESS, RA4M1_METADATA_ADDRESS - APP_BASE_ADDRESS + 1, []),
    ],
    ids=["default-base-erases", "0x8000-keeps", "image-reaches-the-block"],
)
def test_flash_app_programs_the_image_then_erases_the_metadata_block_only_when_it_should(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    base_address: int,
    image_size: int,
    after_program: list[tuple[object, ...]],
) -> None:
    events: list[tuple[object, ...]] = []

    class FakeProgrammer:
        def __init__(self, _session: object, chip_erase: str, **_kwargs: object) -> None:
            self.chip_erase = chip_erase

        def program(self, file: io.BytesIO, file_format: str, base_address: int) -> None:
            events.append(("program", file_format, base_address, file.read(), self.chip_erase))

    class FakeEraser:
        Mode = SimpleNamespace(SECTOR="sector")

        def __init__(self, _session: object, mode: str) -> None:
            self.mode = mode

        def erase(self, ranges: list[tuple[int, int]]) -> None:
            events.append(("erase", self.mode, list(ranges)))

    session = _session_with_region(_flash_region(RA4M1_METADATA_SIZE))
    session.open = session.close = lambda: None
    session.target.reset_and_halt = session.target.reset = lambda: None
    monkeypatch.setattr(flasher, "_choose_raw", lambda _id: SimpleNamespace(unique_id="fake"))
    monkeypatch.setattr(flasher, "_open_session", lambda _probe, _frequency: session)
    monkeypatch.setattr("pyocd.flash.file_programmer.FileProgrammer", FakeProgrammer)
    monkeypatch.setattr("pyocd.flash.eraser.FlashEraser", FakeEraser)
    image = tmp_path / "app.bin"
    data = bytes(index % 251 for index in range(image_size))
    image.write_bytes(data)
    logged: list[str] = []

    flash_app(image, base_address=base_address, log=logged.append)

    assert events == [("program", "bin", base_address, data, "sector"), *after_program]
    assert logged[0] == "Keeping the bootloader below 0x4000."


_SERIAL = "A7-000-IDU"


def _boot_hex(tmp_path: Path) -> Path:
    """A small bootloader image: four bytes at address 0."""
    image = tmp_path / "bootloader.hex"
    image.write_text(":0400000001020304F2\n:00000001FF\n", encoding="ascii")
    return image


def _fail_if_probed(*args: object, **kwargs: object) -> None:
    pytest.fail("flash reached the probe despite a serial it must refuse")


def test_flash_refuses_a_serial_without_a_config_block_before_choosing_a_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(flasher, "_choose_raw", _fail_if_probed)
    logged: list[str] = []

    with pytest.raises(SerialRefusedError, match="no block is written without a device") as refusal:
        flasher.flash(_boot_hex(tmp_path), serial=_SERIAL, log=logged.append)
    assert isinstance(refusal.value, FlasherError)
    assert _SERIAL not in str(refusal.value)  # the message ends up in the TUI's saved Recent runs
    assert str(refusal.value).endswith("or leave the serial out.")
    assert logged == []


def test_flash_refuses_to_clear_a_serial_without_a_config_block_before_choosing_a_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(flasher, "_choose_raw", _fail_if_probed)
    logged: list[str] = []

    with pytest.raises(SerialRefusedError, match="no block is written without a device") as refusal:
        flasher.flash(_boot_hex(tmp_path), clear_serial=True, log=logged.append)
    assert str(refusal.value).endswith("or do not clear the serial.")
    assert logged == []


def test_flash_refuses_a_serial_together_with_clearing_it_before_choosing_a_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(flasher, "_choose_raw", _fail_if_probed)
    logged: list[str] = []

    with pytest.raises(SerialRefusedError, match="give one or the other") as refusal:
        flasher.flash(
            _boot_hex(tmp_path),
            manufacturer=DEFAULT_MANUFACTURER,
            product="IDU Controller",
            serial=_SERIAL,
            clear_serial=True,
            log=logged.append,
        )
    assert _SERIAL not in str(refusal.value)
    assert logged == []


def test_flash_rejects_an_invalid_serial_before_choosing_a_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(flasher, "_choose_raw", _fail_if_probed)
    logged: list[str] = []

    with pytest.raises(InvalidNameError, match="serial"):
        flasher.flash(
            _boot_hex(tmp_path),
            manufacturer=DEFAULT_MANUFACTURER,
            product="IDU Controller",
            serial="A7-000-IDÜ",
            log=logged.append,
        )
    assert logged == []


_RECORD_ADDRESS = CONFIG_ADDRESS + SERIAL_RECORD_OFFSET
_ERASE_BLOCK_SIZE = 0x400
_BOARD_SERIAL = "B2-123-ODU"
_ACME_BLOCK = build_config_block("Acme", "Widget-1", 0x700, 0x701)
_GAP = b"\xff" * (SERIAL_RECORD_OFFSET - BLOCK_SIZE)
DataFlashAccess = tuple[str, int, int | bytes]


def _serial_record(serial: bytes, reserved: int = 0xFFFF) -> bytes:
    """A CRC-valid unit serial record built independently of the module, any bytes allowed."""
    body = struct.pack("<IBBH", 0xDF5E71A1, 1, len(serial), reserved) + serial.ljust(32, b"\xff")
    return body + struct.pack("<I", zlib.crc32(body))


def _fake_pyocd(
    monkeypatch: pytest.MonkeyPatch,
    on_board: bytes = b"",
    corrupt_at: int | None = None,
    fail_first_read: bool = False,
) -> list[DataFlashAccess]:
    """Fake pyOCD under flasher: the 1 KB config erase block, holding ``on_board`` at +0x100.

    Returns the list the data-flash accesses are appended to, in order: ("read", address,
    size) and ("write", address, the bytes given). A write replaces the whole erase block,
    as the bundled data-flash algorithm's 1 KB page does. ``corrupt_at`` flips the byte
    stored at that offset by every write; ``fail_first_read`` makes the first read a pyOCD
    transfer error.
    """
    from pyocd.core.exceptions import TransferError

    accesses: list[DataFlashAccess] = []
    erase_block = bytearray(b"\xff" * _ERASE_BLOCK_SIZE)
    erase_block[SERIAL_RECORD_OFFSET : SERIAL_RECORD_OFFSET + len(on_board)] = on_board

    class FakeProgrammer:
        def __init__(self, _session: object, **_kwargs: object) -> None:
            pass

        def program(self, _file: str) -> None:
            pass

    class FakeLoader:
        def __init__(self, _session: object, **_kwargs: object) -> None:
            pass

        def add_data(self, address: int, data: bytes) -> None:
            accesses.append(("write", address, bytes(data)))
            offset = address - CONFIG_ADDRESS
            erase_block[:] = b"\xff" * _ERASE_BLOCK_SIZE
            erase_block[offset : offset + len(data)] = data
            if corrupt_at is not None:
                erase_block[corrupt_at] ^= 0x01

        def commit(self) -> None:
            pass

    def read_memory_block8(address: int, size: int) -> list[int]:
        first = not [access for access in accesses if access[0] == "read"]
        accesses.append(("read", address, size))
        if fail_first_read and first:
            raise TransferError("fake SWD fault")
        offset = address - CONFIG_ADDRESS
        return list(erase_block[offset : offset + size])

    target = SimpleNamespace(
        reset_and_halt=lambda: None,
        reset=lambda: None,
        write_memory=lambda *_args, **_kwargs: None,
        read_memory_block8=read_memory_block8,
    )
    session = SimpleNamespace(open=lambda: None, close=lambda: None, target=target)
    monkeypatch.setattr(flasher, "_choose_raw", lambda _id: SimpleNamespace(unique_id="fake"))
    monkeypatch.setattr(flasher, "_open_session", lambda _probe, _frequency: session)
    monkeypatch.setattr("pyocd.flash.file_programmer.FileProgrammer", FakeProgrammer)
    monkeypatch.setattr("pyocd.flash.loader.FlashLoader", FakeLoader)
    return accesses


def _flash_acme(hex_path: Path, serial: str | None, clear_serial: bool = False) -> list[str]:
    """Run flasher.flash for "Acme"/"Widget-1" (see ``_ACME_BLOCK``); return the log lines."""
    logged: list[str] = []
    flasher.flash(
        hex_path,
        manufacturer="Acme",
        product="Widget-1",
        boot_cmd_id=0x700,
        boot_reply_id=0x701,
        serial=serial,
        clear_serial=clear_serial,
        log=logged.append,
    )
    return logged


def _config_accesses(image: bytes) -> list[DataFlashAccess]:
    """What every config write does: read the old record, write ``image``, read it back."""
    return [
        ("read", _RECORD_ADDRESS, SERIAL_RECORD_SIZE),
        ("write", CONFIG_ADDRESS, image),
        ("read", CONFIG_ADDRESS, len(image)),
    ]


@pytest.mark.parametrize("bundled", [False, True], ids=["another-image", "bundled-bootloader"])
def test_flash_writes_and_verifies_the_block_and_the_serial_record_in_one_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bundled: bool
) -> None:
    hex_path = flasher.find_default_hex() if bundled else _boot_hex(tmp_path)
    assert hex_path is not None
    accesses = _fake_pyocd(monkeypatch)

    logged = _flash_acme(hex_path, _SERIAL)

    image = _ACME_BLOCK + _GAP + build_serial_record(_SERIAL)
    assert len(image) == SERIAL_RECORD_OFFSET + SERIAL_RECORD_SIZE == 300
    assert accesses == _config_accesses(image)
    wrote = f"Writing DFU config block and unit serial record (300 bytes) @ 0x{CONFIG_ADDRESS:08X}"
    verified = "DFU config and unit serial record verified."
    # An older bootloader ignores the record, so the flash says who reports the serial.
    reported_by = logged[logged.index(verified) + 1]
    assert logged.index(wrote) < logged.index(verified)
    assert "unit serial is reported only by" in reported_by
    assert LAST_RA4M1_RELEASE_WITHOUT_SERIAL in reported_by
    assert not [line for line in logged if "on the board" in line]


@pytest.mark.parametrize("serial", [None, ""])
def test_flash_without_a_serial_on_a_board_without_one_writes_the_80_byte_block_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serial: str | None
) -> None:
    accesses = _fake_pyocd(monkeypatch)

    logged = _flash_acme(_boot_hex(tmp_path), serial)

    assert accesses == _config_accesses(_ACME_BLOCK)
    assert f"Writing DFU config block (80 bytes) @ 0x{CONFIG_ADDRESS:08X}" in logged
    assert "DFU config verified." in logged
    assert not [line for line in logged if "unit serial" in line]


@pytest.mark.parametrize("serial", [None, ""])
@pytest.mark.parametrize(
    ("on_board", "board_serial"),
    [
        (build_serial_record(_BOARD_SERIAL), _BOARD_SERIAL),
        # Records this tool would not write are still the board's serial: kept byte for byte.
        (_serial_record(b"rig, 7"), "rig, 7"),
        (_serial_record(_BOARD_SERIAL.encode(), reserved=0), _BOARD_SERIAL),
        # Quoted in the log, so neither can be read as "no serial".
        (_serial_record(b"none"), "none"),
        (_serial_record(b" rig 7 "), " rig 7 "),
    ],
    ids=["standard", "comma", "reserved-zero", "the-text-none", "outer-spaces"],
)
def test_flash_without_a_serial_keeps_the_one_already_on_the_board(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    serial: str | None,
    on_board: bytes,
    board_serial: str,
) -> None:
    accesses = _fake_pyocd(monkeypatch, on_board=on_board)

    logged = _flash_acme(_boot_hex(tmp_path), serial)

    # The old record is read before the write that erases it, then written back after the block.
    assert accesses == _config_accesses(_ACME_BLOCK + _GAP + on_board)
    kept = f'Keeping the unit serial already on the board: "{board_serial}"'
    wrote = f"Writing DFU config block and unit serial record (300 bytes) @ 0x{CONFIG_ADDRESS:08X}"
    assert logged.index(kept) < logged.index(wrote)
    assert "DFU config and unit serial record verified." in logged
    assert not [line for line in logged if "reported only by" in line or "replaces" in line]


@pytest.mark.parametrize(
    ("on_board", "replaced"),
    [(build_serial_record(_BOARD_SERIAL), True), (build_serial_record(_SERIAL), False)],
    ids=["another-serial", "the-same-serial"],
)
def test_flash_with_a_serial_replaces_the_one_already_on_the_board(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, on_board: bytes, replaced: bool
) -> None:
    accesses = _fake_pyocd(monkeypatch, on_board=on_board)

    logged = _flash_acme(_boot_hex(tmp_path), _SERIAL)

    assert accesses == _config_accesses(_ACME_BLOCK + _GAP + build_serial_record(_SERIAL))
    replaces = f'The new unit serial replaces the one already on the board: "{_BOARD_SERIAL}"'
    assert (replaces in logged) is replaced
    assert len([line for line in logged if "on the board" in line]) == int(replaced)


@pytest.mark.parametrize(
    "on_board",
    [
        pytest.param(b"\x00" * SERIAL_RECORD_SIZE, id="all-zero"),
        pytest.param(build_serial_record(_BOARD_SERIAL)[:-1] + b"\x00", id="bad-crc"),
        pytest.param(_serial_record(b""), id="serial-len-0"),
        pytest.param(_serial_record(b"B2\x1b123-ODU"), id="control-character"),
    ],
)
def test_flash_treats_an_invalid_record_on_the_board_as_no_serial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, on_board: bytes
) -> None:
    accesses = _fake_pyocd(monkeypatch, on_board=on_board)

    logged = _flash_acme(_boot_hex(tmp_path), None)

    assert accesses == _config_accesses(_ACME_BLOCK)
    assert not [line for line in logged if "unit serial" in line]


@pytest.mark.parametrize("serial", [None, _SERIAL])
def test_flash_goes_on_when_the_record_on_the_board_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serial: str | None
) -> None:
    on_board = build_serial_record(_BOARD_SERIAL)
    accesses = _fake_pyocd(monkeypatch, on_board=on_board, fail_first_read=True)

    logged = _flash_acme(_boot_hex(tmp_path), serial)

    image = _ACME_BLOCK + _GAP + build_serial_record(serial) if serial else _ACME_BLOCK
    assert accesses == _config_accesses(image)
    unread = "Could not read the unit serial record on the board: treating it as having none."
    assert logged.index(unread) < logged.index("Resetting target")
    assert logged[-1] == "Done."
    assert not [line for line in logged if _BOARD_SERIAL in line]


@pytest.mark.parametrize(
    "corrupt_at",
    [0x10, SERIAL_RECORD_OFFSET, SERIAL_RECORD_OFFSET + 0x08, SERIAL_RECORD_OFFSET + 0x2B],
    ids=["block", "record-magic", "record-serial", "record-crc"],
)
def test_flash_fails_on_a_readback_difference_without_showing_the_serial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, corrupt_at: int
) -> None:
    _fake_pyocd(monkeypatch, corrupt_at=corrupt_at)

    with pytest.raises(FlashFailedError) as failure:
        _flash_acme(_boot_hex(tmp_path), _SERIAL)

    # The message ends up in the TUI's saved Recent runs, so it names a place, never bytes.
    message = str(failure.value)
    assert message == (
        f"DFU config read-back mismatch at 0x{CONFIG_ADDRESS:08X}: first difference at "
        f"+0x{corrupt_at:X} (300 bytes written)"
    )
    for text in (message, repr(failure.value)):
        assert _SERIAL not in text
        assert _SERIAL.encode().hex() not in text.lower()


_ERASED_RECORD = b"\xff" * SERIAL_RECORD_SIZE
_CLEARING = "Clearing the unit serial record."


@pytest.mark.parametrize(
    ("on_board", "cleared"),
    [
        (
            build_serial_record(_BOARD_SERIAL),
            f'Removing the unit serial on the board: "{_BOARD_SERIAL}"',
        ),
        (_serial_record(b"none"), 'Removing the unit serial on the board: "none"'),
        (b"", _CLEARING),
        (build_serial_record(_BOARD_SERIAL)[:-1] + b"\x00", _CLEARING),
    ],
    ids=["standard", "the-text-none", "no-record", "bad-crc"],
)
def test_flash_clearing_the_serial_writes_the_block_and_an_erased_record_area(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, on_board: bytes, cleared: str
) -> None:
    accesses = _fake_pyocd(monkeypatch, on_board=on_board)

    logged = _flash_acme(_boot_hex(tmp_path), None, clear_serial=True)

    # The block as without the clear, then 0xFF through the record, all of it read back.
    assert accesses == _config_accesses(_ACME_BLOCK + _GAP + _ERASED_RECORD)
    wrote = (
        "Writing DFU config block and erased unit serial record (300 bytes) "
        f"@ 0x{CONFIG_ADDRESS:08X}"
    )
    assert logged.index(cleared) < logged.index(wrote)
    assert "DFU config verified, unit serial record erased." in logged
    assert "DFU config and unit serial record verified." not in logged
    assert not [line for line in logged if "Keeping" in line or "reported only by" in line]


def test_flash_clears_the_serial_when_the_record_on_the_board_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    on_board = build_serial_record(_BOARD_SERIAL)
    accesses = _fake_pyocd(monkeypatch, on_board=on_board, fail_first_read=True)

    logged = _flash_acme(_boot_hex(tmp_path), None, clear_serial=True)

    assert accesses == _config_accesses(_ACME_BLOCK + _GAP + _ERASED_RECORD)
    unread = "Could not read the unit serial record on the board: treating it as having none."
    assert logged.index(unread) < logged.index(_CLEARING)
    assert logged[-1] == "Done."
    assert not [line for line in logged if _BOARD_SERIAL in line]


def test_write_dfu_config_keeps_the_serial_already_on_the_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on_board = build_serial_record(_BOARD_SERIAL)
    accesses = _fake_pyocd(monkeypatch, on_board=on_board)
    logged: list[str] = []

    flasher.write_dfu_config("Acme", "Widget-1", log=logged.append)

    assert accesses == _config_accesses(build_config_block("Acme", "Widget-1") + _GAP + on_board)
    assert f'Keeping the unit serial already on the board: "{_BOARD_SERIAL}"' in logged


_CUSTOM_NODE_BLOCK = build_config_block(DEFAULT_MANUFACTURER, "My Node", 0x700, 0x701)


class SerialWrite(Protocol):
    """One cancfg write on ``fake``: a bundle folder, the serial, the list its log goes to."""

    def __call__(
        self,
        fake: FakeEsptool,
        tmp: Path,
        serial: str | None,
        logged: list[str],
        entry: DownloadModeEntry = ...,
        clear_serial: bool = ...,
    ) -> None: ...


def _provision_custom_node(
    fake: FakeEsptool,
    tmp: Path,
    serial: str | None,
    logged: list[str],
    entry: DownloadModeEntry = _port_as_is,
    clear_serial: bool = False,
) -> None:
    provision_node(
        _PORT,
        DEFAULT_MANUFACTURER,
        "My Node",
        0x700,
        0x701,
        serial=serial,
        clear_serial=clear_serial,
        enter_download_mode=entry,
        runner=fake,
        log=logged.append,
    )


def _provision_idu(
    fake: FakeEsptool,
    tmp: Path,
    serial: str | None,
    logged: list[str],
    entry: DownloadModeEntry = _port_as_is,
    clear_serial: bool = False,
) -> None:
    provision_node(
        _PORT,
        DEFAULT_MANUFACTURER,
        "SOLO IDU Controller",
        0x05,
        0x06,
        profile=_IDU,
        serial=serial,
        clear_serial=clear_serial,
        enter_download_mode=entry,
        runner=fake,
        log=logged.append,
    )


def _flash_solo_idu(
    fake: FakeEsptool,
    tmp: Path,
    serial: str | None,
    logged: list[str],
    entry: DownloadModeEntry = _port_as_is,
    clear_serial: bool = False,
) -> None:
    flash_solo(
        _IDU,
        _PORT,
        _make_bundle(tmp / "bundle"),
        serial=serial,
        clear_serial=clear_serial,
        enter_download_mode=entry,
        runner=fake,
        log=logged.append,
    )


# Each ESP32 path that writes cancfg, with the image it wrote at 0x11000 before the unit serial
# record existed: what it must still write without one, and all but the record with one.
_SERIAL_WRITES = pytest.mark.parametrize(
    ("write", "without_record"),
    [
        pytest.param(_provision_custom_node, _CUSTOM_NODE_BLOCK, id="provision-without-profile"),
        pytest.param(
            _provision_idu, _golden_cancfg("SOLO IDU Controller"), id="provision-with-profile"
        ),
        pytest.param(_flash_solo_idu, _golden_cancfg("SOLO IDU Controller"), id="flash-solo"),
    ],
)


def _with_record(without_record: bytes, record: bytes) -> bytes:
    """``without_record`` with ``record`` at +0x100, laid out here and not by the module.

    Bytes 0x00..0xFF are the old image's (0xFF where an 80-byte block ended, as the sector
    erase left them), and so is everything past the record.
    """
    head = without_record[:SERIAL_RECORD_OFFSET].ljust(SERIAL_RECORD_OFFSET, b"\xff")
    return head + record + without_record[_HEAD_SIZE:]


def _board_holding(at_record_offset: bytes, fake: FakeEsptool | None = None) -> FakeEsptool:
    """A board (``fake``, or a healthy one) whose cancfg is erased but for the bytes at +0x100."""
    fake = fake or FakeEsptool()
    fake.flash[0x11000] = b"\xff" * SERIAL_RECORD_OFFSET + at_record_offset
    return fake


def _head_read_failing(times: int) -> FakeEsptool:
    """A board whose first ``times`` reads of the start of cancfg fail."""
    return FakeEsptool(failing_read_size=_HEAD_SIZE, failing_reads=times)


def _serial_lines(logged: list[str]) -> list[str]:
    """The log lines about a unit serial, the ``Writing ...`` step line aside."""
    return [line for line in logged if "unit serial" in line and not line.startswith("Writing ")]


@_SERIAL_WRITES
def test_node_write_with_a_serial_adds_its_record_and_changes_no_other_byte(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    fake = FakeEsptool()
    logged: list[str] = []

    write(fake, tmp_path, _NODE_SERIAL, logged)

    assert fake.flash[0x11000] == _with_record(without_record, build_serial_record(_NODE_SERIAL))
    # An older updater ignores the record, so the write says who reports the serial.
    assert _serial_lines(logged) == [
        "The unit serial is reported by ESP32 updaters newer than "
        f"{LAST_ESP32_RELEASE_WITHOUT_SERIAL}; older ones ignore it."
    ]
    assert LAST_ESP32_RELEASE_WITHOUT_SERIAL == "c-cpp-esp32-v1.4.0"
    assert fake.calls[-1] == _RESET_COMMAND


@_SERIAL_WRITES
@pytest.mark.parametrize("serial", [None, ""])
def test_node_write_without_a_serial_on_a_blank_board_writes_what_it_always_wrote(
    tmp_path: Path, write: SerialWrite, without_record: bytes, serial: str | None
) -> None:
    fake = FakeEsptool()
    logged: list[str] = []

    write(fake, tmp_path, serial, logged)

    assert fake.flash[0x11000] == without_record
    assert _serial_lines(logged) == []
    # The read for a record to keep comes before anything is erased or written.
    changes = [i for i, call in enumerate(fake.calls) if call[6] in ("write-flash", "erase-region")]
    assert fake.calls.index(_READ_CANCFG_HEAD) < changes[0]


@_SERIAL_WRITES
@pytest.mark.parametrize(
    "on_board",
    [
        # What a stock app or another layout leaves there before cancfg exists.
        pytest.param(bytes(range(256)), id="stock-leftovers"),
        pytest.param(b"\x00" * SERIAL_RECORD_SIZE, id="all-zero"),
        pytest.param(build_serial_record(_BOARD_SERIAL)[:-1] + b"\x00", id="bad-crc"),
        pytest.param(_serial_record(b""), id="serial-len-0"),
        pytest.param(_serial_record(b"B2\x1b123-ODU"), id="control-character"),
    ],
)
def test_node_write_treats_an_invalid_record_on_the_board_as_no_serial(
    tmp_path: Path, write: SerialWrite, without_record: bytes, on_board: bytes
) -> None:
    fake = _board_holding(on_board)
    logged: list[str] = []

    write(fake, tmp_path, None, logged)

    assert fake.flash[0x11000] == without_record
    assert _serial_lines(logged) == []


@_SERIAL_WRITES
@pytest.mark.parametrize("serial", [None, ""])
@pytest.mark.parametrize(
    ("on_board", "board_serial"),
    [
        (build_serial_record(_BOARD_SERIAL), _BOARD_SERIAL),
        # Records this tool would not write are still the board's serial: kept byte for byte.
        (_serial_record(b"rig, 7"), "rig, 7"),
        (_serial_record(_BOARD_SERIAL.encode(), reserved=0), _BOARD_SERIAL),
        # Quoted in the log, so neither can be read as "no serial".
        (_serial_record(b"none"), "none"),
        (_serial_record(b" rig 7 "), " rig 7 "),
    ],
    ids=["standard", "comma", "reserved-zero", "the-text-none", "outer-spaces"],
)
def test_node_write_without_a_serial_keeps_the_one_already_on_the_board(
    tmp_path: Path,
    write: SerialWrite,
    without_record: bytes,
    serial: str | None,
    on_board: bytes,
    board_serial: str,
) -> None:
    fake = _board_holding(on_board)
    logged: list[str] = []

    write(fake, tmp_path, serial, logged)

    # The fake's write replaces the sector, so the record survives only if it was read first.
    assert fake.flash[0x11000] == _with_record(without_record, on_board)
    kept = f'Keeping the unit serial already on the board: "{board_serial}"'
    assert _serial_lines(logged) == [kept]


@_SERIAL_WRITES
@pytest.mark.parametrize(
    ("on_board", "replaced"),
    [(build_serial_record(_BOARD_SERIAL), True), (build_serial_record(_NODE_SERIAL), False)],
    ids=["another-serial", "the-same-serial"],
)
def test_node_write_with_a_serial_replaces_the_one_already_on_the_board(
    tmp_path: Path, write: SerialWrite, without_record: bytes, on_board: bytes, replaced: bool
) -> None:
    fake = _board_holding(on_board)
    logged: list[str] = []

    write(fake, tmp_path, _NODE_SERIAL, logged)

    assert fake.flash[0x11000] == _with_record(without_record, build_serial_record(_NODE_SERIAL))
    replaces = f'The new unit serial replaces the one already on the board: "{_BOARD_SERIAL}"'
    assert (replaces in logged) is replaced
    assert len([line for line in logged if "on the board" in line]) == int(replaced)


@_SERIAL_WRITES
@pytest.mark.parametrize(
    ("on_board", "cleared"),
    [
        (
            build_serial_record(_BOARD_SERIAL),
            f'Removing the unit serial on the board: "{_BOARD_SERIAL}"',
        ),
        (_serial_record(b" rig 7 "), 'Removing the unit serial on the board: " rig 7 "'),
        (b"", _CLEARING),
        (build_serial_record(_BOARD_SERIAL)[:-1] + b"\x00", _CLEARING),
        (bytes(range(256)), _CLEARING),
    ],
    ids=["standard", "outer-spaces", "no-record", "bad-crc", "stock-leftovers"],
)
def test_node_write_clearing_the_serial_leaves_the_record_area_erased(
    tmp_path: Path, write: SerialWrite, without_record: bytes, on_board: bytes, cleared: str
) -> None:
    fake = _board_holding(on_board)
    logged: list[str] = []

    write(fake, tmp_path, None, logged, clear_serial=True)

    # Block and profile as the path always wrote them, 0xFF through the record.
    assert fake.flash[0x11000] == _with_record(without_record, _ERASED_RECORD)
    assert _serial_lines(logged) == [cleared]
    read_back = [call for call in fake.calls if call[6] == "read-flash"][-1]
    assert int(read_back[8]) >= _HEAD_SIZE
    assert fake.calls[-1] == _RESET_COMMAND


# The two writes whose read of cancfg only looks for a unit serial to keep.
_SERIAL_ONLY_READS = pytest.mark.parametrize(
    ("write", "without_record"),
    [
        pytest.param(_provision_custom_node, _CUSTOM_NODE_BLOCK, id="provision-without-profile"),
        pytest.param(_flash_solo_idu, _golden_cancfg("SOLO IDU Controller"), id="flash-solo"),
    ],
)
_REREAD = "Could not read the unit serial record on the board; reading it once more."


@_SERIAL_ONLY_READS
def test_node_write_reads_the_record_again_after_one_failed_read_and_keeps_the_serial(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    on_board = build_serial_record(_BOARD_SERIAL)
    fake = _board_holding(on_board, _head_read_failing(times=1))
    logged: list[str] = []

    write(fake, tmp_path, None, logged)

    assert fake.flash[0x11000] == _with_record(without_record, on_board)
    kept = f'Keeping the unit serial already on the board: "{_BOARD_SERIAL}"'
    assert _serial_lines(logged) == [_REREAD, kept]
    first_write = next(i for i, call in enumerate(fake.calls) if call[6] == "write-flash")
    assert fake.calls[:first_write].count(_READ_CANCFG_HEAD) == 2
    assert fake.calls[-1] == _RESET_COMMAND


@_SERIAL_ONLY_READS
@pytest.mark.parametrize("serial", [None, ""])
def test_node_write_without_a_serial_stops_before_any_erase_when_the_record_cannot_be_read(
    tmp_path: Path, write: SerialWrite, without_record: bytes, serial: str | None
) -> None:
    # Writing on would erase a serial this run never saw: nothing is erased yet, so it stops.
    fake = _board_holding(build_serial_record(_BOARD_SERIAL), _head_read_failing(times=2))
    flash_before = dict(fake.flash)
    logged: list[str] = []

    with pytest.raises(FlashFailedError) as failure:
        write(fake, tmp_path, serial, logged)

    message = str(failure.value)
    assert message.startswith(
        "The unit serial record on the board could not be read, so a serial already on the "
        "board would be erased; nothing was erased or written. Rerun, give a unit serial "
        "(--serial) to write one regardless, or clear the serial (--clear-serial) to go on "
        "regardless. The read failed: esptool exited with code 1."
    )
    assert "Hold BOOT" in message  # the esptool failure's own guidance is kept
    assert fake.flash == flash_before
    assert not [call for call in fake.calls if call[6] in ("write-flash", "erase-region")]
    assert fake.calls[-2:] == [_READ_CANCFG_HEAD, _READ_CANCFG_HEAD]
    # Left as the other failures before the first erase leave it: in download mode, no reset.
    assert _RESET_COMMAND not in fake.calls
    assert _serial_lines(logged) == [_REREAD]
    for text in (message, repr(failure.value), *logged):
        assert _BOARD_SERIAL not in text


def test_flash_solo_stops_before_the_stock_migration_erase_when_the_record_cannot_be_read(
    tmp_path: Path,
) -> None:
    fake = _board_holding(build_serial_record(_BOARD_SERIAL), _head_read_failing(times=2))

    with pytest.raises(FlashFailedError, match="could not be read, so a serial already"):
        flash_solo(
            _IDU,
            _PORT,
            _make_bundle(tmp_path / "bundle"),
            migrate_stock=True,
            enter_download_mode=_port_as_is,
            runner=fake,
        )

    assert [call[6] for call in fake.calls] == ["read-flash", "read-flash"]


@_SERIAL_ONLY_READS
def test_node_write_with_a_serial_goes_on_with_a_warning_when_the_record_cannot_be_read(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    # The new serial replaces the record whatever it was, so the failed read costs nothing.
    fake = _board_holding(build_serial_record(_BOARD_SERIAL), _head_read_failing(times=2))
    logged: list[str] = []

    write(fake, tmp_path, _NODE_SERIAL, logged)

    assert fake.flash[0x11000] == _with_record(without_record, build_serial_record(_NODE_SERIAL))
    warning = (
        "WARNING: could not read the unit serial record on the board; the new unit serial "
        "is written regardless and replaces any serial already there"
    )
    assert [line for line in logged if "could not read" in line.lower()] == [_REREAD, warning]
    assert fake.calls[-1] == _RESET_COMMAND
    assert not [line for line in logged if _BOARD_SERIAL in line]


@_SERIAL_ONLY_READS
def test_node_write_clearing_the_serial_goes_on_with_a_warning_when_the_record_cannot_be_read(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    # The record is cleared whatever it was, so the failed read costs nothing.
    fake = _board_holding(build_serial_record(_BOARD_SERIAL), _head_read_failing(times=2))
    logged: list[str] = []

    write(fake, tmp_path, None, logged, clear_serial=True)

    assert fake.flash[0x11000] == _with_record(without_record, _ERASED_RECORD)
    warning = (
        "WARNING: could not read the unit serial record on the board; it is cleared regardless"
    )
    assert _serial_lines(logged) == [_REREAD, warning, _CLEARING]
    assert fake.calls[-1] == _RESET_COMMAND
    assert not [line for line in logged if _BOARD_SERIAL in line]


@_SERIAL_WRITES
def test_node_write_clearing_the_serial_and_failing_says_nothing_about_a_lost_one(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    fake = _board_holding(build_serial_record(_BOARD_SERIAL), FakeEsptool(failing="write-flash"))
    logged: list[str] = []

    with pytest.raises(FlashFailedError, match="exited with code 1") as raised:
        write(fake, tmp_path, None, logged, clear_serial=True)

    assert not [line for line in logged if "may be gone" in line]
    for text in (str(raised.value), repr(raised.value)):
        assert _BOARD_SERIAL not in text


@_SERIAL_WRITES
def test_node_write_refuses_a_serial_together_with_clearing_it_before_the_board_is_touched(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    fake = FakeEsptool()

    def entry(_port: str, _log: LogCallback | None) -> str:
        raise AssertionError("the board was moved to download mode")

    with pytest.raises(SerialRefusedError, match="give one or the other") as refusal:
        write(fake, tmp_path, _NODE_SERIAL, [], entry, clear_serial=True)

    assert _NODE_SERIAL not in str(refusal.value)
    assert fake.calls == []


_PROFILE_UNREAD = (
    "WARNING: the board-profile record on the board could not be read either; this write "
    "erases any one there (its TWAI pins and safe pin holds), and the updater will then use "
    "its defaults"
)


@pytest.mark.parametrize(
    ("serial", "clear_serial"), [(_NODE_SERIAL, False), (None, True)], ids=["serial", "clear"]
)
def test_provision_node_without_a_profile_warns_it_may_erase_a_profile_record_it_could_not_read(
    serial: str | None, clear_serial: bool
) -> None:
    fake = FakeEsptool(failing_read_size=_HEAD_SIZE, failing_reads=2)
    fake.flash[0x11000] = _golden_cancfg("SOLO ODU Controller", 2)
    logged: list[str] = []

    _provision_custom_node(fake, Path(), serial, logged, clear_serial=clear_serial)

    wrote = next(line for line in logged if line.startswith("Writing DFU config block"))
    assert logged.index(_PROFILE_UNREAD) < logged.index(wrote)
    assert _ERASES_PROFILE not in logged


def test_provision_node_names_the_erased_record_it_writes_when_clearing() -> None:
    fake = _board_holding(build_serial_record(_BOARD_SERIAL))
    logged: list[str] = []

    _provision_custom_node(fake, Path(), None, logged, clear_serial=True)

    assert "Writing DFU config block and erased unit serial record (300 bytes) @ 0x11000" in logged


def test_provision_node_with_a_profile_still_fails_when_cancfg_cannot_be_read() -> None:
    # That read also tells the node's record version, so guessing v1 could drop its safe holds.
    # It fails on the first failed read, with or without a new serial or a clear, as it always
    # did.
    for serial, clear_serial in ((None, False), (_NODE_SERIAL, False), (None, True)):
        fake = _board_holding(build_serial_record(_BOARD_SERIAL), _head_read_failing(times=1))

        with pytest.raises(FlashFailedError, match="^esptool exited with code 1"):
            _provision_idu(fake, Path(), serial, [], clear_serial=clear_serial)

        assert [call[6] for call in fake.calls] == ["read-flash", "read-flash"]


_ERASES_PROFILE = (
    "WARNING: this write erases the board-profile record on the board (its TWAI pins and safe "
    "pin holds); the updater will use its defaults"
)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("serial", [None, _NODE_SERIAL])
def test_provision_node_without_a_profile_warns_that_it_erases_a_board_profile_record(
    version: ProfileVersion, serial: str | None
) -> None:
    fake = FakeEsptool()
    fake.flash[0x11000] = _golden_cancfg("SOLO ODU Controller", version)
    logged: list[str] = []

    _provision_custom_node(fake, Path(), serial, logged)

    wrote = next(line for line in logged if line.startswith("Writing DFU config block"))
    assert logged.index(_ERASES_PROFILE) < logged.index(wrote)
    assert logged.count(_ERASES_PROFILE) == 1
    # What is written is what it always was: the block, and a record only with a serial.
    record = build_serial_record(serial) if serial else None
    expected = with_serial_record(_CUSTOM_NODE_BLOCK, record) if record else _CUSTOM_NODE_BLOCK
    assert fake.flash[0x11000] == expected


def test_provision_node_without_a_profile_keeps_the_serial_beside_a_profile_record_it_erases() -> (
    None
):
    on_board = build_serial_record(_BOARD_SERIAL)
    fake = FakeEsptool()
    fake.flash[0x11000] = _with_record(_golden_cancfg("SOLO ODU Controller", 2), on_board)
    logged: list[str] = []

    _provision_custom_node(fake, Path(), None, logged)

    assert _ERASES_PROFILE in logged
    assert fake.flash[0x11000] == with_serial_record(_CUSTOM_NODE_BLOCK, on_board)


@pytest.mark.parametrize(
    "on_board",
    [
        pytest.param(b"", id="blank-board"),
        pytest.param(_CUSTOM_NODE_BLOCK, id="block-only"),
        pytest.param(
            _golden_cancfg("SOLO ODU Controller", 2)[:0x60] + b"\x00" * 0x40, id="corrupt-record"
        ),
    ],
)
def test_provision_node_without_a_profile_does_not_warn_without_a_valid_profile_record(
    on_board: bytes,
) -> None:
    fake = FakeEsptool()
    fake.flash[0x11000] = on_board
    logged: list[str] = []

    _provision_custom_node(fake, Path(), None, logged)

    assert not [line for line in logged if "board-profile" in line]
    assert fake.flash[0x11000] == _CUSTOM_NODE_BLOCK


def test_provision_node_with_a_profile_never_warns_about_erasing_the_record() -> None:
    fake = FakeEsptool()
    fake.flash[0x11000] = _golden_cancfg("SOLO IDU Controller", 2)
    logged: list[str] = []

    _provision_idu(fake, Path(), None, logged)

    assert _ERASES_PROFILE not in logged


def _lost_serial_warning(serial: str) -> str:
    return (
        "WARNING: this write failed after its erase began, so the unit serial the board held "
        f'may be gone; rerun with --serial "{serial}" to write it back'
    )


@_SERIAL_WRITES
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param({"failing": "write-flash"}, id="write-fails"),
        pytest.param({"corrupt_reads": True, "corrupt_at": 0x10}, id="read-back-differs"),
    ],
)
def test_node_write_failing_after_its_erase_names_the_serial_it_was_keeping_in_the_log_only(
    tmp_path: Path, write: SerialWrite, without_record: bytes, failure: dict[str, object]
) -> None:
    fake = _board_holding(build_serial_record(_BOARD_SERIAL), FakeEsptool(**failure))  # type: ignore[arg-type]
    logged: list[str] = []

    with pytest.raises(FlashFailedError) as raised:
        write(fake, tmp_path, None, logged)

    assert logged[-1] == _lost_serial_warning(_BOARD_SERIAL)
    for text in (str(raised.value), repr(raised.value)):
        assert _BOARD_SERIAL not in text


def test_flash_solo_failing_at_the_stock_migration_erase_names_the_serial_it_was_keeping(
    tmp_path: Path,
) -> None:
    fake = _board_holding(build_serial_record(_BOARD_SERIAL), FakeEsptool(failing="erase-region"))
    logged: list[str] = []

    with pytest.raises(FlashFailedError, match="exited with code 1"):
        flash_solo(
            _IDU,
            _PORT,
            _make_bundle(tmp_path / "bundle"),
            migrate_stock=True,
            enter_download_mode=_port_as_is,
            runner=fake,
            log=logged.append,
        )

    assert logged[-1] == _lost_serial_warning(_BOARD_SERIAL)


@_SERIAL_WRITES
@pytest.mark.parametrize(
    ("on_board", "serial"),
    [
        pytest.param(build_serial_record(_BOARD_SERIAL), _NODE_SERIAL, id="a-new-serial-is-given"),
        pytest.param(b"", None, id="the-board-has-no-serial"),
    ],
)
def test_node_write_failing_with_no_kept_serial_at_stake_says_nothing_about_one(
    tmp_path: Path, write: SerialWrite, without_record: bytes, on_board: bytes, serial: str | None
) -> None:
    fake = _board_holding(on_board, FakeEsptool(failing="write-flash"))
    logged: list[str] = []

    with pytest.raises(FlashFailedError, match="exited with code 1"):
        write(fake, tmp_path, serial, logged)

    assert not [line for line in logged if "may be gone" in line]


def test_flash_solo_failing_at_the_app_after_cancfg_is_verified_does_not_say_the_serial_is_gone(
    tmp_path: Path,
) -> None:
    on_board = build_serial_record(_BOARD_SERIAL)

    class AppWriteFails(FakeEsptool):
        def __call__(
            self, args: list[str], progress: ProgressCallback | None, log: LogCallback | None
        ) -> int:
            if "app.bin" in " ".join(args):
                return 1
            return super().__call__(args, progress, log)

    fake = _board_holding(on_board, AppWriteFails())
    logged: list[str] = []

    with pytest.raises(FlashFailedError, match="exited with code 1"):
        flash_solo(
            _IDU,
            _PORT,
            _make_bundle(tmp_path / "bundle"),
            app=_app(tmp_path),
            enter_download_mode=_port_as_is,
            runner=fake,
            log=logged.append,
        )

    assert "cancfg verified." in logged
    assert fake.flash[0x11000] == _with_record(_golden_cancfg("SOLO IDU Controller"), on_board)
    assert not [line for line in logged if "may be gone" in line]


@pytest.mark.parametrize("held", [1, 2])
def test_provision_node_keeps_the_record_version_and_the_serial_from_one_read(
    held: ProfileVersion,
) -> None:
    on_board = build_serial_record(_BOARD_SERIAL)
    fake = FakeEsptool()
    fake.flash[0x11000] = _with_record(_golden_cancfg("SOLO ODU Controller", held), on_board)

    provision_node(
        _PORT,
        "Acme",
        "SOLO ODU Controller",
        0x03,
        0x04,
        profile=_ODU,
        enter_download_mode=_port_as_is,
        runner=fake,
    )

    renamed = build_cancfg_image(_ODU.config_block("Acme"), _ODU.record_for(held), held)
    assert fake.flash[0x11000] == _with_record(renamed, on_board)
    assert [call[6] for call in fake.calls[:-1]] == [
        "read-flash",
        "read-flash",
        "write-flash",
        "read-flash",
    ]


def test_flash_solo_keeps_the_serial_through_the_stock_migration_erase(tmp_path: Path) -> None:
    on_board = build_serial_record(_BOARD_SERIAL)
    fake = _board_holding(on_board)

    flash_solo(
        _IDU,
        _PORT,
        _make_bundle(tmp_path / "bundle"),
        migrate_stock=True,
        enter_download_mode=_port_as_is,
        runner=fake,
    )

    # The erase covers cancfg, so the record is back only because it was read before it.
    assert [call[6] for call in fake.calls[:2]] == ["read-flash", "erase-region"]
    assert fake.flash[0x11000] == _with_record(_golden_cancfg("SOLO IDU Controller"), on_board)


def _recording_entry(entered: list[list[str]], logged: list[str]) -> DownloadModeEntry:
    """A download-mode entry that records what was logged by the time it is called."""

    def entry(port: str, _log: LogCallback | None) -> str:
        entered.append(list(logged))
        return port

    return entry


@_SERIAL_WRITES
def test_node_write_rejects_an_invalid_serial_before_the_board_is_touched(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    # Entering download mode restarts a running board, so the serial is checked before it.
    fake = FakeEsptool()
    logged: list[str] = []
    entered: list[list[str]] = []

    with pytest.raises(InvalidNameError, match="serial must not contain a comma"):
        write(fake, tmp_path, "S3,001-IDU", logged, _recording_entry(entered, logged))

    assert entered == []
    assert fake.calls == []
    assert logged == []


@_SERIAL_WRITES
def test_node_write_says_who_reports_the_serial_before_the_board_is_touched(
    tmp_path: Path, write: SerialWrite, without_record: bytes
) -> None:
    serial = "S3-001-IDU".ljust(MAX_SERIAL_LEN, "X")
    logged: list[str] = []
    entered: list[list[str]] = []

    write(FakeEsptool(), tmp_path, serial, logged, _recording_entry(entered, logged))

    # Both lines depend on the new serial alone, so they come first and only once.
    (logged_at_entry,) = entered
    assert logged_at_entry == logged[:2]
    assert "reported by ESP32 updaters newer than" in logged[0]
    assert logged[1].startswith("WARNING: the unit serial has 32 characters")
    assert len([line for line in logged if "reported by" in line or "USB serial" in line]) == 2


@_SERIAL_WRITES
@pytest.mark.parametrize(
    "corrupt_at",
    [0x10, SERIAL_RECORD_OFFSET, SERIAL_RECORD_OFFSET + 0x08, SERIAL_RECORD_OFFSET + 0x2B],
    ids=["block", "record-magic", "record-serial", "record-crc"],
)
def test_node_write_fails_on_a_readback_difference_without_showing_the_serial(
    tmp_path: Path, write: SerialWrite, without_record: bytes, corrupt_at: int
) -> None:
    fake = FakeEsptool(corrupt_reads=True, corrupt_at=corrupt_at)

    with pytest.raises(FlashFailedError) as failure:
        write(fake, tmp_path, _NODE_SERIAL, [])

    # The message ends up in the TUI's saved Recent runs, so it names a place, never bytes.
    message = str(failure.value)
    assert f"read-back mismatch at 0x11000: first difference at +0x{corrupt_at:X} (" in message
    for text in (message, repr(failure.value)):
        assert _NODE_SERIAL not in text
        assert _NODE_SERIAL.encode().hex() not in text.lower()
    assert _RESET_COMMAND not in fake.calls


def test_provision_node_without_a_profile_writes_block_gap_and_record_as_300_bytes() -> None:
    fake = FakeEsptool()
    logged: list[str] = []

    _provision_custom_node(fake, Path(), _NODE_SERIAL, logged)

    image = with_serial_record(_CUSTOM_NODE_BLOCK, build_serial_record(_NODE_SERIAL))
    assert fake.flash[0x11000] == image
    assert len(image) == _HEAD_SIZE == 300
    assert "Writing DFU config block and unit serial record (300 bytes) @ 0x11000" in logged
    assert fake.calls[-2][-3:] == ["0x11000", "300", "read.bin"]


def test_provision_node_readback_mismatch_names_the_offset_and_the_size() -> None:
    fake = FakeEsptool(corrupt_reads=True, corrupt_at=0x4F)

    with pytest.raises(FlashFailedError) as failure:
        _provision_custom_node(fake, Path(), None, [])

    assert str(failure.value) == (
        "Node config read-back mismatch at 0x11000: first difference at +0x4F (80 bytes written)"
    )


@_SERIAL_WRITES
@pytest.mark.parametrize("length", [NODE_USB_SERIAL_MAX_LEN, MAX_SERIAL_LEN])
def test_node_write_warns_once_when_the_serial_is_longer_than_the_usb_string(
    tmp_path: Path, write: SerialWrite, without_record: bytes, length: int
) -> None:
    serial = "S3-001-IDU".ljust(length, "X")
    fake = FakeEsptool()
    logged: list[str] = []

    write(fake, tmp_path, serial, logged)

    # Written in full either way: only the USB string is short, CAN reports all of it.
    assert fake.flash[0x11000] == _with_record(without_record, build_serial_record(serial))
    warnings = [line for line in logged if "USB serial number" in line]
    if length <= NODE_USB_SERIAL_MAX_LEN:
        assert warnings == []
    else:
        assert warnings == [
            "WARNING: the unit serial has 32 characters and the updater's USB serial number "
            "carries only the first 31, so the last 1 character will be missing there; CAN "
            "reports all 32"
        ]
        assert length - NODE_USB_SERIAL_MAX_LEN == 1


@pytest.mark.parametrize(
    ("at_record_offset", "serial"),
    [
        pytest.param(build_serial_record(_NODE_SERIAL), _NODE_SERIAL, id="record"),
        pytest.param(_serial_record(b"rig, 7"), "rig, 7", id="record-this-tool-would-not-write"),
        pytest.param(b"", None, id="no-record"),
        pytest.param(build_serial_record(_NODE_SERIAL)[:-1] + b"\x00", None, id="corrupt-record"),
    ],
)
def test_read_node_config_decodes_the_unit_serial_in_the_same_read(
    at_record_offset: bytes, serial: str | None
) -> None:
    image = _golden_cancfg("SOLO ODU Controller", 2)
    if at_record_offset:
        image = _with_record(image, at_record_offset)
    fake = _node_with_cancfg(image)

    node = read_node_config(_PORT, enter_download_mode=_port_as_is, runner=fake)

    assert node.serial == serial
    assert node.config is not None and node.config.product == "SOLO ODU Controller"
    assert node.profile == _ODU.record
    assert [call[6] for call in fake.calls] == ["read-flash", "read-flash", "chip-id"]


# Pins release c-cpp-ra4m1-v1.3.0 of Embedded-CAN-Bootloaders: sha256 over the segment data in
# address order, so it holds whatever line endings the .hex file is checked out with.
BOOTLOADER_SEGMENTS = [(0x0, 0x3C8C), (0x01010018, 0x01010034)]
BOOTLOADER_DATA_SHA256 = "168db232c40d00485c0722f7a9a0b866c82e23a7178ba71498fdbab78b207ea9"


def test_default_bootloader_hex_resolves_to_bundled_file() -> None:
    path = flasher.find_default_hex()

    assert path is not None
    assert path.is_file()
    assert path.name == "bootloader-uno_r4.hex"


def test_bundled_bootloader_is_the_pinned_release_image() -> None:
    path = flasher.find_default_hex()
    assert path is not None
    image = IntelHex(str(path))

    segments = image.segments()
    assert segments == BOOTLOADER_SEGMENTS
    digest = hashlib.sha256()
    for start, end in segments:
        digest.update(image.tobinstr(start=start, end=end - 1))
    assert digest.hexdigest() == BOOTLOADER_DATA_SHA256


def test_bundled_bootloader_code_stays_below_the_app_base() -> None:
    path = flasher.find_default_hex()
    assert path is not None
    code_end = IntelHex(str(path)).segments()[0][1]

    assert code_end <= APP_BASE_ADDRESS

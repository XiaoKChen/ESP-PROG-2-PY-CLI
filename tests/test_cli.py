"""Tests for cli — argument handling that decides what is written to a board.

Covers:       --version printing the package version and exiting 0; --provision-node keeping a
              SOLO preset's board profile in the cancfg image, and writing the v2 block alone
              for any other product; --flash-app resolving --app-address to 0x4000 unless one
              is given (0x8000 for the first Embassy bootloader included); the removed --embassy
              flag being an unknown argument (exit 2, no flash); a refused app range
              exiting 2 with one line on stderr and no traceback; --app-address without
              --flash-app exiting 2 before any flash or detect; every --flash-solo board key
              (odu, idu, interaction) flashing its SOLO preset with --bundle, --app and
              --migrate-stock passed through, and an unknown board exiting 2.
Not covered:  argument parsing as a whole; esptool runs (tests/test_flasher.py).
See also:     src/esp_prog2_flasher/cli.py, src/esp_prog2_flasher/board_profile.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import pytest

from esp_prog2_flasher import __version__, cli, flasher
from esp_prog2_flasher.board_profile import SOLO_PROFILES
from esp_prog2_flasher.dfu_config import DEFAULT_MANUFACTURER, DfuConfig


def test_version_prints_the_package_version_and_exits_0(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli._build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"esp-prog2-flasher {__version__}\n"


def _provision(monkeypatch: pytest.MonkeyPatch, product: str) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(flasher, "provision_node", lambda *a, **kw: calls.append(kw))
    args = argparse.Namespace(
        port="COM9",
        manufacturer=DEFAULT_MANUFACTURER,
        product=product,
        boot_cmd_id=None,
        boot_reply_id=None,
    )
    cli._provision_node(args)
    assert len(calls) == 1
    return calls[0]


@pytest.mark.parametrize("product", list(SOLO_PROFILES))
def test_provision_node_keeps_the_solo_board_profile(
    monkeypatch: pytest.MonkeyPatch, product: str
) -> None:
    assert _provision(monkeypatch, product)["profile"] == SOLO_PROFILES[product]


def test_provision_node_writes_the_block_alone_for_other_products(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _provision(monkeypatch, "Some Other Board")["profile"] is None


def test_read_node_config_prints_the_block_and_the_board_profile(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    record = SOLO_PROFILES["SOLO ODU Controller"].record
    node = flasher.NodeConfig(DfuConfig(DEFAULT_MANUFACTURER, "SOLO ODU Controller", 3, 4), record)
    monkeypatch.setattr(flasher, "read_node_config", lambda *_a, **_k: node)
    cli._read_node_config("COM9")
    out = capsys.readouterr().out
    assert "Product:      SOLO ODU Controller" in out
    assert (
        "Board profile: TWAI tx GPIO4 rx GPIO5, 250 kbit/s, hold-LOW mask 0x1800E00060046, "
        "hold-HIGH mask 0x200000, I2C SDA GPIO8 SCL GPIO9 @ 0x2C: 0x30=0x00 0x40=0x00 "
        "0x50=0x00 0x60=0x00 0x70=0x00"
    ) in out


def test_read_node_config_says_when_there_is_no_board_profile(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        flasher, "read_node_config", lambda *_a, **_k: flasher.NodeConfig(None, None)
    )
    cli._read_node_config("COM9")
    out = capsys.readouterr().out
    assert "unprovisioned/invalid" in out
    assert "Board profile: no board profile (updater defaults: TWAI tx GPIO4" in out


@pytest.mark.parametrize(
    ("argv", "base_address"),
    [
        ([], flasher.APP_BASE_ADDRESS),
        (["--app-address", "0x9000"], 0x9000),
        (["--app-address", "0x8000"], 0x8000),
    ],
    ids=["default", "explicit", "first-embassy-bootloader"],
)
def test_flash_app_resolves_the_app_address(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
    base_address: int,
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(flasher, "flash_app", lambda *_a, **kw: calls.append(kw))
    image = tmp_path / "app.bin"
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", "--flash-app", str(image), *argv])
    cli.main()
    assert len(calls) == 1
    assert calls[0]["base_address"] == base_address


def test_the_removed_embassy_flag_is_an_unknown_argument_and_flashes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("hardware call reached")

    monkeypatch.setattr(flasher, "flash_app", fail)
    image = tmp_path / "app.bin"
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", "--flash-app", str(image), "--embassy"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "unrecognized arguments: --embassy" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["--flash", "--detect"])
def test_app_address_without_flash_app_exits_2_before_touching_hardware(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("hardware call reached")

    monkeypatch.setattr(flasher, "flash", fail)
    monkeypatch.setattr(flasher, "detect", fail)
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", mode, "--app-address", "0x8000"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert capsys.readouterr().err == "--app-address only applies with --flash-app.\n"


def test_flash_app_refusal_exits_2_with_one_line_and_no_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = tmp_path / "app.bin"
    image.write_bytes(b"\x00\x01")
    monkeypatch.setattr(
        sys, "argv", ["esp-prog2-flasher", "--flash-app", str(image), "--app-address", "0x0"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("Application flash refused: Refusing app address 0x0")
    assert "Traceback" not in err


def test_every_solo_board_names_a_preset() -> None:
    assert set(cli.SOLO_BOARDS.values()) == set(SOLO_PROFILES)


@pytest.mark.parametrize(
    ("board", "product"),
    [
        ("odu", "SOLO ODU Controller"),
        ("idu", "SOLO IDU Controller"),
        ("interaction", "SOLO IDU Interaction"),
    ],
)
def test_flash_solo_board_choice_flashes_its_preset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, board: str, product: str
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(flasher, "flash_solo", lambda *a, **kw: calls.append((a, kw)))
    app = tmp_path / "firmware.bin"
    argv = ["--flash-solo", board, "--port", "COM9", "--bundle", str(tmp_path)]
    argv += ["--migrate-stock", "--app", str(app)]
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", *argv])
    cli.main()
    assert len(calls) == 1
    (profile, port, bundle_dir), kwargs = calls[0]
    assert profile == SOLO_PROFILES[product]
    assert (port, bundle_dir) == ("COM9", tmp_path)
    assert (kwargs["app"], kwargs["migrate_stock"]) == (app, True)


def test_flash_solo_rejects_an_unknown_board(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli._build_parser().parse_args(["--flash-solo", "display"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "invalid choice" in err
    assert all(board in err for board in cli.SOLO_BOARDS)

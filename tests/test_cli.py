"""Tests for cli — argument handling that decides what is written to a board.

Covers:       --version printing the package version and exiting 0; --provision-node keeping a
              SOLO preset's board profile in the cancfg image, and writing the v2 block alone
              for any other product; --flash-app resolving --app-address to 0x4000 unless one
              is given (0x8000 for the first Embassy bootloader included); the removed --embassy
              flag being an unknown argument (exit 2, no flash); a refused app range
              exiting 2 with one line on stderr and no traceback; --app-address without
              --flash-app exiting 2 before any flash or detect; every --flash-solo board key
              (odu, idu, interaction) flashing its SOLO preset with --bundle, --app and
              --migrate-stock passed through, and an unknown board exiting 2; --serial
              reaching flasher.flash with --flash and a device, its off-scheme warning (still
              flashing), an empty one meaning none, and its refusals (exit 2, nothing flashed):
              without --flash, with --flash plus a flag that runs instead of it (--list,
              --detect, --update-probe-fw, --flash-app, --flash-psoc6, --flash-probe), with a
              node flag or --flash-solo, with no device, and as invalid text (too long,
              non-ASCII, a space at either end, spaces only, a comma); the bundled bootloader
              taking a serial; the interactive serial prompt after a picked device (its
              answer stripped, end-of-input meaning none, a comma refused), and no prompt
              after "keep bootloader default", with --product or with --serial.
Not covered:  argument parsing as a whole; esptool runs (tests/test_flasher.py).
See also:     src/esp_prog2_flasher/cli.py, src/esp_prog2_flasher/board_profile.py
"""

from __future__ import annotations

import argparse
import builtins
import io
import sys
from pathlib import Path
from typing import Any

import pytest

from esp_prog2_flasher import __version__, cli, flasher
from esp_prog2_flasher.board_profile import SOLO_PROFILES
from esp_prog2_flasher.dfu_config import DEFAULT_MANUFACTURER, DEVICE_NAMES, DfuConfig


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


SERIAL = "A7-1000-IDU"
# An answer that ends the input instead: Ctrl+Z (Windows) or Ctrl+D at the prompt.
END_OF_INPUT = "\x04"


def _fail_if_called(*_a: object, **_k: object) -> None:
    raise AssertionError("hardware call reached")


def _run_flash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
    answers: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Run ``--flash --hex <an image> argv``; return flasher.flash's kwargs per call.

    ``answers`` makes stdin a terminal whose prompts are answered in order (one too many
    prompts fails the test, and ``END_OF_INPUT`` raises EOFError); without it stdin is not a
    terminal and a prompt fails the test.
    """
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(flasher, "flash", lambda *_a, **kw: calls.append(kw))
    stdin = io.StringIO()
    monkeypatch.setattr(stdin, "isatty", lambda: answers is not None)
    monkeypatch.setattr(sys, "stdin", stdin)
    pending = iter(answers or [])

    def answer(_prompt: str = "") -> str:
        reply = next(pending)
        if reply == END_OF_INPUT:
            raise EOFError
        return reply

    monkeypatch.setattr(builtins, "input", answer)
    image = tmp_path / "bootloader.hex"
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", "--flash", "--hex", str(image), *argv])
    cli.main()
    assert list(pending) == []
    return calls


def test_flash_passes_a_serial_in_the_standard_form_without_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _run_flash(monkeypatch, tmp_path, ["--product", "IDU Controller", "--serial", SERIAL])
    assert [call["serial"] for call in calls] == [SERIAL]
    assert calls[0]["product"] == "IDU Controller"
    assert capsys.readouterr().err == ""


def test_flash_warns_about_an_off_scheme_serial_and_still_flashes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _run_flash(monkeypatch, tmp_path, ["--product", "IDU Controller", "--serial", "rig 7"])
    assert [call["serial"] for call in calls] == ["rig 7"]
    assert capsys.readouterr().err == (
        "Warning: serial 'rig 7' is not in the standard form (like A7-1000-IDU); "
        "writing it as given.\n"
    )


@pytest.mark.parametrize("argv", [[], ["--serial", ""]], ids=["no-serial", "empty-serial"])
def test_flash_without_a_serial_passes_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]
) -> None:
    calls = _run_flash(monkeypatch, tmp_path, ["--product", "IDU Controller", *argv])
    assert [call["serial"] for call in calls] == [None]


def test_an_empty_serial_needs_no_device(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _run_flash(monkeypatch, tmp_path, ["--serial", ""])
    assert [(call["product"], call["serial"]) for call in calls] == [(None, None)]


def _runs_instead(flag: str) -> str:
    return (
        f"--serial would not be written: {flag} runs instead of --flash when both are given. "
        f"Run --flash and --serial without {flag}.\n"
    )


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ([], "--serial only applies with --flash.\n"),
        (["--detect"], "--serial only applies with --flash.\n"),
        (["--flash-app", "app.bin"], "--serial only applies with --flash.\n"),
        # main() acts on each of these before --flash and returns, so --flash never runs.
        (["--flash", "--list"], _runs_instead("--list")),
        (["--flash", "--detect"], _runs_instead("--detect")),
        (["--flash", "--update-probe-fw"], _runs_instead("--update-probe-fw")),
        (["--flash", "--flash-app", "app.bin"], _runs_instead("--flash-app")),
        (["--flash", "--flash-psoc6"], _runs_instead("--flash-psoc6")),
        (["--flash", "--flash-probe"], _runs_instead("--flash-probe")),
        # With several, the one named is the one that would run.
        (["--flash", "--flash-probe", "--detect"], _runs_instead("--detect")),
    ],
    ids=[
        "no-mode",
        "detect",
        "flash-app",
        "flash-and-list",
        "flash-and-detect",
        "flash-and-update-probe-fw",
        "flash-and-flash-app",
        "flash-and-flash-psoc6",
        "flash-and-flash-probe",
        "flash-and-two-others",
    ],
)
def test_serial_that_no_flash_would_write_exits_2_before_touching_hardware(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: list[str],
    error: str,
) -> None:
    for name in (
        "flash",
        "list_probes",
        "detect",
        "download_probe_firmware",
        "flash_app",
        "flash_psoc6",
        "flash_probe",
        "find_probe_serial",
    ):
        monkeypatch.setattr(flasher, name, _fail_if_called)
    argv = [*mode, "--product", "IDU Controller", "--serial", SERIAL]
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert capsys.readouterr().err == error


def test_an_empty_serial_does_not_refuse_a_flag_that_runs_instead_of_flash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # --serial "" asks for nothing to be written, so there is nothing to lose.
    monkeypatch.setattr(flasher, "flash", _fail_if_called)
    detected = flasher.DetectResult(flasher.TargetState.CONNECTED_BLANK, "RA4M1 blank (test)")
    monkeypatch.setattr(flasher, "detect", lambda **_kwargs: detected)
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", "--flash", "--detect", "--serial", ""])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert capsys.readouterr().out == "RA4M1 blank (test)\n"


@pytest.mark.parametrize(
    "mode",
    [
        ["--provision-node", "--product", "IDU Radar"],
        ["--read-node-config"],
        ["--flash-solo", "odu"],
        ["--flash", "--provision-node", "--product", "IDU Radar"],
    ],
    ids=["provision-node", "read-node-config", "flash-solo", "flash-and-provision-node"],
)
def test_serial_with_an_esp32_flag_exits_2_before_touching_the_board(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: list[str]
) -> None:
    for name in ("flash", "provision_node", "read_node_config", "flash_solo", "fetch_solo_bundle"):
        monkeypatch.setattr(flasher, name, _fail_if_called)
    argv = [*mode, "--port", "COM9", "--serial", SERIAL]
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert capsys.readouterr().err == (
        "--serial is only written by --flash (RA4M1) for now: writing the unit serial "
        "record to an ESP32-S3 board's cancfg partition is not supported yet.\n"
    )


def test_serial_without_a_device_exits_2_and_flashes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        _run_flash(monkeypatch, tmp_path, ["--serial", SERIAL])
    assert exc.value.code == 2
    assert capsys.readouterr().err == (
        "--serial requires a device (--product): the serial is only written together "
        "with the config block, and no block is written without a device.\n"
    )


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ("x" * 33, "serial must be at most 32 characters, got 33"),
        ("A7-000-IDÜ", "serial must be printable ASCII"),
        (" A7-000-IDU", "serial must not start or end with a space"),
        ("A7-000-IDU ", "serial must not start or end with a space"),
        ("   ", "serial must not start or end with a space"),
        ("A7,000-IDU", "serial must not contain a comma"),
    ],
    ids=["too-long", "non-ascii", "leading-space", "trailing-space", "spaces-only", "comma"],
)
def test_an_invalid_serial_is_an_argument_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad: str,
    reason: str,
) -> None:
    with pytest.raises(SystemExit) as exc:
        _run_flash(monkeypatch, tmp_path, ["--product", "IDU Controller", "--serial", bad])
    assert exc.value.code == 2
    assert f"argument --serial: {reason}" in capsys.readouterr().err


def test_serial_goes_with_the_bundled_bootloader_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An older bootloader ignores the serial record, so no --hex is needed to write one.
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(flasher, "flash", lambda *a, **kw: calls.append((a, kw)))
    argv = ["--flash", "--product", "IDU Controller", "--serial", SERIAL]
    monkeypatch.setattr(sys, "argv", ["esp-prog2-flasher", *argv])
    cli.main()
    assert len(calls) == 1
    (hex_path,), kwargs = calls[0]
    assert hex_path == flasher.find_default_hex()
    assert kwargs["serial"] == SERIAL
    assert capsys.readouterr().err == ""


def test_a_device_picked_at_the_prompt_is_asked_for_its_serial_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Manufacturer (blank = default), device 1, then the serial.
    calls = _run_flash(monkeypatch, tmp_path, [], answers=["", "1", f" {SERIAL} "])
    assert [(call["product"], call["serial"]) for call in calls] == [(DEVICE_NAMES[0], SERIAL)]


def test_a_blank_answer_to_the_serial_prompt_means_no_serial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _run_flash(monkeypatch, tmp_path, [], answers=["", "1", ""])
    assert [(call["product"], call["serial"]) for call in calls] == [(DEVICE_NAMES[0], None)]


def test_end_of_input_at_the_serial_prompt_means_no_serial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Ctrl+Z / Ctrl+D: the device already picked is still flashed, without a traceback.
    calls = _run_flash(monkeypatch, tmp_path, [], answers=["", "1", END_OF_INPUT])
    assert [(call["product"], call["serial"]) for call in calls] == [(DEVICE_NAMES[0], None)]
    assert capsys.readouterr().err == ""


def test_keeping_the_bootloader_default_asks_for_no_serial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Manufacturer, then a blank device choice: nothing more may be asked.
    calls = _run_flash(monkeypatch, tmp_path, [], answers=["", ""])
    assert [(call["product"], call["serial"]) for call in calls] == [(None, None)]


@pytest.mark.parametrize(
    ("argv", "answers", "serial"),
    [
        (["--product", "IDU Controller"], [], None),
        (["--serial", SERIAL], ["", "1"], SERIAL),
        (["--serial", ""], ["", "1"], None),
    ],
    ids=["product-given", "serial-given", "empty-serial-given"],
)
def test_the_serial_prompt_is_skipped_when_the_device_or_the_serial_was_given(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
    answers: list[str],
    serial: str | None,
) -> None:
    calls = _run_flash(monkeypatch, tmp_path, argv, answers=answers)
    assert [call["serial"] for call in calls] == [serial]


def test_an_invalid_answer_to_the_serial_prompt_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        _run_flash(monkeypatch, tmp_path, [], answers=["", "1", "x" * 33])
    assert exc.value.code == 2
    assert capsys.readouterr().err.startswith("Invalid serial: serial must be at most 32")


def test_a_comma_in_the_answer_to_the_serial_prompt_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        _run_flash(monkeypatch, tmp_path, [], answers=["", "1", "A7,000-IDU"])
    assert exc.value.code == 2
    assert capsys.readouterr().err.startswith("Invalid serial: serial must not contain a comma")


def test_flash_solo_rejects_an_unknown_board(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli._build_parser().parse_args(["--flash-solo", "display"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "invalid choice" in err
    assert all(board in err for board in cli.SOLO_BOARDS)

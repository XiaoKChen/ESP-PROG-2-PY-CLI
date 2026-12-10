"""Tests for app and tui/ — the dashboard TUI driven headlessly with App.run_test() and key presses.

Every hardware seam (flasher.detect/detect_psoc6, find_probe_serial, list_serial_ports and the
flash/provision/read calls) is replaced with a fake, so no probe or board is touched. Each
test runs its pilot coroutine with asyncio.run, so no pytest async plugin is needed.

Covers:       mounting at 80x24 and 120x40 with every panel and every target's details on
              screen, the details pane hidden below 80 columns; type-to-filter and esc; letters
              never acting on the dashboard; the "/" popup listing only valid commands, running
              one, and "no shortcut"; the Interaction's details showing "migrate on"; the
              SOLO flash wizard (n/esc cancel, y flashes like
              cli.py's --flash-solo), provision and read config like --provision-node and
              --read-node-config; the SOLO unit serial (asked blank as the last step of the
              flash and provision wizards with the ESP32 example, on their confirm
              summaries, in the log and in the flasher.flash_solo / provision_node call,
              never in Settings or the state file and never prefilled on the next run; the
              confirm row noting what USB cuts off a serial over 31 characters; a config
              read showing the board's serial, quoted, in the status line and the log, its
              saved result just saying "set" and never the serial or a pointer to the log);
              the RA4M1 bootloader wizard with a known and a custom device;
              its unit serial (asked after the manufacturer only with a device, validated,
              blank = none with the confirm row saying the board's is kept, on the confirm
              summary with an off-scheme note, in the log and in the flasher.flash call, never
              in Settings or the state file, also not after a flash whose read-back failed
              (the real flasher.flash over a faked pyOCD), never prefilled on the next flash,
              and absent from the config-block edit flow);
              the RA4M1 app flash confirm's Metadata row (erase, covered) on one line of
              the 80x24 confirm pane, its Refused row (no Address or Metadata, no y hint, y
              ignored, n closes) for an image outside the bootloader's app range, the app
              flow having the image as its only step, and the app wizard's y flashing that
              image at the default base;
              shift+tab and "/" typed into a field; the browser's filter and pick; a finished
              run's Recent row and status; the help table built from the command table; the
              busy guard; ctrl+c; the terminal theme choice; the saved state (restore on launch,
              saves as things change, a Recent row and recent files surviving a restart, corrupt,
              newer and vanished-path handling, a saved Embassy setting's notice shown once
              beside a vanished-path notice and kept whole in the log, the forget command and
              no_state).
Not covered:  the flasher calls themselves (tests/test_flasher.py, tests/test_psoc6.py), the
              Windows drive list, spinner animation and exact colours.
See also:     src/esp_prog2_flasher/app.py, src/esp_prog2_flasher/tui/
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.cells import cell_len
from textual.pilot import Pilot
from textual.widgets import RichLog

from esp_prog2_flasher import flasher
from esp_prog2_flasher.app import FlasherApp
from esp_prog2_flasher.board_profile import SOLO_PROFILES
from esp_prog2_flasher.dfu_config import DEFAULT_MANUFACTURER, DEVICE_CAN_IDS, DfuConfig
from esp_prog2_flasher.flasher import DetectResult, TargetState
from esp_prog2_flasher.tui import flows, state
from esp_prog2_flasher.tui.browser import BrowserScreen
from esp_prog2_flasher.tui.commands import (
    BROWSER_COMMANDS,
    DASHBOARD_COMMANDS,
    GLOBAL_COMMANDS,
    help_rows,
)
from esp_prog2_flasher.tui.flows import AppFlashJob, Settings, target_fields
from esp_prog2_flasher.tui.screens import CommandPopup, DashboardScreen, HelpScreen, RunScreen
from esp_prog2_flasher.tui.targets import SOLO_TARGETS, RecentRun
from esp_prog2_flasher.tui.theme import DARK_THEME_NAME, LIGHT_THEME_NAME, theme_name_for_terminal
from esp_prog2_flasher.tui.widgets import ChromeState, DetailsView, FilterList, StatusLine
from esp_prog2_flasher.tui.wizard import ChoiceStep, TextStep, WizardScreen, WizardSpec

AppTest = Callable[[FlasherApp, Pilot[None]], Awaitable[None]]
SOLO_PORT = "COM9"
BRIDGE_PORT = "COM3"
PORTS = [
    flasher.SerialPortInfo(BRIDGE_PORT, "USB Serial", flasher.ESP_PROG_VID, flasher.ESP_PROG_PID),
    flasher.SerialPortInfo(SOLO_PORT, "USB Serial", flasher.ESP_PROG_VID, 0x1001),
]
COMMAND_LETTERS = "dfepbamnrglcq"


@pytest.fixture(autouse=True)
def hermetic_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the default state file into tmp_path so no test touches the user's config dir."""
    path = tmp_path / "default-config" / "state.json"
    monkeypatch.setattr(state, "default_state_path", lambda: path)
    return path


@pytest.fixture(autouse=True)
def no_hardware(monkeypatch: pytest.MonkeyPatch) -> None:
    no_probe = DetectResult(TargetState.NO_PROBE, "no probe (test)")
    monkeypatch.setattr(flasher, "detect", lambda **_: no_probe)
    monkeypatch.setattr(flasher, "detect_psoc6", lambda **_: no_probe)
    monkeypatch.setattr(flasher, "find_probe_serial", lambda: None)
    monkeypatch.setattr(flasher, "list_serial_ports", lambda: PORTS)


def run_app(test: AppTest, size: tuple[int, int] = (80, 24), app: FlasherApp | None = None) -> None:
    async def main() -> None:
        flasher_app = app or FlasherApp()
        async with flasher_app.run_test(size=size) as pilot:
            await pilot.pause()
            await test(flasher_app, pilot)
            await flasher_app.workers.wait_for_complete()

    asyncio.run(main())


def record_calls(monkeypatch: pytest.MonkeyPatch, name: str) -> list[tuple[object, ...]]:
    """Replace ``flasher.<name>`` with a recorder of (args..., kwargs) tuples."""
    calls: list[tuple[object, ...]] = []

    def fake(*args: object, **kwargs: object) -> None:
        calls.append((*args, kwargs))

    monkeypatch.setattr(flasher, name, fake)
    return calls


def detect_ra4m1(monkeypatch: pytest.MonkeyPatch) -> None:
    connected = DetectResult(TargetState.CONNECTED_BLANK, "RA4M1 blank (test)")
    monkeypatch.setattr(flasher, "detect", lambda **_: connected)


def target_list(app: FlasherApp) -> FilterList:
    return app.screen.query_one(FilterList)


def status_text(app: FlasherApp) -> str:
    return str(app.screen.query_one(StatusLine).render())


async def type_text(pilot: Pilot[None], text: str) -> None:
    await pilot.press(*("space" if char == " " else char for char in text))


async def settle(app: FlasherApp, pilot: Pilot[None]) -> None:
    await app.workers.wait_for_complete()
    await pilot.pause()


def wizard(app: FlasherApp) -> WizardScreen:
    assert isinstance(app.screen, WizardScreen)
    return app.screen


def _solo_bundle_settings(bundle: str, tmp_path: Path) -> Settings:
    """``folder`` is a bundle folder without a manifest, ``folder:X.Y.Z`` one at that version."""
    if bundle.startswith("folder"):
        folder = tmp_path / "esp32s3-can-updater-x"
        folder.mkdir()
        if ":" in bundle:
            manifest = {"version": bundle.partition(":")[2]}
            (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return replace(Settings(), solo_bundle_dir=str(folder))
    return replace(Settings(), solo_tag=bundle)


# Every way the ODU's rows can grow: the default release (record v1), a release and a folder
# with record v2 (holds and I2C), a folder on v1, and a tag or folder that names no version.
@pytest.mark.parametrize(
    "bundle",
    ["c-cpp-esp32-v1.2.1", "c-cpp-esp32-v1.3.0", "folder:1.3.0", "folder:1.2.1", "v9", "folder"],
)
@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_dashboard_mounts_with_every_details_pane_on_screen(
    size: tuple[int, int], bundle: str, tmp_path: Path
) -> None:
    state_file = tmp_path / "state.json"
    save(state_file, settings=_solo_bundle_settings(bundle, tmp_path))

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        screen = app.screen
        assert isinstance(screen, DashboardScreen)
        for selector in ("HeaderLine", "#targets", "#details", "StatusLine", "FooterHints"):
            region = screen.query_one(selector).region
            assert region.area > 0, selector
            assert screen.region.contains_region(region), selector
        details = screen.query_one("#details")
        target_keys = [row.key for row in target_list(app).rows if row.key.startswith("t:")]
        assert len(target_keys) == 4 + len(SOLO_PROFILES)
        for key in target_keys:
            target_list(app).select_key(key)
            screen.rebuild()
            await pilot.pause()
            content = screen.query_one(DetailsView).outer_size.height
            assert content <= details.content_size.height, key

    run_app(check, size, FlasherApp(state_path=state_file))


_ODU_V2_ROWS = {"Holds": "10 LOW · GPIO21 HIGH", "I2C": "0x2C: 5 writes"}


@pytest.mark.parametrize(
    ("bundle", "expected"),
    [
        (
            "c-cpp-esp32-v1.2.1",
            {
                "Record": "v1 · TWAI 4/5 @ 250k",
                "Holds": "none (v2 needs ≥ 1.3.0)",
                "Bundle": "c-cpp-esp32-v1.2.1",
            },
        ),
        ("c-cpp-esp32-v1.3.0", {"Record": "v2 · TWAI 4/5 @ 250k", **_ODU_V2_ROWS}),
        ("folder:1.3.0", {"Record": "v2 · TWAI 4/5 @ 250k", **_ODU_V2_ROWS}),
        ("folder:1.2.1", {"Record": "v1 · TWAI 4/5 @ 250k"}),
        ("folder", {"Record": "v? · TWAI 4/5 @ 250k", "Note": "v2 needs bundle ≥ 1.3.0"}),
        ("v9", {"Record": "v? · TWAI 4/5 @ 250k", "Note": "v2 needs bundle ≥ 1.3.0"}),
    ],
)
def test_odu_details_show_the_record_the_bundle_writes(
    bundle: str, expected: dict[str, str], tmp_path: Path
) -> None:
    odu = next(t for t in SOLO_TARGETS if t.product == "SOLO ODU Controller")
    fields = dict(target_fields(odu, _solo_bundle_settings(bundle, tmp_path), None))
    assert {key: fields.get(key) for key in expected} == expected
    assert fields["Layout"] == "node-4MB · 0x03 / 0x04"
    if expected["Record"].startswith("v1"):
        assert "I2C" not in fields and "Note" not in fields
    if expected["Record"].startswith("v?"):
        assert "Holds" not in fields and "I2C" not in fields


def test_idu_details_keep_its_holds_when_the_bundle_cannot_say(tmp_path: Path) -> None:
    idu = next(t for t in SOLO_TARGETS if t.product == "SOLO IDU Controller")
    fields = dict(target_fields(idu, _solo_bundle_settings("folder", tmp_path), None))
    assert (fields["Record"], fields["Holds"]) == ("v? · TWAI 6/7 @ 250k", "GPIO3 LOW")
    assert "Note" not in fields


def test_idu_details_show_its_one_hold_and_no_i2c() -> None:
    idu = next(t for t in SOLO_TARGETS if t.product == "SOLO IDU Controller")
    fields = dict(target_fields(idu, Settings(), None))
    assert (fields["Record"], fields["Holds"]) == ("v2 · TWAI 6/7 @ 250k", "GPIO3 LOW")
    assert "I2C" not in fields and "Note" not in fields


def test_interaction_details_show_the_stock_migration_on_without_the_toggle() -> None:
    interaction = next(t for t in SOLO_TARGETS if t.product == "SOLO IDU Interaction")
    fields = dict(target_fields(interaction, Settings(), None))
    assert fields["Options"] == "app none · migrate on"


_METADATA_START = f"0x{flasher.RA4M1_METADATA_ADDRESS:X}"


@pytest.mark.parametrize(
    ("image_size", "metadata"),
    [
        (1024, f"{_METADATA_START}–0x3FFFF erased so the bootloader boots the new app"),
        (0x3B801, "overwritten by the image; the bootloader sees it unvalidated"),
    ],
    ids=["erase", "covered"],
)
def test_app_flash_confirm_says_what_happens_to_the_metadata_block_on_one_line(
    image_size: int, metadata: str, tmp_path: Path
) -> None:
    image = tmp_path / "app.bin"
    with image.open("wb") as file:
        file.truncate(image_size)
    confirm = flows.summary(AppFlashJob(image))
    assert dict(confirm.rows)["Metadata"] == metadata

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        spec = WizardSpec(confirm.title, "", lambda _answers: [], lambda _answers: confirm)
        app.push_screen(WizardScreen(ChromeState(version="test"), spec))
        await pilot.pause()
        rows = app.screen.query_one("#confirm-rows", DetailsView)
        label_width = max(cell_len(label) for label, _ in confirm.rows)
        assert label_width + 2 + cell_len(metadata) <= rows.content_size.width

    run_app(check)


def test_app_flash_confirm_refuses_an_out_of_range_image_and_ignores_y(tmp_path: Path) -> None:
    image = tmp_path / "app.bin"
    with image.open("wb") as file:
        file.truncate(flasher.RA4M1_CODE_FLASH_END - flasher.APP_BASE_ADDRESS + 1)
    confirm = flows.summary(AppFlashJob(image))
    labels = [label for label, _ in confirm.rows]
    assert "Refused" in labels
    assert "Address" not in labels and "Metadata" not in labels
    assert not confirm.actionable

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        spec = WizardSpec(confirm.title, "", lambda _answers: [], lambda _answers: confirm)
        app.push_screen(WizardScreen(ChromeState(version="test"), spec))
        await pilot.pause()
        screen = app.screen
        rows = screen.query_one("#confirm-rows", DetailsView)
        assert rows.region.bottom <= app.size.height
        assert screen.query_one("#confirm-prompt").region.bottom <= app.size.height
        assert isinstance(screen, WizardScreen)
        assert "y" not in [key for key, _ in screen.footer_hints()]
        await pilot.press("y")
        await pilot.pause()
        assert app.screen is screen
        await pilot.press("n")
        await pilot.pause()
        assert app.screen is not screen

    run_app(check)


def test_app_flash_flow_has_the_image_as_its_only_step_and_resolves_to_it() -> None:
    flow = flows.app_flash_flow(Settings())
    assert [step.key for step in flow.spec.steps({})] == ["image"]
    _settings, job = flow.resolve({"image": "app.bin"})
    assert job == AppFlashJob(Path("app.bin"))


def test_app_wizard_yes_flashes_the_image_at_the_default_base(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    detect_ra4m1(monkeypatch)
    flash_app_signature = inspect.signature(flasher.flash_app)
    calls = record_calls(monkeypatch, "flash_app")
    image = tmp_path / "app.bin"
    image.write_bytes(bytes(1024))
    state_file = tmp_path / "state.json"
    save(state_file, settings=replace(Settings(), app_bin=str(image)))

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        await type_text(pilot, "application")
        await pilot.press("enter", "enter")  # open the wizard, accept the saved image
        rows = dict(wizard(app).confirm.rows)  # type: ignore[union-attr]
        assert rows["Address"].startswith(f"0x{flasher.APP_BASE_ADDRESS:X}–")
        await pilot.press("y")
        await settle(app, pilot)
        assert len(calls) == 1
        *args, kwargs = calls[0]
        assert isinstance(kwargs, dict)
        call = flash_app_signature.bind(*args, **kwargs)
        call.apply_defaults()
        assert call.arguments["bin_path"] == image
        assert call.arguments["base_address"] == flasher.APP_BASE_ADDRESS

    launch(state_file, check)


def test_details_pane_hides_below_80_columns() -> None:
    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert not app.screen.query_one("#details").display
        assert app.screen.query_one("#targets").region.width == 79

    run_app(check, (79, 24))


def test_typing_filters_the_targets_and_escape_clears_it() -> None:
    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        all_rows = target_list(app).rows
        await type_text(pilot, "idu")
        assert target_list(app).query_text == "idu"
        assert [row.label for row in target_list(app).rows] == [
            "SOLO IDU Controller",
            "SOLO IDU Interaction",
        ]
        assert "› idu" in str(app.screen.query_one("#targets").border_title)
        await pilot.press("backspace", "backspace", "backspace", "s", "o", "l", "o")
        assert {row.label for row in target_list(app).rows} == set(SOLO_PROFILES)
        await pilot.press("escape")
        assert target_list(app).query_text == ""
        assert target_list(app).rows == all_rows

    run_app(check)


def test_letters_never_act_on_the_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    detects: list[object] = []
    monkeypatch.setattr(
        flasher,
        "detect",
        lambda **kw: detects.append(kw) or DetectResult(TargetState.NO_PROBE, "none"),
    )

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        before = len(detects)
        await type_text(pilot, COMMAND_LETTERS + "?")
        await settle(app, pilot)
        assert app.is_running
        assert isinstance(app.screen, DashboardScreen)
        assert target_list(app).query_text == COMMAND_LETTERS + "?"
        assert len(detects) == before

    run_app(check)


def test_popup_lists_only_the_selection_commands_and_runs_one() -> None:
    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "solo odu")
        await pilot.press("slash")
        popup = app.screen
        assert isinstance(popup, CommandPopup)
        keys = [command.key for command in popup.commands]
        assert keys == ["e", "p", "b", "a", "m", "n", "r", "l", "c", "?", "q"]
        assert "toggle migrate-stock" in [c.description for c in popup.commands]
        await pilot.press("m")
        assert isinstance(app.screen, DashboardScreen)
        assert app.settings.solo_migrate
        assert "Migrate from stock on" in status_text(app)

    run_app(check)


def test_popup_on_a_group_offers_only_global_commands() -> None:
    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await pilot.press("home", "slash")
        assert isinstance(app.screen, CommandPopup)
        assert app.screen.commands == GLOBAL_COMMANDS

    run_app(check)


def test_popup_unknown_key_closes_it_with_no_shortcut() -> None:
    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await pilot.press("slash", "z")
        assert isinstance(app.screen, DashboardScreen)
        assert 'no shortcut "z"' in status_text(app)
        await pilot.press("slash", "slash")
        assert isinstance(app.screen, DashboardScreen)
        assert target_list(app).query_text == ""

    run_app(check)


async def answer_blank_serial_step(app: FlasherApp, pilot: Pilot[None], serial: str) -> None:
    step = wizard(app).step
    assert isinstance(step, TextStep) and step.key == "serial"
    assert wizard(app).text_input.value == ""  # a serial is never prefilled
    await type_text(pilot, serial)
    await pilot.press("enter")


async def walk_solo_wizard_to_confirm(
    app: FlasherApp, pilot: Pilot[None], serial: str = ""
) -> None:
    await type_text(pilot, "solo odu")
    await pilot.press("enter")
    step = wizard(app).step
    assert isinstance(step, ChoiceStep) and step.key == "port"
    rows = wizard(app).choice_list.rows
    assert [row.key for row in rows[:2]] == [SOLO_PORT, BRIDGE_PORT]  # the bridge never first
    assert rows[1].note.startswith("ESP-Prog-2 bridge")
    await type_text(pilot, SOLO_PORT.lower())
    await pilot.press("enter")
    assert wizard(app).step is not None and wizard(app).step.key == "bundle"
    await pilot.press("enter")
    await answer_blank_serial_step(app, pilot, serial)
    assert wizard(app).confirm is not None


@pytest.mark.parametrize("cancel_key", ["n", "escape"])
def test_solo_wizard_cancel_never_flashes(monkeypatch: pytest.MonkeyPatch, cancel_key: str) -> None:
    calls = record_calls(monkeypatch, "flash_solo")

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await walk_solo_wizard_to_confirm(app, pilot)
        rows = dict(wizard(app).confirm.rows)  # type: ignore[union-attr]
        assert rows["Port"] == SOLO_PORT
        assert rows["Product"] == "SOLO ODU Controller"
        assert rows["Serial"] == "none (a serial already on the board is kept)"
        await pilot.press(cancel_key)
        await settle(app, pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert calls == []
        assert "cancelled" in status_text(app)

    run_app(check)


def test_solo_wizard_yes_flashes_like_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = record_calls(monkeypatch, "flash_solo")
    fetched: list[tuple[str, Path]] = []
    bundle = Path("fetched-bundle")

    def fake_fetch(tag: str, dest: Path, **_: object) -> Path:
        fetched.append((tag, dest))
        return bundle

    monkeypatch.setattr(flasher, "fetch_solo_bundle", fake_fetch)
    profile = SOLO_PROFILES["SOLO ODU Controller"]

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await walk_solo_wizard_to_confirm(app, pilot)
        await pilot.press("y")
        await settle(app, pilot)
        assert [tag for tag, _ in fetched] == [flasher.DEFAULT_SOLO_BUNDLE_TAG]
        assert len(calls) == 1
        *args, kwargs = calls[0]
        assert args == [profile, SOLO_PORT, bundle]
        assert isinstance(kwargs, dict)
        assert kwargs["app"] is None
        assert kwargs["migrate_stock"] is False
        assert kwargs["manufacturer"] == DEFAULT_MANUFACTURER
        assert kwargs["serial"] is None
        assert app.settings.solo_port == SOLO_PORT

    run_app(check)


def test_solo_provision_writes_the_preset_like_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = record_calls(monkeypatch, "provision_node")
    profile = SOLO_PROFILES["SOLO IDU Controller"]

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "solo idu")
        await pilot.press("slash", "n")
        await type_text(pilot, SOLO_PORT.lower())
        await pilot.press("enter")
        await answer_blank_serial_step(app, pilot, "")
        rows = dict(wizard(app).confirm.rows)  # type: ignore[union-attr]
        assert rows["Product"] == profile.product
        assert rows["Serial"] == "none (a serial already on the board is kept)"
        await pilot.press("y")
        await settle(app, pilot)
        assert len(calls) == 1
        *args, kwargs = calls[0]
        assert args == [SOLO_PORT, DEFAULT_MANUFACTURER, profile.product]
        assert isinstance(kwargs, dict)
        assert (kwargs["boot_cmd_id"], kwargs["boot_reply_id"]) == profile.boot_ids
        assert kwargs["profile"] is profile
        assert kwargs["serial"] is None

    run_app(check)


SOLO_SERIAL = "S3-001-IDU"


async def session_log(app: FlasherApp, pilot: Pilot[None]) -> str:
    await pilot.press("slash", "l")
    await pilot.pause()
    return "".join(line.text for line in app.screen.query_one(RichLog).lines)


def test_solo_wizards_write_the_typed_serial_and_never_keep_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    flashes = record_calls(monkeypatch, "flash_solo")
    provisions = record_calls(monkeypatch, "provision_node")
    monkeypatch.setattr(flasher, "fetch_solo_bundle", lambda *_a, **_k: Path("fetched-bundle"))
    state_file = tmp_path / "state.json"
    provision_serial = "S3-002-IDU"

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await walk_solo_wizard_to_confirm(app, pilot, SOLO_SERIAL)
        assert dict(wizard(app).confirm.rows)["Serial"] == SOLO_SERIAL  # type: ignore[union-attr]
        await pilot.press("y")
        await settle(app, pilot)
        # Provision the same row: the port is remembered, the serial step is blank again.
        await pilot.press("slash", "n", "enter")
        await answer_blank_serial_step(app, pilot, provision_serial)
        assert dict(wizard(app).confirm.rows)["Serial"] == provision_serial  # type: ignore[union-attr]
        await pilot.press("y")
        await settle(app, pilot)

        flash_kwargs, provision_kwargs = flashes[0][-1], provisions[0][-1]
        assert isinstance(flash_kwargs, dict) and isinstance(provision_kwargs, dict)
        assert (flash_kwargs["serial"], provision_kwargs["serial"]) == (
            SOLO_SERIAL,
            provision_serial,
        )
        # The port is remembered; neither serial is in a setting or in the state file.
        assert app.settings.solo_port == SOLO_PORT
        assert [recent.ok for recent in app.recents] == [True, True]
        saved = state_file.read_text(encoding="utf-8")
        for serial in (SOLO_SERIAL, provision_serial):
            assert serial not in repr(app.settings)
            assert serial not in saved
        log = await session_log(app, pilot)
        assert f"Unit serial: {SOLO_SERIAL}" in log
        assert f"Unit serial: {provision_serial}" in log

    run_app(check, (240, 24), FlasherApp(state_path=state_file))


@pytest.mark.parametrize("serial", [SOLO_SERIAL, "none"])
def test_solo_read_config_shows_the_unit_serial_live_and_never_saves_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serial: str
) -> None:
    node = flasher.NodeConfig(None, None, serial)
    monkeypatch.setattr(flasher, "read_node_config", lambda *_a, **_k: node)
    state_file = tmp_path / "state.json"

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "r")
        await type_text(pilot, SOLO_PORT.lower())
        await pilot.press("enter")
        await settle(app, pilot)
        # The status line lasts seconds and is saved nowhere: it shows the serial, quoted.
        assert status_text(app).endswith(f'; unit serial: "{serial}"')
        # The result is saved with the Recent run, so it only says that there is one. It does
        # not point at the session log either, which is gone when the app closes.
        assert app.recents[0].message.endswith("; unit serial: set")
        saved = state_file.read_text(encoding="utf-8")
        assert "unit serial: set" in saved
        assert serial not in saved
        assert "in the log" not in saved
        assert f'Unit serial on the board: "{serial}"' in await session_log(app, pilot)

    run_app(check, (240, 24), FlasherApp(state_path=state_file))


@pytest.mark.parametrize(
    ("length", "note"),
    [
        (31, ""),
        (32, "  (USB will not show its last 1 character)"),
    ],
)
def test_solo_confirm_notes_what_usb_cuts_off_a_long_serial(length: int, note: str) -> None:
    product = "SOLO IDU Controller"
    serial = "S3-001-IDU".ljust(length, "X")
    off_scheme = "  (not the standard form, like S3-001-IDU)"
    for flow in (
        flows.solo_flash_flow(Settings(), product, PORTS),
        flows.solo_provision_flow(Settings(), product, PORTS),
    ):
        _settings, job = flow.resolve({"port": SOLO_PORT, "serial": serial})
        assert dict(flows.summary(job).rows)["Serial"] == f"{serial}{off_scheme}{note}"


def test_ra4m1_confirm_has_no_usb_note_for_a_long_serial() -> None:
    # The 31-character limit is the ESP32 updater's; the RA4M1 bootloader shows all 32.
    answers = {"device": "IDU Radar", "manufacturer": "Acme", "serial": "A7-000-IDU".ljust(32, "X")}
    _settings, job = flows.boot_flash_flow(Settings()).resolve(answers)
    assert "USB" not in dict(flows.summary(job).rows)["Serial"]


def test_solo_flows_ask_for_the_serial_last_and_carry_it_on_the_job_only() -> None:
    product = "SOLO IDU Controller"
    flash = flows.solo_flash_flow(Settings(), product, PORTS)
    provision = flows.solo_provision_flow(Settings(), product, PORTS)
    read = flows.solo_read_flow(Settings(), product, PORTS)
    assert [step.key for step in flash.spec.steps({})] == ["port", "bundle", "serial"]
    assert [step.key for step in provision.spec.steps({})] == ["port", "serial"]
    assert [step.key for step in read.spec.steps({})] == ["port"]

    for flow, job_type in ((flash, flows.SoloFlashJob), (provision, flows.SoloProvisionJob)):
        step = flow.spec.steps({})[-1]
        assert isinstance(step, TextStep) and step.default == ""
        assert step.placeholder == "blank = none (the board's is kept), e.g. S3-001-IDU"
        assert step.validate is not None
        assert step.validate("", {}) is None
        assert step.validate("S3,001", {}) == (
            "Invalid serial: serial must not contain a comma: the bootloader shows it as the "
            "USB serial number, and Windows ignores a USB serial number that has one"
        )

        settings, job = flow.resolve({"port": SOLO_PORT, "serial": "rig 7"})
        assert isinstance(job, job_type) and job.serial == "rig 7"
        assert "rig 7" not in repr(settings)
        serial_row = dict(flows.summary(job).rows)["Serial"]
        assert serial_row == "rig 7  (not the standard form, like S3-001-IDU)"

        _settings, blank = flow.resolve({"port": SOLO_PORT, "serial": ""})
        assert isinstance(blank, job_type) and blank.serial is None


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, "unprovisioned"),
        (DfuConfig("Normal Corporation", "SOLO ODU Controller", 0x3, 0x4), "host->boot=0x003"),
    ],
)
def test_solo_read_config_runs_without_a_confirm(
    monkeypatch: pytest.MonkeyPatch, config: DfuConfig | None, expected: str
) -> None:
    ports: list[str] = []

    def fake_read(port: str, **_: object) -> flasher.NodeConfig:
        ports.append(port)
        return flasher.NodeConfig(config, None)

    monkeypatch.setattr(flasher, "read_node_config", fake_read)

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "r")
        await type_text(pilot, SOLO_PORT.lower())
        await pilot.press("enter")
        await settle(app, pilot)
        assert ports == [SOLO_PORT]
        assert isinstance(app.screen, DashboardScreen)
        assert expected in status_text(app)
        assert app.recents[0].operation == "read"
        assert app.recents[0].message.endswith("; unit serial: none")

    run_app(check)


def test_bootloader_wizard_with_a_known_device_fixes_its_can_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detect_ra4m1(monkeypatch)
    calls = record_calls(monkeypatch, "flash")
    device = "IDU Radar"

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        await type_text(pilot, "bootloader")
        await pilot.press("enter", "enter")  # accept the bundled image
        assert wizard(app).step is not None and wizard(app).step.key == "device"
        await type_text(pilot, device.lower())
        await pilot.press("enter", "enter", "enter")  # the device, the manufacturer, no serial
        rows = dict(wizard(app).confirm.rows)  # type: ignore[union-attr]
        assert rows["Product"] == device
        assert rows["Serial"] == "none (a serial already on the board is kept)"
        await pilot.press("y")
        await settle(app, pilot)
        assert len(calls) == 1
        hex_path, kwargs = calls[0]
        assert hex_path == flasher.find_default_hex()
        assert isinstance(kwargs, dict)
        assert kwargs["product"] == device
        assert kwargs["manufacturer"] == DEFAULT_MANUFACTURER
        assert (kwargs["boot_cmd_id"], kwargs["boot_reply_id"]) == DEVICE_CAN_IDS[device]
        assert kwargs["serial"] is None

    run_app(check)


SERIAL = "A7-1000-IDU"


def test_bootloader_wizard_flashes_the_typed_serial_and_never_keeps_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    detect_ra4m1(monkeypatch)
    calls = record_calls(monkeypatch, "flash")
    state_file = tmp_path / "state.json"

    async def walk_to_the_serial_step(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "bootloader")
        await pilot.press("enter", "enter")  # open the wizard, accept the bundled image
        await type_text(pilot, "idu radar")
        await pilot.press("enter", "enter")  # pick the device, keep the manufacturer
        step = wizard(app).step
        assert isinstance(step, TextStep) and step.key == "serial"
        assert wizard(app).text_input.value == ""

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        await walk_to_the_serial_step(app, pilot)
        await type_text(pilot, SERIAL)
        await pilot.press("enter")
        rows = dict(wizard(app).confirm.rows)  # type: ignore[union-attr]
        assert rows["Serial"] == SERIAL
        await pilot.press("y")
        await settle(app, pilot)
        assert len(calls) == 1
        hex_path, kwargs = calls[0]
        assert hex_path == flasher.find_default_hex()
        assert isinstance(kwargs, dict)
        assert (kwargs["product"], kwargs["serial"]) == ("IDU Radar", SERIAL)
        # The device is remembered; the serial is in no setting and not in the state file.
        assert app.settings.boot_device == "IDU Radar"
        assert SERIAL not in repr(app.settings)
        assert [recent.ok for recent in app.recents] == [True]
        assert SERIAL not in state_file.read_text(encoding="utf-8")
        await pilot.press("slash", "l")
        await pilot.pause()
        log = "".join(line.text for line in app.screen.query_one(RichLog).lines)
        assert f"Unit serial: {SERIAL}" in log
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("escape")  # clear the dashboard filter
        # The next board's flash starts with a blank serial again.
        await walk_to_the_serial_step(app, pilot)

    run_app(check, (240, 24), FlasherApp(state_path=state_file))


def fail_every_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake pyOCD under the real flasher.flash: writes are accepted, every read is zeros."""

    class Accepting:
        def __init__(self, _session: object, **_kwargs: object) -> None:
            pass

        def program(self, _file: str) -> None:
            pass

        def add_data(self, _address: int, _data: bytes) -> None:
            pass

        def commit(self) -> None:
            pass

    target = SimpleNamespace(
        reset_and_halt=lambda: None,
        reset=lambda: None,
        write_memory=lambda *_args, **_kwargs: None,
        read_memory_block8=lambda _address, size: [0] * size,
    )
    session = SimpleNamespace(open=lambda: None, close=lambda: None, target=target)
    monkeypatch.setattr(flasher, "_choose_raw", lambda _id: SimpleNamespace(unique_id="fake"))
    monkeypatch.setattr(flasher, "_open_session", lambda _probe, _frequency: session)
    monkeypatch.setattr("pyocd.flash.file_programmer.FileProgrammer", Accepting)
    monkeypatch.setattr("pyocd.flash.loader.FlashLoader", Accepting)


def test_a_failed_bootloader_flash_keeps_the_serial_out_of_the_state_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    detect_ra4m1(monkeypatch)
    fail_every_readback(monkeypatch)
    state_file = tmp_path / "state.json"

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        await type_text(pilot, "bootloader")
        await pilot.press("enter", "enter")  # open the wizard, accept the bundled image
        await type_text(pilot, "idu radar")
        await pilot.press("enter", "enter")  # pick the device, keep the manufacturer
        await type_text(pilot, SERIAL)
        await pilot.press("enter", "y")
        await settle(app, pilot)
        # The failure is the read-back of the image that holds the serial, and it is saved.
        assert [recent.ok for recent in app.recents] == [False]
        assert "read-back mismatch" in app.recents[0].message
        saved = state_file.read_text(encoding="utf-8")
        assert "read-back mismatch" in saved
        assert SERIAL not in saved
        assert SERIAL.encode().hex() not in saved.lower()

    run_app(check, (240, 24), FlasherApp(state_path=state_file))


def test_bootloader_flow_asks_for_the_serial_only_with_a_device() -> None:
    steps = flows.boot_flash_flow(Settings()).spec.steps

    def keys(answers: dict[str, str]) -> list[str]:
        return [step.key for step in steps(answers)]

    assert keys({}) == ["image", "device"]
    assert keys({"device": flows.KEEP_DEFAULT_DEVICE}) == ["image", "device"]
    assert keys({"device": "IDU Radar"}) == ["image", "device", "manufacturer", "serial"]
    custom = ["image", "device", "custom_name", "cmd_id", "reply_id", "manufacturer", "serial"]
    assert keys({"device": flows.CUSTOM_DEVICE}) == custom


def test_config_block_edit_flow_never_asks_for_the_serial() -> None:
    steps = flows.boot_config_flow(Settings()).spec.steps
    for device in ("IDU Radar", flows.CUSTOM_DEVICE):
        assert "serial" not in [step.key for step in steps({"device": device})]


def test_serial_step_starts_blank_and_validates_like_the_names() -> None:
    settings = replace(Settings(), boot_device="IDU Radar")
    step = flows.boot_flash_flow(settings).spec.steps({"device": "IDU Radar"})[-1]
    assert isinstance(step, TextStep) and step.key == "serial"
    assert step.default == ""
    assert step.validate is not None
    assert step.validate("", {}) is None
    assert step.validate("rig 7", {}) is None  # off-scheme is allowed
    for bad in ("x" * 33, "A7-000-IDÜ", " A7-000-IDU", "A7-000-IDU ", "A7,000-IDU"):
        error = step.validate(bad, {})
        assert error is not None and error.startswith("Invalid serial: ")


def test_serial_is_carried_by_the_job_and_never_by_the_settings() -> None:
    flow = flows.boot_flash_flow(Settings())
    answers = {"device": "IDU Radar", "manufacturer": "Acme", "serial": "rig 7"}
    settings, job = flow.resolve(answers)
    assert isinstance(job, flows.BootFlashJob) and job.serial == "rig 7"
    assert "rig 7" not in repr(settings)
    assert not [name for name in Settings.__dataclass_fields__ if "serial" in name]
    confirm = flows.summary(job)
    assert confirm.actionable
    assert dict(confirm.rows)["Serial"] == "rig 7  (not the standard form, like A7-1000-IDU)"

    _settings, blank = flow.resolve({**answers, "serial": ""})
    assert isinstance(blank, flows.BootFlashJob) and blank.serial is None
    kept_text = "none (a serial already on the board is kept)"
    assert dict(flows.summary(blank).rows)["Serial"] == kept_text
    # A serial typed before stepping back to "keep bootloader default" has no block to go in.
    _settings, kept = flow.resolve({"device": flows.KEEP_DEFAULT_DEVICE, "serial": SERIAL})
    assert isinstance(kept, flows.BootFlashJob) and kept.serial is None
    assert "Serial" not in dict(flows.summary(kept).rows)


def test_bootloader_needs_a_detected_ra4m1() -> None:
    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        await type_text(pilot, "bootloader")
        await pilot.press("enter")
        assert isinstance(app.screen, DashboardScreen)
        assert "No RA4M1 target detected" in status_text(app)

    run_app(check)


def test_custom_device_ids_are_both_or_neither_and_slash_types_literally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detect_ra4m1(monkeypatch)

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        await type_text(pilot, "bootloader")
        await pilot.press("enter", "enter")
        await type_text(pilot, "custom")
        await pilot.press("enter")
        assert wizard(app).text_input.has_focus
        await type_text(pilot, "rig/7")
        assert wizard(app).text_input.value == "rig/7"
        assert isinstance(app.screen, WizardScreen)
        await pilot.press("enter")
        await type_text(pilot, "0x700")
        await pilot.press("enter", "enter")  # host->boot given, boot->host left blank
        step = wizard(app).step
        assert isinstance(step, TextStep) and step.key == "reply_id"
        assert "Set both boot CAN IDs" in str(app.screen.query_one("#step-error").render())
        await pilot.press("shift+tab")
        step = wizard(app).step
        assert isinstance(step, TextStep) and step.key == "cmd_id"
        assert wizard(app).text_input.value == "0x700"

    run_app(check)


def test_browser_filters_and_picks_a_file(tmp_path: Path) -> None:
    for name in ("alpha.hex", "beta.hex", "notes.txt"):
        (tmp_path / name).write_text(":00000001FF\n")
    (tmp_path / "zz-folder").mkdir()

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "bootloader")
        await pilot.press("slash", "f")
        browser = app.screen
        assert isinstance(browser, BrowserScreen)
        labels = [row.label for row in browser.entry_list.rows]
        assert labels == ["zz-folder", "alpha.hex", "beta.hex"]
        await pilot.press("b")
        assert [row.label for row in browser.entry_list.rows] == ["beta.hex"]
        await pilot.press("enter")
        assert isinstance(app.screen, DashboardScreen)
        assert app.settings.boot_hex == str(tmp_path / "beta.hex")

    run_app(check, app=FlasherApp(hex_path=tmp_path / "alpha.hex"))


def test_a_finished_run_adds_a_recent_row_and_a_success_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = record_calls(monkeypatch, "flash_psoc6")

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "psoc")
        await pilot.press("enter", "enter")
        assert "Image" in dict(wizard(app).confirm.rows)  # type: ignore[union-attr]
        await pilot.press("y")
        await settle(app, pilot)
        assert len(calls) == 1
        assert isinstance(app.screen, DashboardScreen)
        assert status_text(app).startswith("✓ PSoC 6 flashed")
        await pilot.press("escape")
        recent = [row for row in target_list(app).rows if row.key.startswith("r:")]
        assert len(recent) == 1
        assert recent[0].level == "ok" and recent[0].trail.startswith("✓")

    run_app(check)


def test_help_lists_every_command_from_the_shared_table() -> None:
    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await pilot.press("slash", "question_mark")
        assert isinstance(app.screen, HelpScreen)
        listed = {(key, action) for _, key, action in help_rows()}
        for command in (*DASHBOARD_COMMANDS, *BROWSER_COMMANDS, *GLOBAL_COMMANDS):
            assert any(
                key == f"/ {command.key}" and action.startswith(command.description)
                for key, action in listed
            ), command
        await pilot.press("escape")
        assert isinstance(app.screen, DashboardScreen)

    run_app(check)


def test_a_second_write_is_refused_while_one_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    calls: list[Path] = []

    def slow_flash(hex_path: Path, progress: Callable[[float], None], **_: object) -> None:
        calls.append(hex_path)
        release.wait(5)
        progress(0.5)  # arrives after the run view was closed

    monkeypatch.setattr(flasher, "flash_psoc6", slow_flash)

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "psoc")
        await pilot.press("enter", "enter", "y")
        assert isinstance(app.screen, RunScreen)
        await pilot.press("escape")
        await pilot.press("enter")
        assert isinstance(app.screen, DashboardScreen)
        assert "Busy" in status_text(app)
        await pilot.press("slash", "d")
        assert "Busy" in status_text(app)
        release.set()
        await settle(app, pilot)
        assert len(calls) == 1

    run_app(check)


@pytest.mark.parametrize("in_wizard", [False, True])
def test_ctrl_c_quits_everywhere(monkeypatch: pytest.MonkeyPatch, in_wizard: bool) -> None:
    detect_ra4m1(monkeypatch)

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await settle(app, pilot)
        if in_wizard:
            await type_text(pilot, "bootloader")
            await pilot.press("enter", "enter")
            await type_text(pilot, "custom")
            await pilot.press("enter")
            assert wizard(app).text_input.has_focus
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert not app.is_running

    run_app(check)


def test_detect_on_the_psoc6_row_uses_the_psoc6_target(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def fake_detect_psoc6(**kwargs: object) -> DetectResult:
        calls.append(kwargs)
        return DetectResult(TargetState.CONNECTED, "PSoC 6 (test)")

    monkeypatch.setattr(flasher, "detect_psoc6", fake_detect_psoc6)

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "psoc")
        await pilot.press("slash", "d")
        await settle(app, pilot)
        assert len(calls) == 1
        assert "PSoC 6: connected" in status_text(app)

    run_app(check)


@pytest.mark.parametrize(
    ("colorfgbg", "theme"),
    [
        ("15;0", DARK_THEME_NAME),
        ("0;15", LIGHT_THEME_NAME),
        ("0;7", LIGHT_THEME_NAME),
        ("", DARK_THEME_NAME),
    ],
)
def test_theme_follows_the_terminal_background(colorfgbg: str, theme: str) -> None:
    assert theme_name_for_terminal({"COLORFGBG": colorfgbg}) == theme


# ----- saved state (issue #19) -----------------------------------------------------------


def launch(state_file: Path, test: AppTest) -> None:
    run_app(test, app=FlasherApp(state_path=state_file))


def save(state_file: Path, **overrides: object) -> None:
    base = state.SavedState(Settings(), (), None, ())
    state.save_state(state_file, replace(base, **overrides))  # type: ignore[arg-type]


def test_settings_selection_and_folds_are_restored_on_launch(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    settings = replace(Settings(), solo_port=SOLO_PORT, solo_tag="v9", solo_migrate=True)
    save(state_file, settings=settings, selected="t:solo:SOLO IDU Controller", collapsed=("psoc6",))

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert app.settings.solo_port == SOLO_PORT and app.settings.solo_migrate
        assert app.settings.solo_tag == "v9"
        keys = [row.key for row in target_list(app).rows]
        assert "g:psoc6" in keys and "t:psoc6:" not in keys
        assert "t:boot:" in keys
        selected = target_list(app).selected
        assert selected is not None and selected.key == "t:solo:SOLO IDU Controller"

    launch(state_file, check)


def test_an_edit_and_folding_are_saved_as_they_happen(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "m")
        saved = state.load_state(state_file).state
        assert saved is not None and saved.settings.solo_migrate
        await pilot.press("escape", "home", "enter")  # fold the first group
        saved = state.load_state(state_file).state
        assert saved is not None and saved.collapsed == ("ra4m1",)
        assert saved.selected == "g:ra4m1"

    launch(state_file, check)


def test_a_recent_run_survives_a_restart_and_reruns_through_the_confirm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "state.json"
    node = flasher.NodeConfig(None, None)
    monkeypatch.setattr(flasher, "read_node_config", lambda *_a, **_k: node)

    async def first(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "r")
        await type_text(pilot, SOLO_PORT.lower())
        await pilot.press("enter")
        await settle(app, pilot)
        assert [r.operation for r in app.recents] == ["read"]

    launch(state_file, first)

    async def second(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert [(r.operation, r.detail) for r in app.recents] == [("read", f"{SOLO_PORT} · read")]
        recent_rows = [row for row in target_list(app).rows if row.key.startswith("r:")]
        assert len(recent_rows) == 1
        assert app.recents[0].at <= datetime.now()
        target_list(app).select_key(recent_rows[0].key)
        await pilot.press("enter")
        assert isinstance(app.screen, WizardScreen)
        assert wizard(app).step is not None and wizard(app).step.key == "port"

    launch(state_file, second)


def test_default_images_are_saved_empty_and_chosen_ones_kept(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    chosen = tmp_path / "mine.hex"
    chosen.write_text(":00000001FF\n", encoding="utf-8")

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        app._save_state()
        saved = json.loads(state_file.read_text(encoding="utf-8"))["settings"]
        assert saved["boot_hex"] == "" and saved["psoc6_hex"] == ""
        app._settings = replace(app.settings, boot_hex=str(chosen))
        app._save_state()
        saved = json.loads(state_file.read_text(encoding="utf-8"))["settings"]
        assert saved["boot_hex"] == str(chosen) and saved["psoc6_hex"] == ""

    launch(state_file, check)


def test_recent_files_head_the_browser_and_missing_ones_are_dropped(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    image = tmp_path / "picked.hex"
    image.write_text(":00000001FF\n", encoding="utf-8")
    settings = replace(Settings(), recent_hex=(str(tmp_path / "gone.hex"), str(image)))
    save(state_file, settings=settings)

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        await type_text(pilot, "bootloader")
        await pilot.press("slash", "f")
        assert isinstance(app.screen, BrowserScreen)
        keys = [row.key for row in app.screen.entry_list.rows]
        assert keys[:2] == ["header:recent", f"recent:{image}"]
        assert not any("gone.hex" in key for key in keys)
        await type_text(pilot, "picked")
        assert [row.key for row in app.screen.entry_list.rows][-1] == f"recent:{image}"
        await pilot.press("enter")
        assert isinstance(app.screen, DashboardScreen)
        assert app.settings.boot_hex == str(image)
        assert app.settings.recent_hex[0] == str(image)

    launch(state_file, check)


def test_a_corrupt_state_file_starts_with_defaults_and_is_replaced(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text("{not json", encoding="utf-8")

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert status_text(app).startswith("! Saved state unreadable")
        assert app.settings == FlasherApp(no_state=True).settings
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "m")
        assert state.load_state(state_file).state is not None

    launch(state_file, check)


def test_a_newer_state_file_is_ignored_and_left_untouched(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    newer = '{"version": 99, "future": true}'
    state_file.write_text(newer, encoding="utf-8")

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert "newer version" in status_text(app)
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "m")
        assert app.settings.solo_migrate
        assert state_file.read_text(encoding="utf-8") == newer

    launch(state_file, check)


def test_a_saved_embassy_setting_is_noticed_once_beside_a_vanished_path(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    save(state_file, settings=replace(Settings(), app_bin=str(tmp_path / "gone.bin")))
    data = json.loads(state_file.read_text(encoding="utf-8"))
    data["settings"]["embassy"] = True
    state_file.write_text(json.dumps(data), encoding="utf-8")
    vanished = "Saved path replaced with the default: application .bin"

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert status_text(app).startswith(f"! {state.REMOVED_EMBASSY_NOTICE}")
        assert vanished in status_text(app)
        await pilot.press("slash", "l")
        await pilot.pause()
        log = "".join(line.text for line in app.screen.query_one(RichLog).lines)  # unwrapped
        assert state.REMOVED_EMBASSY_NOTICE in log and vanished in log
        await pilot.press("escape")
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "m")  # any edit saves, which drops the removed setting
        assert state.load_state(state_file).notice is None

    run_app(check, (240, 24), FlasherApp(state_path=state_file))


def test_a_vanished_saved_path_falls_back_with_one_status(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    save(state_file, settings=replace(Settings(), app_bin=str(tmp_path / "gone.bin")))

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert app.settings.app_bin == ""
        assert status_text(app).startswith("! Saved path replaced with the default")
        assert "application .bin" in status_text(app)

    launch(state_file, check)


def test_the_forget_command_deletes_the_file_and_resets_the_session(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    run = RecentRun(1, SOLO_TARGETS[0], "read", "COM9", True, "ok", datetime.now())
    save(state_file, settings=replace(Settings(), solo_port="COM9"), recents=(run,))

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert app.settings.solo_port == "COM9" and len(app.recents) == 1
        await pilot.press("slash", "c")
        assert not state_file.exists()
        assert app.settings.solo_port == "" and not app.recents
        assert "Saved state forgotten" in status_text(app)

    launch(state_file, check)


def test_no_state_neither_loads_nor_saves(hermetic_state: Path) -> None:
    save(hermetic_state, settings=replace(Settings(), solo_port="COM9"))
    before = hermetic_state.read_text(encoding="utf-8")

    async def check(app: FlasherApp, pilot: Pilot[None]) -> None:
        assert app.settings.solo_port == ""
        await type_text(pilot, "solo odu")
        await pilot.press("slash", "m")
        await pilot.press("slash", "c")
        assert "--no-state" in status_text(app)

    run_app(check, app=FlasherApp(no_state=True))
    assert hermetic_state.read_text(encoding="utf-8") == before

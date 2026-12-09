import asyncio
import json
import sys
from unittest.mock import AsyncMock

import pytest
from textual.widgets import DataTable, Input, RichLog, Static

from droiddeck.adb import Adb, AdbError, Device, WirelessService
from droiddeck.app import DroidDeckApp
from droiddeck.packages import Package, Safety
from droiddeck.screens import ConfirmDialog, PairDialog, ValueDialog
from droiddeck.telemetry import Battery, Memory, Storage, Telemetry


ENDPOINT = "192.168.1.10:43210"
PAIR_ADDRESS = "192.168.1.10:37123"
PHONE = Device(ENDPOINT, "device", "POCO F6")
APPS = [
    Package("android", True, Safety.PROTECTED),
    Package("com.android.systemui", True, Safety.PROTECTED),
    Package("com.example.app", True, Safety.CAUTION),
    Package("com.miui.analytics", True, Safety.SAFE),
    Package("com.miui.daemon", False, Safety.CAUTION),
]


class FakeAdb(Adb):
    def __init__(self):
        super().__init__("adb")
        self.devices = [PHONE]
        self.pair_calls = []
        self.connect_calls = []

    async def list_devices(self):
        return self.devices.copy()

    async def discover_wireless(self):
        return [WirelessService("phone", "_adb-tls-pairing._tcp", PAIR_ADDRESS),
                WirelessService("phone", "_adb-tls-connect._tcp", ENDPOINT)]

    async def pair_device(self, endpoint, code):
        self.pair_calls.append((endpoint, code))
        return "paired"

    async def connect_device(self, endpoint):
        self.connect_calls.append(endpoint)
        self.serial = endpoint
        self.devices = [PHONE]
        return "connected"


@pytest.fixture
def deck(tmp_path, monkeypatch):
    async def packages(adb):
        assert adb.serial == ENDPOINT
        return APPS, {APPS[2].name}

    async def files(adb, folder):
        return ["[photo].jpg"]

    async def logs(adb, package, level):
        yield "A log line"
        await asyncio.Event().wait()

    stats = Telemetry(Battery(84, 31.2, "Charging", True, None, None, None, None),
                      Memory(6396313, 12582912), Storage("65G", "142G", "207G"), "POCO F6", "15", "OS2.0")
    monkeypatch.setattr("droiddeck.app.read_inventory", packages)
    monkeypatch.setattr("droiddeck.app.list_files", files)
    monkeypatch.setattr("droiddeck.app.stream_logcat", logs)
    monkeypatch.setattr("droiddeck.app.read_telemetry", AsyncMock(return_value=stats))
    adb = FakeAdb()
    return DroidDeckApp(adb, recent_path=tmp_path / "recent.json", desktop=tmp_path / "Desktop"), adb


def test_number_keys_switch_tabs_and_bar_stays_one_row(deck):
    app, _ = deck

    async def verify():
        async with app.run_test(size=(80, 24)) as pilot:
            for number, tab in enumerate(("apps", "tools", "logs", "wireless", "apps"), 1):
                await pilot.press(str(number if number < 5 else 1))
                assert app.active_tab == tab
            assert app.query_one("#telemetry-bar").region.height == 1
            assert app.query_one("#keys").region.height == 1
            assert app.query_one("#keys-quit").region.right <= 80
            assert "POCO F6 · WI-FI" in str(app.query_one("#device-badge", Static).content)
            assert "BAT 84% (31.2°C) · RAM 6.1/12 GB · FREE 142 GB" in str(
                app.query_one("#telemetry", Static).content
            )

    asyncio.run(verify())


def test_search_and_package_filters(deck):
    app, _ = deck

    async def verify():
        async with app.run_test() as pilot:
            await app.jobs["telemetry"].wait()
            await app.jobs["packages"].wait()
            table = app.query_one("#packages", DataTable)
            assert table.row_count == len(APPS)
            await pilot.press("slash", "a", "n", "a")
            assert app.query_one("#app-search", Input).value == "ana"
            assert table.row_count == 1
            assert table.get_row_at(0)[-1] == "com.miui.analytics"
            await pilot.press("ctrl+shift+a", "backspace", "escape")
            assert app.query_one("#app-search", Input).value == ""
            assert app.focused is table
            for count in (2, 1, 1, len(APPS)):
                await pilot.press("f")
                assert table.row_count == count

    asyncio.run(verify())


def test_file_browser_pulls_selected_filename_without_markup(deck, monkeypatch):
    app, _ = deck
    pull = AsyncMock()
    monkeypatch.setattr("droiddeck.app.pull_file", pull)

    async def verify():
        async with app.run_test() as pilot:
            await app.jobs["telemetry"].wait()
            await pilot.press("2")
            await app.jobs["files"].wait()
            table = app.query_one("#files", DataTable)
            assert str(table.get_row_at(0)[0]) == "[photo].jpg"
            await pilot.press("r")
            await app.jobs["device-tool"].wait()
            assert pull.await_args.args[1:] == ("/sdcard/Download/[photo].jpg", app.desktop / "[photo].jpg")

    asyncio.run(verify())


def test_protected_packages_blocked_and_other_changes_need_confirmation(deck, monkeypatch):
    app, _ = deck
    disable = AsyncMock()
    monkeypatch.setattr("droiddeck.app.disable_package", disable)

    async def verify():
        async with app.run_test() as pilot:
            await pilot.press("space", "down", "d")
            assert not isinstance(app.screen, ConfirmDialog)
            disable.assert_not_awaited()

            await pilot.press("down", "down", "d")
            assert isinstance(app.screen, ConfirmDialog)
            await pilot.press("escape")
            disable.assert_not_awaited()

            await pilot.press("space")
            assert isinstance(app.screen, ConfirmDialog)
            await pilot.click("#confirm")
            assert disable.await_args.args[0].serial == ENDPOINT
            assert disable.await_args.args[1] == "com.miui.analytics"

    asyncio.run(verify())


def test_pair_discovery_prefills_address_and_saves_only_connection_endpoint(deck):
    app, adb = deck
    adb.devices = []

    async def verify():
        async with app.run_test() as pilot:
            await pilot.press("4", "enter")
            assert isinstance(app.screen, PairDialog)
            assert app.screen.query_one("#pair-endpoint", Input).value == PAIR_ADDRESS
            assert app.screen.query_one("#pair-code", Input).password
            app.screen.query_one("#pair-endpoint", Input).value = "192.168.1.10:99999"
            await pilot.press("0", "0", "1", "2", "3", "4", "enter")
            assert isinstance(app.screen, PairDialog)
            assert not adb.pair_calls
            app.screen.query_one("#pair-endpoint", Input).value = PAIR_ADDRESS
            await pilot.press("enter", "enter")
            await pilot.pause()

            assert not isinstance(app.screen, PairDialog)
            assert adb.pair_calls == [(PAIR_ADDRESS, "001234")]
            assert adb.connect_calls == [ENDPOINT]
            assert json.loads(app.recent_path.read_text()) == [ENDPOINT]
            recents = app.query_one("#recents", DataTable)
            assert recents.row_count == 1
            recents.focus()
            await pilot.press("enter")
            assert adb.connect_calls == [ENDPOINT, ENDPOINT]

    asyncio.run(verify())


def test_disconnect_while_confirmation_is_open_invalidates_target(deck, monkeypatch):
    app, adb = deck
    disable = AsyncMock()
    monkeypatch.setattr("droiddeck.app.disable_package", disable)

    async def verify():
        async with app.run_test() as pilot:
            await pilot.press("down", "down", "down", "d")
            assert isinstance(app.screen, ConfirmDialog)
            adb.devices = []
            monkeypatch.setattr("droiddeck.app.read_telemetry", AsyncMock(side_effect=AdbError("device offline")))
            app.refresh_device()
            await app.jobs["telemetry"].wait()
            await pilot.click("#confirm")
            await pilot.pause()
            assert app.target is None
            assert str(app.query_one("#device-badge", Static).content) == "OFFLINE"
            assert app.query_one("#packages", DataTable).row_count == 0
            disable.assert_not_awaited()
            await pilot.press("2", "4")
            assert app.active_tab == "wireless"

    asyncio.run(verify())


def test_pair_prompts_for_connection_address_when_discovery_is_empty(deck, monkeypatch):
    app, adb = deck
    adb.devices = []
    monkeypatch.setattr(adb, "discover_wireless", AsyncMock(return_value=[]))

    async def verify():
        async with app.run_test() as pilot:
            await pilot.press("4", "p")
            app.screen.query_one("#pair-endpoint", Input).value = PAIR_ADDRESS
            app.screen.query_one("#pair-code", Input).value = "001234"
            await pilot.click("#submit-pair")
            await app.jobs["connection"].wait()
            await pilot.pause()
            assert adb.pair_calls == [(PAIR_ADDRESS, "001234")]
            assert isinstance(app.screen, ValueDialog)
            assert "main Wireless debugging screen" in app.screen.label
            app.screen.query_one("#value", Input).value = ENDPOINT
            await pilot.press("enter")
            await app.jobs["connection"].wait()
            assert adb.connect_calls == [ENDPOINT]
            assert app.recent == [ENDPOINT]

    asyncio.run(verify())


def test_log_pause_export_and_disconnect(deck, monkeypatch):
    app, adb = deck
    stream_closed = []

    async def verify():
        queue = asyncio.Queue()

        async def logs(client, package, level):
            try:
                while True:
                    yield await queue.get()
            finally:
                stream_closed.append(True)

        monkeypatch.setattr("droiddeck.app.stream_logcat", logs)
        async with app.run_test() as pilot:
            await pilot.press("3")
            queue.put_nowait("Included")
            await pilot.pause()
            await pilot.press("space")
            assert app.log_paused
            queue.put_nowait("Dropped while paused")
            await pilot.pause()
            await pilot.press("space", "e")
            await app.jobs["export"].wait()
            assert next(app.desktop.glob("droiddeck-logcat-*.txt")).read_text() == "Included\n"

            failure = AsyncMock(side_effect=AdbError("device offline"))
            monkeypatch.setattr("droiddeck.app.read_telemetry", failure)
            app.refresh_device()
            await app.jobs["telemetry"].wait()
            await pilot.pause()
            assert not app.log_lines
            assert stream_closed == [True]
            assert app.target is None

    asyncio.run(verify())


def test_reconnect_after_wireless_sleep(deck, monkeypatch):
    app, adb = deck

    async def verify():
        async with app.run_test() as pilot:
            await app.jobs["telemetry"].wait()
            stats = app.last_sample
            monkeypatch.setattr("droiddeck.app.read_telemetry", AsyncMock(side_effect=AdbError("error: closed")))
            app.refresh_device()
            await app.jobs["telemetry"].wait()
            assert str(app.query_one("#device-badge", Static).content) == "OFFLINE"
            assert "k Reconnect" in str(app.query_one("#keys-global", Static).content)
            monkeypatch.setattr("droiddeck.app.read_telemetry", AsyncMock(return_value=stats))
            await pilot.press("k")
            await app.jobs["connection"].wait()
            await app.jobs["telemetry"].wait()
            assert adb.connect_calls == [ENDPOINT]
            assert app.target.serial == ENDPOINT
            assert app.offline_serial is None

    asyncio.run(verify())


def test_cached_filters_rescan_and_stable_cursor_after_disable(deck, monkeypatch):
    app, _ = deck
    names = [f"com.example.{'longname' * 14}{i:03}" for i in range(150)]
    inventory = {name: Package(name, True, Safety.CAUTION) for name in names}

    async def scan(target):
        return list(inventory.values()), set(inventory)

    async def disable(target, name):
        inventory[name] = Package(name, False, Safety.CAUTION)

    scans = AsyncMock(side_effect=scan)
    monkeypatch.setattr("droiddeck.app.read_inventory", scans)
    monkeypatch.setattr("droiddeck.app.disable_package", disable)

    async def verify():
        async with app.run_test(size=(100, 30)) as pilot:
            await app.jobs["telemetry"].wait()
            await app.jobs["packages"].wait()
            table = app.query_one("#packages", DataTable)
            await pilot.press("slash", "a", "escape", "f", "f", "f", "f")
            assert scans.await_count == 1
            await pilot.press("r")
            await app.jobs["packages"].wait()
            assert scans.await_count == 2
            table.move_cursor(row=110)
            await pilot.pause()
            table.scroll_to(y=100, animate=False, immediate=True)
            before = table.scroll_offset
            assert before.y > 0
            assert "…" in str(table.get_row_at(110)[-1])
            assert table.max_scroll_x == 0
            await pilot.press("d")
            await pilot.click("#confirm")
            await app.jobs["packages"].wait()
            await pilot.pause()
            assert (app._selected_key("#packages"), table.cursor_row, table.scroll_offset) == (names[110], 110, before)
            assert table.get_row_at(110)[0] == "DISABLED"

    asyncio.run(verify())


def test_quit_reaps_real_streaming_child_and_batches_log_writes(deck, monkeypatch):
    from droiddeck.tools import stream_logcat

    app, adb = deck
    monkeypatch.setattr("droiddeck.app.stream_logcat", stream_logcat)
    processes = []

    async def spawn_log(client, *args, **kwargs):
        assert args[:3] == ("logcat", "-v", "time")
        process = await client.children.spawn(
            sys.executable, "-u", "-c",
            "import time; print('\\n'.join(str(i) for i in range(120))); time.sleep(60)",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(Adb, "start", spawn_log)

    async def verify():
        async with app.run_test(size=(100, 30)) as pilot:
            await app.jobs["telemetry"].wait()
            view = app.query_one("#log-output", RichLog)
            writes = []
            write = view.write

            def record(batch):
                writes.append(batch)
                return write(batch)

            monkeypatch.setattr(view, "write", record)
            await pilot.press("3")
            async with asyncio.timeout(5):
                while not writes or not writes[-1].endswith("119"):
                    await asyncio.sleep(0.02)
            assert len(writes) < 5
            assert "\n".join(writes).splitlines() == list(map(str, range(120)))
            assert processes[0].returncode is None
            assert processes[0] in adb.children.active
            await pilot.press("q")
        assert processes[0].returncode is not None
        assert not adb.children.active

    asyncio.run(asyncio.wait_for(verify(), 15))


def test_file_scroll_and_full_path_survive_pull_and_refresh(deck, monkeypatch):
    app, _ = deck
    files = [f"{'photo' * 20}-{i:03}.jpg" for i in range(90)]
    monkeypatch.setattr("droiddeck.app.list_files", AsyncMock(return_value=files))
    pull = AsyncMock()
    monkeypatch.setattr("droiddeck.app.pull_file", pull)

    async def verify():
        async with app.run_test(size=(100, 30)) as pilot:
            await app.jobs["telemetry"].wait()
            await pilot.press("2")
            await app.jobs["files"].wait()
            table = app.query_one("#files", DataTable)
            table.move_cursor(row=65)
            await pilot.pause()
            table.scroll_to(y=60, animate=False, immediate=True)
            offset = table.scroll_offset
            assert offset.y > 0 and table.max_scroll_x == 0
            assert str(table.get_row_at(65)[0]).endswith("065.jpg")
            assert "…" in str(table.get_row_at(65)[0])
            await pilot.press("r")
            await app.jobs["device-tool"].wait()
            assert pull.await_args.args[1] == "/sdcard/Download/" + files[65]
            app.refresh_files()
            await app.jobs["files"].wait()
            await pilot.pause()
            assert (table.cursor_row, table.scroll_offset) == (65, offset)

    asyncio.run(verify())

import asyncio
from contextlib import aclosing
import re
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from droiddeck.adb import Adb, AdbError
from droiddeck.tools import launch_scrcpy, list_files, pull_file, push_file, stream_logcat, take_screenshot


def test_screenshot_preserves_png_bytes(tmp_path, monkeypatch):
    adb = Adb("adb")
    png = b"\x89PNG\r\n\x1a\n\x00\xff"
    run_bytes = AsyncMock(return_value=png)
    monkeypatch.setattr(adb, "run_bytes", run_bytes)
    desktop = tmp_path / "Desktop"

    path = asyncio.run(take_screenshot(adb, directory=desktop))

    assert path.parent == desktop
    assert re.fullmatch(r"droiddeck-\d{8}-\d{6}\.png", path.name)
    assert path.read_bytes() == png
    run_bytes.assert_awaited_once_with("exec-out", "screencap", "-p")


def test_invalid_screenshot_creates_no_file(tmp_path, monkeypatch):
    adb = Adb("adb")
    monkeypatch.setattr(adb, "run_bytes", AsyncMock(return_value=b"failed to capture"))
    with pytest.raises(AdbError, match="did not return a PNG"):
        asyncio.run(take_screenshot(adb, directory=tmp_path))
    assert not list(tmp_path.iterdir())


def test_scrcpy_uses_the_selected_serial_and_adb(monkeypatch):
    monkeypatch.setattr("droiddeck.tools.shutil.which", lambda name: "scrcpy.exe")
    adb = Adb("adb.exe", serial="192.168.1.10:5555")

    spawn = AsyncMock()
    monkeypatch.setattr(adb.children, "spawn", spawn)
    assert asyncio.run(launch_scrcpy(adb)) is spawn.return_value

    assert spawn.await_args.args == ("scrcpy.exe", "--serial", "192.168.1.10:5555")
    assert spawn.await_args.kwargs["env"]["ADB"] == "adb.exe"
    if sys.platform == "win32":
        assert spawn.await_args.kwargs["creationflags"] & subprocess.DETACHED_PROCESS
    else:
        assert spawn.await_args.kwargs["start_new_session"]


def test_missing_scrcpy_returns_windows_install_command(monkeypatch):
    monkeypatch.setattr("droiddeck.tools.shutil.which", lambda name: None)
    monkeypatch.setattr(sys, "platform", "win32")
    assert asyncio.run(launch_scrcpy(Adb("adb"))) == "winget install --exact Genymobile.scrcpy"


def test_transfers_keep_spaces_and_validate_remote_paths(tmp_path, monkeypatch):
    adb = Adb("adb")
    run = AsyncMock(return_value="1 file transferred")
    monkeypatch.setattr(adb, "run", run)
    file = tmp_path / "my photo.jpg"
    file.touch()

    asyncio.run(push_file(adb, file))
    asyncio.run(pull_file(adb, "/sdcard/DCIM/Camera/my photo.jpg", file))
    with pytest.raises(ValueError, match="Select a file"):
        asyncio.run(push_file(adb, file, "/sdcard/Download/../private"))

    assert [(call.args, call.kwargs) for call in run.await_args_list] == [
        (("push", str(file), "/sdcard/Download/"), {"timeout": None}),
        (("pull", "/sdcard/DCIM/Camera/my photo.jpg", str(file)), {"timeout": None}),
    ]


def test_file_listing_keeps_spaces_and_brackets(monkeypatch):
    adb = Adb("adb")
    run = AsyncMock(return_value=b"/sdcard/Download/my photo.jpg\0/sdcard/Download/[photo].jpg\0")
    monkeypatch.setattr(adb, "run_bytes", run)
    assert asyncio.run(list_files(adb)) == ["[photo].jpg", "my photo.jpg"]
    run.assert_awaited_once_with("shell", "find", "/sdcard/Download", "-maxdepth", "1", "-type", "f", "-print0")


def test_closing_logcat_generator_reaps_process(monkeypatch):
    adb = Adb("adb")
    monkeypatch.setattr(adb, "shell", AsyncMock(return_value="123"))
    start = AsyncMock()
    monkeypatch.setattr(adb, "start", start)

    async def read_one_line():
        process = Mock(returncode=None)
        process.stdout, process.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        process.wait = AsyncMock(return_value=-1)

        def kill():
            process.returncode = -1
            process.stdout.feed_eof()
            process.stderr.feed_eof()

        process.kill.side_effect = kill
        process.stdout.feed_data(b"12-07 10:15:20.123 E/Calendar( 123): example\r\n")
        start.return_value = process
        async with aclosing(stream_logcat(adb, "com.example.app", "e")) as logs:
            assert await anext(logs) == "12-07 10:15:20.123 E/Calendar( 123): example"
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()

    asyncio.run(read_one_line())
    start.assert_awaited_once_with("logcat", "-v", "time", "--pid=123", "*:E", stdin=asyncio.subprocess.DEVNULL)


def test_logcat_filters_multiple_pids_and_surfaces_errors(monkeypatch):
    adb = Adb("adb")
    monkeypatch.setattr(adb, "shell", AsyncMock(return_value="123 456"))
    start = AsyncMock()
    monkeypatch.setattr(adb, "start", start)

    async def collect():
        process = Mock(returncode=1)
        process.wait = AsyncMock(return_value=1)
        process.stdout, process.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        process.stdout.feed_data(b"12-07 10:15:20.123 W/Calendar( 789): excluded\n"
                                 b"12-07 10:15:20.123 W/Calendar( 456): included\n")
        process.stderr.feed_data(b"device offline")
        process.stdout.feed_eof()
        process.stderr.feed_eof()
        start.return_value = process
        logs = stream_logcat(adb, "com.example.app", "W")
        assert (await anext(logs)).endswith("included")
        with pytest.raises(AdbError, match="device offline"):
            await anext(logs)

    asyncio.run(collect())
    start.assert_awaited_once_with("logcat", "-v", "time", "*:W", stdin=asyncio.subprocess.DEVNULL)

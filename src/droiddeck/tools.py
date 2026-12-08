"""Screenshots, mirroring, file transfers, and live logcat."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys

from .adb import Adb, AdbError
from .packages import validate_package


_TRANSFER_FOLDERS = (PurePosixPath("/sdcard/Download"), PurePosixPath("/sdcard/DCIM/Camera"))
_LOG_PID = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d+ [VDIWEFAS]/.*?\(\s*(\d+)\):")


async def take_screenshot(adb: Adb, *, directory: Path | None = None) -> Path:
    """Save the device's PNG on the desktop, or in an explicitly chosen directory."""
    png = await adb.run_bytes("exec-out", "screencap", "-p")
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AdbError("The device did not return a PNG screenshot.")
    folder = directory if directory is not None else Path.home() / "Desktop"
    path = folder / f"droiddeck-{datetime.now():%Y%m%d-%H%M%S}.png"

    def save() -> None:
        folder.mkdir(parents=True, exist_ok=True)
        image = path.open("xb")
        try:
            with image:
                image.write(png)
        except OSError:
            path.unlink(missing_ok=True)
            raise

    await asyncio.to_thread(save)
    return path


async def launch_scrcpy(adb: Adb) -> asyncio.subprocess.Process | str:
    """Start detached mirroring, or return platform-specific installation guidance."""
    executable = shutil.which("scrcpy")
    if executable is None:
        if sys.platform == "win32":
            return "winget install --exact Genymobile.scrcpy"
        if sys.platform == "darwin":
            return "brew install scrcpy"
        return "Install scrcpy for your distribution: https://github.com/Genymobile/scrcpy/blob/master/doc/linux.md"

    command = [executable]
    if adb.serial:
        command.extend(("--serial", adb.serial))
    env = dict(os.environ, ADB=adb.executable)
    try:
        return await adb.children.spawn(
            *command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            if sys.platform == "win32" else 0,
            start_new_session=sys.platform != "win32",
        )
    except OSError as exc:
        raise AdbError(f"Could not start scrcpy: {exc}") from exc


def _transfer_path(path: str) -> PurePosixPath:
    target = PurePosixPath(path)
    if ".." in target.parts or not any(target == root or root in target.parents for root in _TRANSFER_FOLDERS):
        raise ValueError("Select a file in /sdcard/Download or /sdcard/DCIM/Camera.")
    return target


async def list_files(adb: Adb, remote_folder: str = "/sdcard/Download") -> list[str]:
    folder = _transfer_path(remote_folder)
    output = await adb.run_bytes("shell", "find", str(folder), "-maxdepth", "1", "-type", "f", "-print0")
    prefix = f"{folder}/"
    files = (entry.removeprefix(prefix) for entry in output.decode("utf-8").split("\0")
             if entry.startswith(prefix))
    return sorted(set(files), key=str.casefold)


async def push_file(adb: Adb, local_path: str | Path, remote_path: str = "/sdcard/Download") -> str:
    source = Path(local_path).expanduser().resolve()
    if not source.is_file():
        raise ValueError("Select an existing local file to push.")
    target = _transfer_path(remote_path)
    destination = str(target)
    if target in _TRANSFER_FOLDERS or remote_path.endswith("/"):
        destination += "/"
    return await adb.run("push", str(source), destination, timeout=None)


async def pull_file(adb: Adb, remote_path: str, local_path: str | Path) -> str:
    source = _transfer_path(remote_path)
    if source in _TRANSFER_FOLDERS or remote_path.endswith("/"):
        raise ValueError("Select a device file to pull.")
    destination = Path(local_path).expanduser().resolve()
    return await adb.run("pull", str(source), str(destination), timeout=None)


async def _error_tail(stream: asyncio.StreamReader) -> bytes:
    tail = b""
    while chunk := await stream.read(4096):
        tail = (tail + chunk)[-4096:]
    return tail


async def stream_logcat(adb: Adb, package: str | None = None, level: str = "V") -> AsyncIterator[str]:
    """Follow logcat at or above a priority, optionally for an active app's PIDs."""
    level = level.upper()
    if level not in {"V", "D", "I", "W", "E", "F"}:
        raise ValueError("Choose a log priority: V, D, I, W, E, or F.")

    pids: set[str] = set()
    if package is not None:
        validate_package(package)
        try:
            pid_output = await adb.shell("pidof", package)
        except AdbError as exc:
            raise AdbError(f"Could not find a running process for {package}. {exc}") from exc
        pids = {pid for pid in pid_output.split() if re.fullmatch(r"[1-9][0-9]*", pid)}
        if not pids:
            raise AdbError(f"No running process for {package}. Open the app before streaming its logs.")

    args = ["logcat", "-v", "time"]
    if len(pids) == 1:
        args.append(f"--pid={next(iter(pids))}")
    args.append(f"*:{level}")
    process = await adb.start(*args, stdin=asyncio.subprocess.DEVNULL)
    assert process.stdout is not None and process.stderr is not None
    stderr = asyncio.create_task(_error_tail(process.stderr))
    try:
        async for raw_line in process.stdout:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if len(pids) > 1:
                match = _LOG_PID.match(line)
                if match is None or match[1] not in pids:
                    continue
            yield line
        if await process.wait() != 0:
            detail = (await stderr).decode("utf-8", errors="replace").strip()
            raise AdbError(detail or "ADB logcat exited unexpectedly.")
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.stdout.read()
            await process.wait()
        await stderr

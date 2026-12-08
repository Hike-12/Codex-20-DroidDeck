"""ADB transport, device discovery, and wireless pairing."""

import asyncio
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
import os
from pathlib import Path
import re
import shlex
import shutil


class AdbError(RuntimeError):
    """ADB is unavailable or could not perform the requested operation."""


def find_adb() -> str:
    if executable := shutil.which("adb"):
        return executable

    sdk_paths = [Path(value) for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT")
                 if (value := os.environ.get(key))]
    if local := os.environ.get("LOCALAPPDATA"):
        sdk_paths.append(Path(local) / "Android" / "Sdk")
    sdk_paths.append(Path.home() / "AppData" / "Local" / "Android" / "Sdk")
    if system_drive := os.environ.get("SystemDrive"):
        sdk_paths.append(Path(system_drive + "/Android"))
    for sdk in sdk_paths:
        for executable in (sdk / "platform-tools" / "adb.exe", sdk / "platform-tools" / "adb"):
            if executable.is_file():
                return str(executable)

    raise AdbError("Install Android SDK Platform-Tools and add platform-tools to PATH "
                   "or set ANDROID_HOME. https://developer.android.com/tools/releases/platform-tools")


@dataclass(frozen=True)
class Device:
    serial: str
    state: str
    model: str | None = None
    usb: bool = False


@dataclass(frozen=True)
class WirelessService:
    name: str
    service_type: str
    endpoint: str

    @property
    def pairing(self) -> bool:
        return self.service_type == "_adb-tls-pairing._tcp"


def parse_devices(output: str) -> list[Device]:
    devices = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 2 or line.startswith(("List of devices", "*")):
            continue
        serial, state, *properties = fields
        if state == "no" and properties[:1] == ["permissions"]:
            state = "no permissions"
        details = dict(field.split(":", 1) for field in properties if ":" in field)
        model = details.get("model")
        # Some platform-tools builds omit the usb: field for their USB backend.
        usb = "usb" in details or (":" not in serial and not serial.startswith("emulator-")
                                   and not serial.endswith(("._tcp", "._tcp.")))
        devices.append(Device(serial, state, model.replace("_", " ") if model else None, usb))
    return devices


def validate_endpoint(endpoint: str) -> None:
    match = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9][a-zA-Z0-9.-]*):([0-9]{1,5})", endpoint)
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ValueError("Enter a host and port, for example 192.168.1.10:37123.")
    if match[1].startswith("["):
        IPv6Address(match[1][1:-1])


def parse_mdns_services(output: str) -> list[WirelessService]:
    services = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        name, service_type, endpoint = fields
        service_type = service_type.rstrip(".")
        if service_type not in {"_adb-tls-pairing._tcp", "_adb-tls-connect._tcp", "_adb._tcp"}:
            continue
        try:
            validate_endpoint(endpoint)
        except ValueError:
            continue
        services.append(WirelessService(name, service_type, endpoint))
    return services


def parse_wifi_ip(routes: str, wifi_dump: str = "") -> str | None:
    for line in routes.splitlines():
        fields = line.split()
        if "dev" not in fields or "src" not in fields:
            continue
        interface = fields[fields.index("dev") + 1:][:1]
        source = fields[fields.index("src") + 1:][:1]
        if interface and interface[0].startswith(("wlan", "wifi")) and source:
            try:
                return str(IPv4Address(source[0]))
            except ValueError:
                continue

    for match in re.finditer(r"(?:mWifiInfo|WifiInfo:)\s*[^\r\n]*?\bIP:\s*/?([\d.]+)", wifi_dump):
        try:
            address = IPv4Address(match[1])
        except ValueError:
            continue
        if not address.is_unspecified and not address.is_loopback:
            return str(address)
    return None


class ChildProcesses:
    """Own the client processes for one DroidDeck session, across device switches."""

    def __init__(self) -> None:
        self.active: dict[asyncio.subprocess.Process, asyncio.Task] = {}
        self._abandoned: set[asyncio.Task] = set()
        self.closing = False

    async def spawn(self, *command: str, **options) -> asyncio.subprocess.Process:
        if self.closing:
            raise AdbError("DroidDeck is closing.")
        # Cancellation can land after Windows creates the child but before
        # asyncio returns its handle. Finish spawning so the child can be reaped.
        launch = asyncio.create_task(asyncio.create_subprocess_exec(*command, **options))
        try:
            process = await asyncio.shield(launch)
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(self._reap_launch(launch))
            self._abandoned.add(cleanup)
            cleanup.add_done_callback(self._abandoned.discard)
            await asyncio.shield(cleanup)
            raise
        if self.closing:
            self.kill(process)
            await process.communicate()
            raise AdbError("DroidDeck is closing.")
        if process.returncode is None:
            waiter = asyncio.create_task(process.wait())
            self.active[process] = waiter
            waiter.add_done_callback(lambda _: self.active.pop(process, None))
        return process

    async def _reap_launch(self, launch: asyncio.Task) -> None:
        try:
            process = await launch
        except OSError:
            return
        self.kill(process)
        await process.communicate()

    @staticmethod
    def kill(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    async def close(self) -> None:
        self.closing = True
        await asyncio.gather(*self._abandoned)
        children = list(self.active.items())
        for process, _ in children:
            self.kill(process)
        # Called after the reading workers finish. Drain any residual pipes
        # before awaiting exit (wait alone can block on a full pipe).
        await asyncio.gather(*(process.communicate() for process, _ in children))
        await asyncio.gather(*(waiter for _, waiter in children))


class Adb:
    """An ADB client optionally bound to a device serial via `adb -s`."""

    def __init__(self, executable: str | None = None, *, serial: str | None = None) -> None:
        self.executable = executable or find_adb()
        self.serial = serial
        self.children = ChildProcesses()

    def for_device(self, serial: str) -> "Adb":
        """Create a client pinned to a single device for concurrent work."""
        client = Adb(self.executable, serial=serial)
        client.children = self.children
        return client

    async def start(
        self, *args: str, device: bool = True, stdin: int | None = None
    ) -> asyncio.subprocess.Process:
        command = [self.executable]
        if device and self.serial:
            command.extend(("-s", self.serial))
        try:
            return await self.children.spawn(
                *command, *args, stdin=stdin,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise AdbError(f"Could not start ADB: {exc}") from exc

    async def run_bytes(
        self, *args: str, device: bool = True, timeout: float | None = 30,
        input_data: bytes | None = None,
    ) -> bytes:
        stdin = asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL
        process = await self.start(*args, device=device, stdin=stdin)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(input_data), timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:
            self.children.kill(process)
            await process.communicate()
            if isinstance(exc, TimeoutError):
                raise AdbError(f"ADB {args[0]} timed out.") from exc
            raise
        if process.returncode != 0:
            detail = (stderr or stdout).decode("utf-8", errors="replace").strip()
            raise AdbError(f"ADB {args[0]} failed: {detail or process.returncode}")
        return stdout

    async def run(
        self, *args: str, device: bool = True, timeout: float | None = 30,
        input_data: bytes | None = None,
    ) -> str:
        result = await self.run_bytes(*args, device=device, timeout=timeout, input_data=input_data)
        return result.decode("utf-8", errors="replace").strip()

    async def shell(self, *args: str) -> str:
        return await self.run("shell", shlex.join(args))

    async def list_devices(self) -> list[Device]:
        return parse_devices(await self.run("devices", "-l", device=False))

    async def discover_wireless(self) -> list[WirelessService]:
        output = await self.run("mdns", "services", device=False)
        return parse_mdns_services(output)

    async def pair_device(self, host_port: str, code: str) -> str:
        validate_endpoint(host_port)
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("Enter the six-digit code shown on the phone.")
        output = await self.run("pair", host_port, device=False, input_data=f"{code}\n".encode())
        if "successfully paired" not in output.lower():
            raise AdbError(output or "ADB did not confirm pairing.")
        return output

    async def connect_device(self, host_port: str) -> str:
        validate_endpoint(host_port)
        output = await self.run("connect", host_port, device=False)
        if not output.lower().startswith(("connected to ", "already connected to ")):
            raise AdbError(output or "ADB did not confirm the connection.")
        self.serial = host_port
        return output

    async def disconnect_device(self, host_port: str | None = None) -> str:
        if host_port is None:
            host_port = self.serial
        if host_port is None:
            wireless = [device.serial for device in await self.list_devices() if not device.usb
                        and not device.serial.startswith("emulator-")]
            if len(wireless) != 1:
                raise AdbError("Select one wireless device to disconnect.")
            host_port = wireless[0]
        if not host_port.endswith(("._adb-tls-connect._tcp", "._adb-tls-connect._tcp.")):
            validate_endpoint(host_port)
        elif not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", host_port):
            raise ValueError("Invalid ADB device serial.")
        output = await self.run("disconnect", host_port, device=False)
        if not output.lower().startswith("disconnected "):
            raise AdbError(output or "ADB did not confirm the disconnection.")
        if self.serial == host_port:
            self.serial = None
        return output

    async def switch_usb_to_wifi(self) -> str:
        devices = [device for device in await self.list_devices() if device.usb
                   and device.state == "device" and self.serial in (None, device.serial)]
        if len(devices) != 1:
            raise AdbError("Select one authorized USB device before switching to Wi-Fi.")
        usb = self.for_device(devices[0].serial)
        try:
            routes = await usb.shell("ip", "route")
        except AdbError:
            routes = ""
        address = parse_wifi_ip(routes)
        if address is None:
            address = parse_wifi_ip("", await usb.shell("dumpsys", "wifi"))
        if address is None:
            raise AdbError("Could not find the phone's Wi-Fi IP. Connect the phone to Wi-Fi first.")
        await usb.run("tcpip", "5555")
        endpoint = f"{address}:5555"
        for _ in range(4):
            try:
                await self.connect_device(endpoint)
                return endpoint
            except AdbError:
                await asyncio.sleep(0.5)
        await self.connect_device(endpoint)
        return endpoint

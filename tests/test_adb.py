import asyncio
import os
import sys
from unittest.mock import AsyncMock

import pytest

from droiddeck.adb import Adb, AdbError, find_adb, parse_devices, parse_mdns_services, parse_wifi_ip


def test_sdk_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    platform_tools = tmp_path / "platform-tools"
    platform_tools.mkdir()
    adb = platform_tools / ("adb.exe" if os.name == "nt" else "adb")
    adb.touch()
    assert find_adb() == str(adb)


def test_devices_include_usb_and_wireless_states():
    devices = parse_devices(
        "List of devices attached\r\n"
        "a1 device usb:1-2 product:stone model:POCO_X6 transport_id:1\r\n"
        "a2 unauthorized transport_id:2\r\n"
        "192.168.1.10:43210 offline transport_id:3\r\n"
        "adb-a3-xyz._adb-tls-connect._tcp device product:stone\r\n"
    )
    assert [(device.serial, device.state, device.model, device.usb) for device in devices] == [
        ("a1", "device", "POCO X6", True), ("a2", "unauthorized", None, True),
        ("192.168.1.10:43210", "offline", None, False),
        ("adb-a3-xyz._adb-tls-connect._tcp", "device", None, False),
    ]


def test_mdns_separates_pair_and_connect_endpoints():
    services = parse_mdns_services(
        "List of discovered mdns services\r\n"
        "phone-a\t_adb-tls-pairing._tcp.\t192.168.1.10:37123\r\n"
        "phone-b\t_adb-tls-connect._tcp\t[fd12::1]:43210\r\n"
        "bad-port\t_adb-tls-pairing._tcp\t192.168.1.10:99999\r\n"
        "other\t_http._tcp\t192.168.1.10:8080\r\n"
    )
    assert [(service.endpoint, service.pairing) for service in services] == [
        ("192.168.1.10:37123", True), ("[fd12::1]:43210", False),
    ]


def test_wifi_ip_prefers_wlan_route_and_can_use_wifi_info():
    assert parse_wifi_ip("10.0.0.0/8 dev tun0 src 10.0.0.1\n"
                         "192.168.1.0/24 dev wlan0 proto kernel src 192.168.1.10") == "192.168.1.10"
    assert parse_wifi_ip("", "mWifiInfo SSID: Home, IP: /192.168.1.11, RSSI: -49") == "192.168.1.11"
    assert parse_wifi_ip("default dev wlan0\n10.0.0.0/8 dev tun0 src 10.0.0.1") is None


def test_pair_sends_code_on_stdin(monkeypatch):
    adb = Adb("adb", serial="usb-serial")
    process = AsyncMock(returncode=0)
    process.communicate.return_value = (b"Enter pairing code: Successfully paired to device", b"")
    start = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)

    asyncio.run(adb.pair_device("192.168.1.10:37123", "001234"))

    assert start.await_args.args == ("adb", "pair", "192.168.1.10:37123")
    process.communicate.assert_awaited_once_with(b"001234\n")


def test_failed_connect_leaves_selected_serial_unchanged(monkeypatch):
    adb = Adb("adb", serial="usb-serial")
    monkeypatch.setattr(adb, "run", AsyncMock(return_value="failed to connect to device"))
    with pytest.raises(AdbError, match="failed to connect"):
        asyncio.run(adb.connect_device("192.168.1.10:43210"))
    assert adb.serial == "usb-serial"


def test_mdns_discovery_uses_host_transport(monkeypatch):
    adb = Adb("adb", serial="usb-serial")
    process = AsyncMock(returncode=0)
    process.communicate.return_value = (
        b"List of discovered mdns services\nphone\t_adb-tls-pairing._tcp\t192.168.1.10:37123\n", b"",
    )
    start = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)

    services = asyncio.run(adb.discover_wireless())

    assert [service.endpoint for service in services] == ["192.168.1.10:37123"]
    assert start.await_args.args == ("adb", "mdns", "services")


def test_repeated_cancellation_during_spawn_reaps_child(monkeypatch):
    async def verify():
        adb = Adb("adb")
        started, finish = asyncio.Event(), asyncio.Event()
        children = []
        create = asyncio.create_subprocess_exec

        async def delayed(*args, **kwargs):
            process = await create(*args, **kwargs)
            children.append(process)
            started.set()
            await finish.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
        task = asyncio.create_task(adb.children.spawn(sys.executable, "-c", "import time; time.sleep(60)"))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await adb.children.close()
        assert children[0].returncode is not None

    asyncio.run(asyncio.wait_for(verify(), 10))


def test_usb_switch_targets_usb_then_selects_wifi(monkeypatch):
    adb = Adb("adb")
    commands = []

    async def run(client, *args, device=True):
        commands.append((client.serial, args, device))
        if args[0] == "devices":
            return "List of devices attached\nusb-serial device usb:1-2"
        if args[0] == "shell":
            return "192.168.1.0/24 dev wlan0 src 192.168.1.10"
        if args[0] == "connect":
            return "connected to 192.168.1.10:5555"
        return "restarting in TCP mode port: 5555"

    monkeypatch.setattr(Adb, "run", run)
    assert asyncio.run(adb.switch_usb_to_wifi()) == "192.168.1.10:5555"
    assert adb.serial == "192.168.1.10:5555"
    assert commands == [
        (None, ("devices", "-l"), False),
        ("usb-serial", ("shell", "ip route"), True),
        ("usb-serial", ("tcpip", "5555"), True),
        (None, ("connect", "192.168.1.10:5555"), False),
    ]

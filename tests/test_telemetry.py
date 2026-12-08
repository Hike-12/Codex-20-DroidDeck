import asyncio
from unittest.mock import AsyncMock

from droiddeck.adb import Adb
from droiddeck.telemetry import Memory, Storage, parse_battery, parse_meminfo, parse_storage, read_telemetry


BATTERY_DUMP = """Current Battery Service state:
  AC powered: true
  USB powered: false
  Wireless powered: false
  Max charging current: 2000000
  Max charging voltage: 9000000
  status: 2
  level: 73
  scale: 100
  voltage: 4200
  temperature: 315
"""
MEMINFO = "MemTotal:       8000000 kB\nMemFree:        1500000 kB\nMemAvailable:   5000000 kB\n"
STORAGE = "Filesystem Size Used Avail Use% Mounted on\n/dev/block/dm-57 228G 45G 183G 20% /data\n"


def test_battery_limits_are_separate_from_live_measurements():
    battery = parse_battery(BATTERY_DUMP)
    assert (battery.percent, battery.temperature_c, battery.status, battery.plugged) == (73, 31.5, "Charging", True)
    assert (battery.max_charging_current_ma, battery.max_charging_watts) == (2000, 18)
    assert battery.current_ma is None
    assert battery.charging_watts is None

    measured = parse_battery(BATTERY_DUMP + "  Current now (uA): -1500000\n")
    assert (measured.current_ma, measured.charging_watts) == (-1500, 6.3)


def test_battery_handles_missing_fields_and_nonstandard_scale():
    battery = parse_battery("USB powered: false\nstatus: 3\nlevel: 12\nscale: 20\nMax charging current: -1")
    assert (battery.percent, battery.status, battery.plugged) == (60, "Discharging", False)
    assert battery.temperature_c is None
    assert battery.max_charging_current_ma is None
    assert parse_battery("level: 12\nscale: 0").percent is None


def test_memory_uses_available_then_falls_back_to_cache_estimate():
    assert parse_meminfo(MEMINFO) == Memory(3000000, 8000000)
    assert parse_meminfo("MemTotal: 100 kB\nMemFree: 10 kB\nBuffers: 5 kB\nCached: 20 kB\nShmem: 2 kB") == Memory(67, 100)
    assert parse_meminfo("MemFree: 10 kB") is None


def test_storage_handles_android_df_and_missing_rows():
    assert parse_storage(STORAGE) == Storage("45G", "183G", "228G")
    assert parse_storage("Filesystem Size Used Avail Use% Mounted on") is None


def test_read_telemetry_uses_selected_device(monkeypatch):
    adb = Adb("adb", serial="192.168.1.10:40001")
    results = {
        "dumpsys battery": BATTERY_DUMP,
        "cat /proc/meminfo": MEMINFO,
        "df -h /data": STORAGE,
        "getprop ro.product.model": "POCO X6",
        "getprop ro.build.version.release": "15",
        "getprop ro.mi.os.version.incremental": "",
        "getprop ro.mi.os.version.name": "OS2.0",
    }

    async def start(*args, **kwargs):
        assert args[:-1] == ("adb", "-s", adb.serial, "shell")
        process = AsyncMock(returncode=0)
        process.communicate.return_value = (results[args[-1]].encode(), b"")
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    sample = asyncio.run(read_telemetry(adb))
    assert (sample.model, sample.android_version, sample.hyperos_version) == ("POCO X6", "15", "OS2.0")
    assert sample.battery.percent == 73
    assert sample.memory == Memory(3000000, 8000000)
    assert sample.storage == Storage("45G", "183G", "228G")

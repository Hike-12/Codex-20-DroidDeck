"""Async snapshots of device identity, battery, memory, and internal storage."""

from dataclasses import dataclass
import re

from .adb import Adb, AdbError


@dataclass(frozen=True)
class Battery:
    percent: float | None
    temperature_c: float | None
    status: str | None
    plugged: bool | None
    current_ma: float | None
    charging_watts: float | None
    max_charging_current_ma: float | None
    max_charging_watts: float | None


@dataclass(frozen=True)
class Memory:
    used_kib: int
    total_kib: int


@dataclass(frozen=True)
class Storage:
    used: str
    free: str
    total: str


@dataclass(frozen=True)
class Telemetry:
    battery: Battery
    memory: Memory | None
    storage: Storage | None
    model: str | None
    android_version: str | None
    hyperos_version: str | None
    wifi_rssi_dbm: int | None = None


def parse_battery(output: str) -> Battery:
    values = dict(re.findall(r"^\s*([^:\r\n]+): *([^\r\n]+)", output, re.MULTILINE))
    values = {key.strip().lower(): value.strip() for key, value in values.items()}

    def number(key: str) -> int | None:
        value = values.get(key, "")
        return int(value) if re.fullmatch(r"-?[0-9]+", value) else None

    level = number("level")
    scale = number("scale") if "scale" in values else 100
    percent = 100 * level / scale if level is not None and scale and 0 <= level <= scale else None
    temperature = number("temperature")
    status = {1: "Unknown", 2: "Charging", 3: "Discharging", 4: "Not charging", 5: "Full"}.get(
        number("status")
    )
    power_sources = [values[key] for key in ("ac powered", "usb powered", "wireless powered", "dock powered")
                     if values.get(key) in ("true", "false")]
    current_ua = number("current now (ua)")
    if current_ua is None:
        current_ua = number("current now")
    voltage_mv = number("voltage")
    max_current_ua = number("max charging current")
    max_voltage_uv = number("max charging voltage")
    return Battery(
        percent=percent,
        temperature_c=temperature / 10 if temperature is not None else None,
        status=status,
        plugged="true" in power_sources if power_sources else None,
        current_ma=current_ua / 1_000 if current_ua is not None else None,
        charging_watts=abs(current_ua) * voltage_mv / 1e9
        if status == "Charging" and current_ua is not None and voltage_mv and voltage_mv > 0 else None,
        max_charging_current_ma=max_current_ua / 1_000 if max_current_ua and max_current_ua > 0 else None,
        max_charging_watts=max_current_ua * max_voltage_uv / 1e12
        if max_current_ua and max_voltage_uv and max_current_ua > 0 and max_voltage_uv > 0 else None,
    )


def parse_meminfo(output: str) -> Memory | None:
    values = {key: int(value) for key, value in re.findall(r"^(\w+):[ \t]+(\d+)[ \t]+kB\b", output, re.MULTILINE)}
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable")
    if available is None and "MemFree" in values:
        available = sum(values.get(key, 0) for key in ("MemFree", "Buffers", "Cached", "SReclaimable"))
        available -= values.get("Shmem", 0)
    if total <= 0 or available is None:
        return None
    return Memory(total - min(total, max(0, available)), total)


def parse_storage(output: str) -> Storage | None:
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 5 and re.fullmatch(r"\d+%", fields[-2]) and fields[-1].startswith("/"):
            total, used, free = fields[-5:-2]
            if all(re.fullmatch(r"\d+(?:\.\d+)?[KMGTPE]?", size, re.IGNORECASE) for size in (total, used, free)):
                return Storage(used, free, total)
    return None


_STATS = (
    ("battery", "dumpsys battery"), ("memory", "cat /proc/meminfo"),
    ("storage", "df -h /data"), ("wifi", "cmd wifi status 2>/dev/null"),
)
_IDENTITY = (
    ("model", "getprop ro.product.model"), ("android", "getprop ro.build.version.release"),
    ("hyperos", "getprop ro.mi.os.version.incremental"), ("os_name", "getprop ro.mi.os.version.name"),
)


def parse_telemetry(output: str, previous: Telemetry | None = None) -> Telemetry:
    chunks = re.split(r"(?m)^__DROIDDECK_(\w+)__\r?$", output)
    sections = {key: value.strip() for key, value in zip(chunks[1::2], chunks[2::2])}
    if "end" not in sections or not all(name in sections for name, _ in _STATS):
        raise AdbError("ADB closed before the telemetry snapshot was complete.")
    match = re.search(r"\bRSSI:\s*(-?\d+)\b", sections["wifi"], re.IGNORECASE)
    rssi = int(match[1]) if match else None
    return Telemetry(
        parse_battery(sections["battery"]), parse_meminfo(sections["memory"]),
        parse_storage(sections["storage"]), previous.model if previous else sections.get("model") or None,
        previous.android_version if previous else sections.get("android") or None,
        previous.hyperos_version if previous else sections.get("hyperos") or sections.get("os_name") or None,
        rssi if rssi is not None and -126 <= rssi < 0 else None,
    )


async def read_telemetry(adb: Adb, previous: Telemetry | None = None) -> Telemetry:
    commands = _STATS if previous else _STATS + _IDENTITY
    script = "; ".join(f"echo __DROIDDECK_{key}__; {command}" for key, command in commands)
    output = await adb.run("shell", script + "; echo __DROIDDECK_end__", timeout=6)
    return parse_telemetry(output, previous)

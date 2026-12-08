"""App inventory and reversible package-state changes for Android user 0."""

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
import re

from .adb import Adb, AdbError


class Safety(StrEnum):
    SAFE = "Recommended / Safe"
    CAUTION = "Caution"
    PROTECTED = "Protected System"


HYPEROS_SAFETY: dict[str, Safety] = {
    "com.miui.msa.global": Safety.SAFE,
    "com.miui.analytics": Safety.SAFE,
    "com.xiaomi.mipicks": Safety.SAFE,
    "com.facebook.appmanager": Safety.SAFE,
    "com.facebook.services": Safety.SAFE,
    "com.facebook.system": Safety.SAFE,
    "com.miui.daemon": Safety.CAUTION,
    "com.miui.yellowpage": Safety.CAUTION,
    "com.miui.cleanmaster": Safety.CAUTION,
    "com.miui.cloudservice": Safety.CAUTION,
    "com.miui.micloudsync": Safety.CAUTION,
    "com.miui.systemAdSolution": Safety.CAUTION,
    "com.miui.thememanager": Safety.CAUTION,
    "com.xiaomi.account": Safety.CAUTION,
    "com.xiaomi.discover": Safety.CAUTION,
    "com.xiaomi.market": Safety.CAUTION,
    "com.xiaomi.xmsf": Safety.CAUTION,
    "android": Safety.PROTECTED,
    "com.android.phone": Safety.PROTECTED,
    "com.android.shell": Safety.PROTECTED,
    "com.android.settings": Safety.PROTECTED,
    "com.android.systemui": Safety.PROTECTED,
    "com.android.permissioncontroller": Safety.PROTECTED,
    "com.google.android.permissioncontroller": Safety.PROTECTED,
    "com.android.packageinstaller": Safety.PROTECTED,
    "com.google.android.packageinstaller": Safety.PROTECTED,
    "com.android.networkstack": Safety.PROTECTED,
    "com.google.android.networkstack": Safety.PROTECTED,
    "com.google.android.gms": Safety.PROTECTED,
    "com.miui.home": Safety.PROTECTED,
    "com.mi.android.globallauncher": Safety.PROTECTED,
    "com.miui.packageinstaller": Safety.PROTECTED,
    "com.miui.securitycenter": Safety.PROTECTED,
    "com.miui.securitycore": Safety.PROTECTED,
    "com.lbe.security.miui": Safety.PROTECTED,
}


@dataclass(frozen=True)
class Package:
    name: str
    enabled: bool
    safety: Safety


_PACKAGE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*")


def package_safety(name: str) -> Safety:
    if name.startswith(("com.android.providers.", "com.google.android.providers.", "com.android.networkstack.")):
        return Safety.PROTECTED
    return HYPEROS_SAFETY.get(name, Safety.CAUTION)


def parse_package_list(output: str) -> set[str]:
    names = set()
    for line in output.splitlines():
        prefix, _, name = line.strip().partition(":")
        if prefix == "package" and _PACKAGE_NAME.fullmatch(name):
            names.add(name)
    return names


def validate_package(name: str) -> None:
    if not _PACKAGE_NAME.fullmatch(name):
        raise ValueError("Enter an Android package name, for example com.miui.analytics.")


def _check_mutable(name: str) -> None:
    validate_package(name)
    if package_safety(name) is Safety.PROTECTED:
        raise AdbError(f"{name} is a protected system package.")


async def list_packages(adb: Adb, *, user_only: bool = False) -> list[Package]:
    third_party = ("-3",) if user_only else ()
    enabled, disabled = await asyncio.gather(
        adb.shell("pm", "list", "packages", "-e", *third_party, "--user", "0"),
        adb.shell("pm", "list", "packages", "-d", *third_party, "--user", "0"),
    )
    return _packages_from_lists(enabled, disabled)


def _packages_from_lists(enabled: str, disabled: str) -> list[Package]:
    enabled_names, disabled_names = parse_package_list(enabled), parse_package_list(disabled)
    return [Package(name, name not in disabled_names, package_safety(name))
            for name in sorted(enabled_names | disabled_names)]


async def read_inventory(adb: Adb) -> tuple[list[Package], set[str]]:
    """Collect package states and third-party membership in one device shell."""
    script = ("pm list packages -e --user 0 && echo __DISABLED__ && "
              "pm list packages -d --user 0 && echo __THIRD_PARTY__ && "
              "pm list packages -3 --user 0 && echo __END__")
    output = await adb.run("shell", script)
    sections = re.split(r"(?m)^__(?:DISABLED|THIRD_PARTY|END)__\r?$", output)
    if len(sections) != 4:
        raise AdbError("Incomplete package inventory.")
    enabled, disabled, third_party, _ = sections
    return _packages_from_lists(enabled, disabled), parse_package_list(third_party)


async def disable_package(adb: Adb, name: str) -> str:
    _check_mutable(name)
    try:
        output = await adb.shell("pm", "disable-user", "--user", "0", name)
    except AdbError as exc:
        raise AdbError(f"Could not disable {name} for user 0. {exc}") from exc
    if "new state: disabled-user" not in output.lower():
        raise AdbError(output or f"Android did not confirm disabling {name}.")
    return output


async def enable_package(adb: Adb, name: str) -> str:
    validate_package(name)
    output = await adb.shell("pm", "enable", "--user", "0", name)
    if "new state: enabled" not in output.lower():
        raise AdbError(output or f"Android did not confirm enabling {name}.")
    return output


async def force_stop(adb: Adb, name: str) -> str:
    _check_mutable(name)
    return await adb.shell("am", "force-stop", "--user", "0", name)


async def clear_cache(adb: Adb, name: str) -> str:
    _check_mutable(name)
    serial = adb.serial
    help_text = await adb.shell("pm", "help")
    if not re.search(r"^\s*clear\s+[^\r\n]*\[--cache-only\]", help_text, re.MULTILINE):
        raise AdbError("This device does not advertise cache-only clearing. Use the app's Storage settings.")
    if adb.serial != serial:
        raise AdbError("The selected device changed. Retry cache clearing on the intended device.")
    output = await adb.shell("pm", "clear", "--user", "0", "--cache-only", name)
    if output != "Success":
        raise AdbError(output or f"Android did not confirm clearing the cache for {name}.")
    return output


async def install_apk(adb: Adb, path: str | Path) -> str:
    apk = Path(path).expanduser().resolve()
    if apk.suffix.lower() != ".apk" or not apk.is_file():
        raise ValueError("Select an existing .apk file.")
    output = await adb.run("install", "-r", str(apk), timeout=None)
    if output.splitlines()[-1:] != ["Success"]:
        raise AdbError(output or "Android did not confirm APK installation.")
    return output

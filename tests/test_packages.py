import asyncio
from unittest.mock import AsyncMock

import pytest

from droiddeck.adb import Adb, AdbError
from droiddeck.packages import read_inventory
from droiddeck.packages import (
    Package, Safety, clear_cache, disable_package, enable_package, force_stop, install_apk, list_packages,
    parse_package_list,
)


def test_parse_package_list_accepts_android_and_rejects_non_package_lines():
    assert parse_package_list("package:android\r\n package:com.miui.analytics\nWarning\n"
                              "package:not a package\npackage:android\n") == {"android", "com.miui.analytics"}


def test_inventory_includes_third_party_and_disabled_in_one_shell(monkeypatch):
    adb = Adb("adb")
    run = AsyncMock(return_value="package:android\r\n__DISABLED__\r\npackage:com.example.app\r\n"
                                 "__THIRD_PARTY__\r\npackage:com.example.app\r\n__END__")
    monkeypatch.setattr(adb, "run", run)
    packages, third_party = asyncio.run(read_inventory(adb))
    assert packages == [Package("android", True, Safety.PROTECTED), Package("com.example.app", False, Safety.CAUTION)]
    assert third_party == {"com.example.app"}
    assert run.await_count == 1


def test_list_packages_combines_enabled_and_disabled(monkeypatch):
    adb = Adb("adb")

    outputs = {
        "pm list packages -e --user 0": b"package:android\npackage:com.example.app",
        "pm list packages -d --user 0": b"package:com.miui.analytics\npackage:com.miui.daemon",
    }

    async def start(*args, **kwargs):
        assert args[:-1] == ("adb", "shell")
        process = AsyncMock(returncode=0)
        process.communicate.return_value = (outputs[args[-1]], b"")
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    assert asyncio.run(list_packages(adb)) == [
        Package("android", True, Safety.PROTECTED),
        Package("com.example.app", True, Safety.CAUTION),
        Package("com.miui.analytics", False, Safety.SAFE),
        Package("com.miui.daemon", False, Safety.CAUTION),
    ]


@pytest.mark.parametrize("name", ["android", "com.android.systemui", "com.android.providers.settings", "com.miui.home"])
def test_disable_blocks_protected_packages_without_running_adb(name, monkeypatch):
    adb = Adb("adb")
    shell = AsyncMock()
    monkeypatch.setattr(adb, "shell", shell)
    with pytest.raises(AdbError, match="protected system package"):
        asyncio.run(disable_package(adb, name))
    shell.assert_not_awaited()


def test_disable_and_enable_target_the_same_user(monkeypatch):
    adb = Adb("adb")
    name = "com.miui.analytics"
    shell = AsyncMock(side_effect=[f"Package {name} new state: disabled-user", f"Package {name} new state: enabled"])
    monkeypatch.setattr(adb, "shell", shell)
    asyncio.run(disable_package(adb, name))
    asyncio.run(enable_package(adb, name))
    assert [call.args for call in shell.await_args_list] == [
        ("pm", "disable-user", "--user", "0", name), ("pm", "enable", "--user", "0", name),
    ]


def test_refused_disable_does_not_try_a_different_operation(monkeypatch):
    adb = Adb("adb")
    shell = AsyncMock(side_effect=AdbError("SecurityException: protected package"))
    monkeypatch.setattr(adb, "shell", shell)
    with pytest.raises(AdbError, match="SecurityException"):
        asyncio.run(disable_package(adb, "com.example.app"))
    shell.assert_awaited_once()


def test_force_stop_validates_the_package_and_targets_user_zero(monkeypatch):
    adb = Adb("adb")
    shell = AsyncMock(return_value="")
    monkeypatch.setattr(adb, "shell", shell)
    with pytest.raises(ValueError):
        asyncio.run(force_stop(adb, "com.example.app; reboot"))
    asyncio.run(force_stop(adb, "com.example.app"))
    shell.assert_awaited_once_with("am", "force-stop", "--user", "0", "com.example.app")


@pytest.mark.parametrize("supported", [True, False])
def test_clear_cache_never_calls_plain_pm_clear(supported, monkeypatch):
    adb = Adb("adb")
    help_text = "  clear [--user USER_ID] [--cache-only] PACKAGE" if supported else "  clear PACKAGE"
    shell = AsyncMock(side_effect=[help_text, "Success"])
    monkeypatch.setattr(adb, "shell", shell)
    if supported:
        assert asyncio.run(clear_cache(adb, "com.example.app")) == "Success"
        assert shell.await_args.args == ("pm", "clear", "--user", "0", "--cache-only", "com.example.app")
    else:
        with pytest.raises(AdbError, match="does not advertise cache-only"):
            asyncio.run(clear_cache(adb, "com.example.app"))
        shell.assert_awaited_once_with("pm", "help")


def test_install_uses_replace_flag_and_preserves_spaces(tmp_path, monkeypatch):
    apk = tmp_path / "My app.apk"
    apk.touch()
    adb = Adb("adb")
    run = AsyncMock(return_value="Performing Streamed Install\nSuccess")
    monkeypatch.setattr(adb, "run", run)

    asyncio.run(install_apk(adb, apk))

    run.assert_awaited_once_with("install", "-r", str(apk), timeout=None)

"""DroidDeck's keyboard-first Textual command center."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from datetime import datetime
import json
from pathlib import Path, PurePosixPath

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, RichLog, Select, Static, TabbedContent, TabPane
from textual.worker import Worker

from .adb import Adb, AdbError, Device, WirelessService, validate_endpoint
from .packages import (
    HYPEROS_SAFETY, Package, Safety, clear_cache, disable_package, enable_package, force_stop,
    install_apk, read_inventory,
)
from .screens import ConfirmDialog, PairDialog, ValueDialog
from .tables import InventoryTable, middle_truncate
from .telemetry import Telemetry, read_telemetry
from .tools import launch_scrcpy, list_files, pull_file, push_file, stream_logcat, take_screenshot


TABS = ("apps", "tools", "logs", "wireless")
FILTERS = ("Bloatware Only", "All User Apps", "Disabled", "All")
SAFETY_LABEL = {Safety.SAFE: "Safe", Safety.CAUTION: "Caution", Safety.PROTECTED: "System"}
DOWNLOADS = "/sdcard/Download"
CAMERA = "/sdcard/DCIM/Camera"
LOG_LIMIT = 1500
LOG_BATCH = 200


class DroidDeckApp(App[None]):
    CSS_PATH = "styles.tcss"
    TITLE = "DroidDeck"
    BINDINGS = [
        *((str(index), f"tab('{tab}')", "") for index, tab in enumerate(TABS, 1)),
        ("p", "command('pair')", "Pair Wi-Fi"), ("s", "command('screenshot')", "Screenshot"),
        ("m", "command('mirror')", "scrcpy"), ("q", "quit", "Quit"),
        ("slash", "command('search')", "Search"), ("f", "command('filter')", "Filter"),
        ("space", "command('space')", "Toggle"), ("d", "command('toggle')", "Enable or disable"),
        ("x", "command('stop')", "Force stop"), ("c", "command('clear')", "Clear"),
        ("a", "command('install')", "Install APK"), ("w", "command('usb-wifi')", "USB to Wi-Fi"),
        ("u", "command('push')", "Push"), ("r", "command('rescan_or_pull')", "Rescan / Pull"),
        ("e", "command('export')", "Export"), ("k", "command('wifi_shortcut')", "Connect"),
        ("escape", "blur_input", "Finish editing"),
    ]

    def __init__(
        self, adb: Adb | None = None, *, recent_path: Path | None = None,
        desktop: Path | None = None,
    ) -> None:
        super().__init__()
        self.adb = adb
        self.target: Adb | None = None
        self.device: Device | None = None
        self.last_sample: Telemetry | None = None
        self.offline_serial: str | None = None
        self.reconnect_endpoint: str | None = None
        self.desktop = desktop if desktop is not None else Path.home() / "Desktop"
        self.recent_path = recent_path if recent_path is not None else Path.home() / ".droiddeck" / "recent-wifi.json"
        self.recent: list[str] = []
        self.packages: dict[str, Package] = {}
        self.user_packages: set[str] = set()
        self.package_filter = 3
        self.package_groups: tuple[list[str], ...] = ([], [], [], [])
        self.search_names: dict[str, str] = {}
        self.services: dict[str, WirelessService] = {}
        self.remote_folder = DOWNLOADS
        self.log_package: str | None = None
        self.log_level = "V"
        self.log_paused = False
        self.log_lines: deque[str] = deque(maxlen=LOG_LIMIT)
        self.pending_logs: deque[str] = deque(maxlen=LOG_LIMIT)
        self.skipped_lines = 0
        self.log_worker: Worker[None] | None = None
        self.jobs: dict[str, Worker[None]] = {}
        self.ready = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="telemetry-bar"):
            yield Static("DROIDDECK", id="brand")
            yield Static("DISCONNECTED", id="device-badge", markup=False)
            yield Static("BAT -- · RAM -- · FREE --", id="telemetry", markup=False)

        with TabbedContent(initial="apps", id="tabs"):
            with TabPane("[1] Apps & Debloat", id="apps"):
                with Horizontal(classes="section-bar"):
                    yield Input(placeholder="Filter packages", id="app-search")
                    yield Button("All", id="filter", classes="compact")
                yield InventoryTable(id="packages", cursor_type="row", zebra_stripes=True)
                yield Static("Connect a device to list packages.", id="package-status", classes="status")

            with TabPane("[2] Quick Tools & Files", id="tools"):
                with Horizontal(id="tools-layout"):
                    with VerticalScroll(id="quick-actions"):
                        yield Button("s  Screenshot → Desktop", id="screenshot", classes="compact tool")
                        yield Button("m  Launch scrcpy", id="mirror", classes="compact tool")
                        yield Button("a  Install APK", id="install", classes="compact tool")
                        yield Button("w  Switch USB → Wi-Fi", id="usb-wifi", classes="compact tool")
                        yield Button("p  Pair Wireless ADB", id="pair-tools", classes="compact tool")
                    with Vertical(id="file-browser"):
                        with Horizontal(classes="section-bar"):
                            yield Button(DOWNLOADS, id="remote-folder", classes="compact")
                            yield Button("u  Push", id="push", classes="compact")
                            yield Button("r  Pull to Desktop", id="pull", classes="compact")
                        yield InventoryTable(id="files", cursor_type="row", show_header=False)
                        yield Static("Connect a device to browse files.", id="file-status", classes="status")

            with TabPane("[3] Live Logcat", id="logs"):
                with Horizontal(classes="section-bar"):
                    yield Input(placeholder="Package filter · Enter to apply", id="log-package")
                    yield Select([("ALL", "V"), ("WARN", "W"), ("ERROR", "E")],
                                 value="V", allow_blank=False, id="log-level")
                yield RichLog(id="log-output", max_lines=LOG_LIMIT, min_width=1, markup=False, wrap=True)
                yield Static("Connect a device to stream logs.", id="log-status", classes="status")

            with TabPane("[4] Wireless Pair", id="wireless"):
                with Horizontal(classes="section-bar"):
                    yield Button("p  Pair by code", id="pair-wireless", classes="compact", variant="primary")
                    yield Button("k  Connect by address", id="connect", classes="compact")
                    yield Button("Disconnect", id="disconnect", classes="compact")
                yield Static("DISCOVERED · ENTER TO PAIR OR CONNECT", classes="section-label")
                yield DataTable(id="services", cursor_type="row")
                yield Static("RECENT · ENTER TO RECONNECT", classes="section-label")
                yield DataTable(id="recents", cursor_type="row", show_header=False)
                yield Static("", id="wireless-status", classes="status")

        with Horizontal(id="keys"):
            yield Static("1–4 Tabs · p Pair Wi-Fi", id="keys-global")
            yield Static("", id="keys-context", markup=False)
            yield Static("q Quit", id="keys-quit")

    def on_mount(self) -> None:
        table = self.query_one("#packages", InventoryTable)
        for label, width in (("STATE", 8), ("SAFETY", 7), ("APP NAME / PACKAGE", 32)):
            table.add_column(label, width=width)
        self.query_one("#files", InventoryTable).add_column("Filename", width=32)
        self.query_one("#services", DataTable).add_columns("TYPE", "ADDRESS", "SERVICE")
        self.query_one("#recents", DataTable).add_column("Address")
        try:
            saved = json.loads(self.recent_path.read_text(encoding="utf-8"))
            if isinstance(saved, list):
                self.recent = [endpoint for endpoint in saved if isinstance(endpoint, str)][:8]
        except (OSError, ValueError):
            pass
        self._render_recents()
        self.ready = True
        self._activate_tab("apps")
        self.set_interval(3, self.refresh_device)
        self.set_interval(5, self.refresh_wireless)
        self.log_view = self.query_one("#log-output", RichLog)
        self.log_timer = self.log_view.set_interval(0.1, self._flush_logs, pause=True)
        if self.adb is None:
            self.call_after_refresh(self._job, "startup", self._find_adb)
        else:
            self.refresh_device()

    async def _find_adb(self) -> None:
        self.adb = await asyncio.to_thread(Adb)
        self.refresh_device()

    async def on_unmount(self) -> None:
        self.ready = False
        workers = tuple(self.workers)
        for worker in workers:
            if not worker.is_cancelled:
                worker.cancel()
        await asyncio.gather(*(worker.wait() for worker in workers), return_exceptions=True)
        if self.adb is not None:
            await self.adb.children.close()

    @property
    def active_tab(self) -> str:
        return self.query_one("#tabs", TabbedContent).active

    def _set_text(self, selector: str, value: str) -> None:
        self.query_one(selector, Static).update(value)

    def _selected_key(self, selector: str) -> str | None:
        table = self.query_one(selector, DataTable)
        if 0 <= table.cursor_row < table.row_count:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if not self.ready or isinstance(self.screen, ModalScreen):
            return False
        if isinstance(self.focused, Input):
            return action == "blur_input"
        if action != "command":
            return True
        command = parameters[0]
        if command == "wifi_shortcut" and self.can_reconnect:
            return True
        if command in {"pair", "screenshot", "mirror"}:
            return True
        allowed = {
            "apps": {"rescan_or_pull", "search", "filter", "space", "toggle", "stop", "clear"},
            "tools": {"rescan_or_pull", "install", "usb-wifi", "push", "pull", "filter"},
            "logs": {"space", "clear", "export"},
            "wireless": {"wifi_shortcut"},
        }
        return command in allowed.get(self.active_tab, set())

    def action_tab(self, tab: str) -> None:
        self.query_one("#tabs", TabbedContent).active = tab

    def action_blur_input(self) -> None:
        self._focus_tab(self.active_tab)

    @on(TabbedContent.TabActivated, "#tabs")
    def tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if self.ready and event.pane.id is not None:
            self._activate_tab(event.pane.id)

    def _focus_tab(self, tab: str) -> None:
        controls = {"apps": "#packages", "tools": "#files", "logs": "#log-output", "wireless": "#services"}
        self.query_one(controls[tab]).focus()

    def _activate_tab(self, tab: str) -> None:
        hints = {
            "apps": "/ Search · f Filter · r Rescan · d Toggle · x Stop · c Cache",
            "tools": "s Shot · m scrcpy · a APK · w USB→Wi-Fi · u Push · r Pull",
            "logs": "Space Pause/Resume · c Clear · e Export",
            "wireless": "Enter Select · k Connect",
        }
        self._set_text("#keys-context", hints[tab])
        self._focus_tab(tab)
        if tab == "tools":
            self.refresh_files()
        elif tab == "logs":
            self._start_logs()
        elif tab == "wireless":
            self.refresh_wireless()

    @staticmethod
    def _transport_lost(error: AdbError) -> bool:
        message = str(error).casefold()
        return any(term in message for term in ("device offline", "closed", "no devices/emulators",
                                                 "connection reset", "broken pipe", "disconnected")) or (
            "device" in message and "not found" in message
        )

    def _toast(self, message: str, *, severity="information", timeout=None) -> None:
        line = " ".join(message.splitlines())
        self.notify(middle_truncate(line, max(8, self.size.width - 5)), severity=severity,
                    timeout=timeout, markup=False)

    def _job(self, group: str, task: Callable[[], Awaitable[None]]) -> None:
        if (worker := self.jobs.get(group)) is not None and not worker.is_finished:
            return

        owner = self.target

        async def run() -> None:
            try:
                await task()
            except (AdbError, OSError, ValueError) as exc:
                if (group in {"packages", "device-tool", "package-action"} and owner is self.target
                        and owner is not None and isinstance(exc, AdbError) and self._transport_lost(exc)):
                    self._mark_offline(owner)
                self._toast(str(exc), severity="error")

        self.jobs[group] = self.run_worker(run, group=group)

    def refresh_device(self) -> None:
        if self.is_running and self.adb is not None:
            self._job("telemetry", self._refresh_device)

    async def _refresh_device(self) -> None:
        assert self.adb is not None
        target = self.target
        preferred = self.adb.serial or self.offline_serial
        if target is None or (preferred and target.serial != preferred):
            serial_at_start = self.adb.serial
            devices = [device for device in await self.adb.list_devices() if device.state == "device"]
            if not self.is_running or self.target is not target or self.adb.serial != serial_at_start:
                return
            selected = next((device for device in devices if device.serial == preferred), None)
            if preferred is None and len(devices) == 1:
                selected = devices[0]
            self._set_device(selected)
            target = self.target
        if target is None:
            return
        try:
            stats = await read_telemetry(target, self.last_sample)
        except AdbError:
            if self.is_running and self.target is target:
                self._mark_offline(target)
            return
        if self.is_running and self.target is target:
            self.last_sample = stats
            self._show_telemetry(stats)

    def _mark_offline(self, target: Adb) -> None:
        if self.target is not target:
            return
        endpoint = None
        if self.device and not self.device.usb:
            try:
                validate_endpoint(self.device.serial)
            except ValueError:
                endpoint = self.recent[0] if self.recent else None
            else:
                endpoint = self.device.serial
        self.offline_serial = target.serial
        self.reconnect_endpoint = endpoint
        self._set_device(None)
        self._set_text("#device-badge", "OFFLINE")
        if self.can_reconnect:
            self._set_text("#keys-global", "1–4 Tabs · k Reconnect")

    @property
    def can_reconnect(self) -> bool:
        return bool(self.reconnect_endpoint or
                    (self.offline_serial or "").rstrip(".").endswith("._adb-tls-connect._tcp"))

    def _set_device(self, device: Device | None) -> None:
        if device is None and self.device is None:
            return
        if device is not None and self.target is not None and device.serial == self.target.serial:
            return
        self.last_sample = None
        if device is not None:
            self.offline_serial = self.reconnect_endpoint = None
            self._set_text("#keys-global", "1–4 Tabs · p Pair Wi-Fi")
        self.device = device
        self.target = self.adb.for_device(device.serial) if device is not None and self.adb is not None else None
        for group in ("packages", "files"):
            if worker := self.jobs.pop(group, None):
                worker.cancel()
        self._set_text("#device-badge", f"{device.model or device.serial} · {'USB' if device.usb else 'WI-FI'}"
                       if device else "DISCONNECTED")
        self._set_text("#telemetry", "BAT -- · RAM -- · FREE --")
        self.packages.clear()
        self.user_packages.clear()
        self._index_packages()
        self.query_one("#files", InventoryTable).load_rows([])
        self._set_text("#file-status", "Loading files…" if device else "Connect a device to browse files.")
        self._clear_log()
        self._stop_logs()
        self._set_text("#log-status", "" if device else "Connect a device to stream logs.")
        if self.target is not None:
            self.refresh_packages()
            if self.active_tab == "tools":
                self.refresh_files()
            elif self.active_tab == "logs":
                self._start_logs()

    def _show_telemetry(self, stats: Telemetry) -> None:
        assert self.device is not None
        device = self.device
        self._set_text("#device-badge", f"{stats.model or device.model or device.serial} · {'USB' if device.usb else 'WI-FI'}")
        battery = f"{stats.battery.percent:.0f}%" if stats.battery.percent is not None else "--"
        if stats.battery.temperature_c is not None:
            battery += f" ({stats.battery.temperature_c:.1f}°C)"
        memory = (f"{stats.memory.used_kib / 1024**2:.1f}/{stats.memory.total_kib / 1024**2:.0f} GB"
                  if stats.memory else "--")
        free = stats.storage.free if stats.storage else "--"
        if free[-1:] in {"K", "M", "G", "T", "P", "E"}:
            free = f"{free[:-1]} {free[-1]}B"
        signal = f" · {stats.wifi_rssi_dbm} dBm" if stats.wifi_rssi_dbm is not None else ""
        self._set_text("#telemetry", f"BAT {battery} · RAM {memory} · FREE {free}{signal}")

    def _require_target(self) -> Adb | None:
        if self.target is None:
            self._toast("Connect a device first.", severity="warning")
        return self.target

    def refresh_packages(self) -> None:
        if self.target is not None:
            target = self.target

            async def refresh() -> None:
                packages, user_apps = await read_inventory(target)
                if self.target is target:
                    self.packages = {package.name: package for package in packages}
                    self.user_packages = user_apps
                    self._index_packages()

            if previous := self.jobs.pop("packages", None):
                if not previous.is_finished:
                    previous.cancel()
            self._job("packages", refresh)

    def _index_packages(self) -> None:
        names = list(self.packages)
        self.search_names = {name: name.casefold() for name in names}
        self.package_groups = (
            [name for name in names if name in HYPEROS_SAFETY and self.packages[name].safety is not Safety.PROTECTED],
            [name for name in names if name in self.user_packages],
            [name for name in names if not self.packages[name].enabled],
            names,
        )
        records = ((p.name, ("ENABLED" if p.enabled else "DISABLED", SAFETY_LABEL[p.safety], p.name))
                   for p in self.packages.values())
        table = self.query_one("#packages", InventoryTable)
        table.load_rows(records, self._matching_names())
        self._package_status(table)

    def _matching_names(self) -> list[str]:
        search = self.query_one("#app-search", Input).value.strip().casefold()
        names = self.package_groups[self.package_filter]
        return [name for name in names if search in self.search_names[name]] if search else names

    def _render_packages(self) -> None:
        table = self.query_one("#packages", InventoryTable)
        table.show_rows(self._matching_names())
        self._package_status(table)

    def _package_status(self, table: DataTable) -> None:
        status = (f"{table.row_count} of {len(self.packages)} packages" if self.target is not None
                  else "Connect a device to list packages.")
        self._set_text("#package-status", status)

    @on(Input.Changed, "#app-search")
    def filter_packages(self) -> None:
        if self.ready:
            self._render_packages()

    @on(Input.Submitted, "#app-search")
    def finish_search(self) -> None:
        self._focus_tab("apps")

    def _cycle_filter(self) -> None:
        self.package_filter = (self.package_filter + 1) % len(FILTERS)
        self.query_one("#filter", Button).label = FILTERS[self.package_filter]
        self._render_packages()

    def _package_action(self, action: str) -> None:
        target = self._require_target()
        selected = self._selected_key("#packages")
        if target is None or selected is None:
            return
        package = self.packages[selected]
        if package.safety is Safety.PROTECTED and (action != "toggle" or package.enabled):
            self._toast(f"{package.name} is a protected system package.", severity="warning")
            return
        if action == "toggle":
            title, operation = ("Disable", disable_package) if package.enabled else ("Enable", enable_package)
        elif action == "stop":
            title, operation = "Force Stop", force_stop
        else:
            title, operation = "Clear Cache", clear_cache

        async def perform() -> None:
            if self.target is not target:
                raise AdbError("The selected device changed. Select the package again.")
            await operation(target, package.name)
            verb = {"Disable": "Disabled", "Enable": "Enabled", "Force Stop": "Stopped", "Clear Cache": "Cleared cache for"}[title]
            suffix = " · reversible" if action == "toggle" else ""
            self._toast(f"{verb} {middle_truncate(package.name, 38)}{suffix}")
            if action == "toggle":
                self.refresh_packages()

        label = f"{package.name}\n{SAFETY_LABEL[package.safety]} · Android user 0"
        self.push_screen(ConfirmDialog(title, label, warning=action != "toggle" or package.enabled),
                         lambda confirmed: self._job("package-action", perform) if confirmed else None)

    def refresh_files(self) -> None:
        if self.target is None:
            return
        target, folder = self.target, self.remote_folder

        async def refresh() -> None:
            try:
                files = await list_files(target, folder)
            except AdbError as exc:
                if self.target is target and self.remote_folder == folder:
                    if self._transport_lost(exc):
                        self._mark_offline(target)
                    else:
                        self._set_text("#file-status", str(exc))
                return
            if self.target is target and self.remote_folder == folder:
                table = self.query_one("#files", InventoryTable)
                table.load_rows((name, (Text(name.replace("\r", "\\r").replace("\n", "\\n")),)) for name in files)
                self._set_text("#file-status", f"{len(files)} files" if files else "No files in this folder.")

        self._job("files", refresh)

    def _switch_folder(self) -> None:
        self.remote_folder = CAMERA if self.remote_folder == DOWNLOADS else DOWNLOADS
        self.query_one("#remote-folder", Button).label = self.remote_folder
        self.query_one("#files", InventoryTable).load_rows([])
        if worker := self.jobs.pop("files", None):
            worker.cancel()
        self.refresh_files()

    def _device_tool(self, action: str) -> None:
        target = self._require_target()
        if target is None:
            return
        folder = self.remote_folder

        async def perform(path: str = "") -> None:
            if self.target is not target:
                raise AdbError("The selected device changed. Retry on the intended device.")
            if action == "screenshot":
                self._toast(f"Saved {await take_screenshot(target, directory=self.desktop)}")
            elif action == "mirror":
                result = await launch_scrcpy(target)
                self._toast(result if isinstance(result, str) else "Started scrcpy.")
            elif action == "install":
                await install_apk(target, path)
                self._toast(f"Installed {Path(path).name}.")
                self.refresh_packages()
            elif action == "push":
                await push_file(target, path, folder)
                self._toast(f"Pushed {Path(path).name} to {folder}.")
                self.refresh_files()
            elif action == "pull":
                destination = self.desktop / path
                if destination.parent != self.desktop or destination.exists():
                    raise ValueError(f"Cannot save {path} to Desktop. Check the filename and existing files.")
                self.desktop.mkdir(parents=True, exist_ok=True)
                await pull_file(target, str(PurePosixPath(folder, path)), destination)
                self._toast(f"Saved {destination}")

        if action in {"install", "push"}:
            title = "Install APK" if action == "install" else "Push File"
            self.push_screen(ValueDialog(title, "Local file path", submit=title),
                             lambda path: self._job("device-tool", lambda: perform(path)) if path else None)
        elif action == "pull":
            if name := self._selected_key("#files"):
                self._job("device-tool", lambda: perform(name))
        else:
            self._job("device-tool", perform)

    def _start_logs(self) -> None:
        if self.target is None or self.log_paused or (self.log_worker and not self.log_worker.is_finished):
            return
        target, package, level = self.target, self.log_package, self.log_level

        async def follow() -> None:
            self._set_text("#log-status", "Streaming" + (f" · {package}" if package else ""))
            try:
                async with aclosing(stream_logcat(target, package, level)) as stream:
                    lines_read = 0
                    async for line in stream:
                        if self.target is target and not self.log_paused:
                            self.log_lines.append(line)
                            if len(self.pending_logs) == LOG_LIMIT:
                                self.skipped_lines += 1
                            self.pending_logs.append(line)
                        lines_read += 1
                        if lines_read % 64 == 0:
                            await asyncio.sleep(0)
            except (AdbError, OSError, ValueError) as exc:
                if self.target is target:
                    if isinstance(exc, AdbError) and self._transport_lost(exc):
                        self._mark_offline(target)
                    else:
                        self._set_text("#log-status", str(exc))
                return
            if self.target is target:
                self._set_text("#log-status", "Stream ended · Space to restart")

        self.log_worker = self.run_worker(follow, group="logcat")
        self.log_timer.resume()

    def _flush_logs(self) -> None:
        if not self.is_running:
            return
        if self.pending_logs and not self.log_paused and self.active_tab == "logs":
            count = min(LOG_BATCH, len(self.pending_logs))
            batch = "\n".join(self.pending_logs.popleft() for _ in range(count))
            self.log_view.write(batch)
            if self.skipped_lines and self.log_worker and not self.log_worker.is_finished:
                self._set_text("#log-status", f"Streaming · {self.skipped_lines:,} display lines skipped")
        if not self.pending_logs and (self.log_worker is None or self.log_worker.is_finished):
            self.log_timer.pause()

    def _stop_logs(self) -> None:
        if self.log_worker is not None:
            self.log_worker.cancel()
            self.log_worker = None

    def _clear_log(self) -> None:
        self.skipped_lines = 0
        self.pending_logs.clear()
        self.log_lines.clear()
        self.query_one("#log-output", RichLog).clear()

    def _toggle_log_pause(self) -> None:
        if self._require_target() is None:
            return
        if not self.log_worker or self.log_worker.is_finished:
            self.log_paused = False
            self._start_logs()
            return
        self.log_paused = not self.log_paused
        self._set_text("#log-status", "Paused" if self.log_paused else "Streaming")

    @on(Input.Submitted, "#log-package")
    def set_log_package(self, event: Input.Submitted) -> None:
        package = event.value.strip() or None
        if package != self.log_package:
            self.log_package = package
            self._restart_logs()
        self._focus_tab("logs")

    @on(Select.Changed, "#log-level")
    def set_log_level(self, event: Select.Changed) -> None:
        if isinstance(event.value, str) and event.value != self.log_level:
            self.log_level = event.value
            self._restart_logs()

    def _restart_logs(self) -> None:
        self._stop_logs()
        self._clear_log()
        self.log_paused = False
        self._start_logs()

    def _export_log(self) -> None:
        if not self.log_lines:
            self._toast("No log lines to export.", severity="warning")
            return
        lines = tuple(self.log_lines)

        def write() -> Path:
            self.desktop.mkdir(parents=True, exist_ok=True)
            output = self.desktop / f"droiddeck-logcat-{datetime.now():%Y%m%d-%H%M%S}.txt"
            with output.open("x", encoding="utf-8") as file:
                file.write("\n".join(lines) + "\n")
            return output

        async def perform() -> None:
            self._toast(f"Saved {await asyncio.to_thread(write)}")

        self._job("export", perform)

    def refresh_wireless(self) -> None:
        if self.is_running and self.ready and self.active_tab == "wireless" and self.adb is not None:
            self._job("discovery", self._refresh_wireless)

    async def _refresh_wireless(self) -> None:
        assert self.adb is not None
        table = self.query_one("#services", DataTable)
        previous = self._selected_key("#services")
        try:
            services = await self.adb.discover_wireless()
        except AdbError as exc:
            self.services.clear()
            table.clear()
            self._set_text("#wireless-status", str(exc))
            return
        self.services = {service.endpoint: service for service in services}
        table.clear()
        for endpoint, service in self.services.items():
            table.add_row("Pair" if service.pairing else "Connect", Text(endpoint), Text(service.name), key=endpoint)
            if previous == endpoint:
                table.move_cursor(row=table.row_count - 1, scroll=False)
        self._set_text("#wireless-status", "" if services else
                       "No devices discovered. Already paired? Press k and enter the main Wireless debugging address.")

    def _render_recents(self) -> None:
        table = self.query_one("#recents", DataTable)
        table.clear()
        for endpoint in dict.fromkeys(self.recent):
            table.add_row(Text(endpoint), key=endpoint)

    def _remember_endpoint(self, endpoint: str) -> None:
        self.recent = [endpoint, *(item for item in self.recent if item != endpoint)][:8]
        self._render_recents()
        try:
            self.recent_path.parent.mkdir(parents=True, exist_ok=True)
            pending = self.recent_path.with_suffix(".tmp")
            pending.write_text(json.dumps(self.recent), encoding="utf-8")
            pending.replace(self.recent_path)
        except OSError as exc:
            self._toast(f"Could not save recent Wi-Fi endpoints. {exc}", severity="warning")

    def _require_adb(self) -> Adb | None:
        if self.adb is None:
            self._toast("Install Android SDK Platform-Tools and restart DroidDeck.", severity="warning")
        return self.adb

    async def _connect(self, endpoint: str) -> None:
        assert self.adb is not None
        await self.adb.connect_device(endpoint)
        self._remember_endpoint(endpoint)
        self._toast(f"Connected to {endpoint}.")
        self.refresh_device()

    async def _reconnect(self) -> None:
        assert self.adb is not None
        serial = (self.offline_serial or "").rstrip(".")
        endpoint = self.reconnect_endpoint
        if serial.endswith("._adb-tls-connect._tcp"):
            for service in await self.adb.discover_wireless():
                if f"{service.name}.{service.service_type}" == serial:
                    endpoint = service.endpoint
                    break
        if endpoint is None:
            self._connect_by_address()
        else:
            await self._connect(endpoint)

    def _pair(self, endpoint: str = "") -> None:
        adb = self._require_adb()
        if adb is None:
            return

        async def perform(address: str, code: str) -> None:
            await adb.pair_device(address, code)
            self._toast("Paired. Looking for the connection address.")
            self.refresh_device()
            try:
                services = await adb.discover_wireless()
            except AdbError:
                services = []
            host = address.rsplit(":", 1)[0]
            matches = {service.endpoint for service in services
                       if service.service_type == "_adb-tls-connect._tcp" and service.endpoint.rsplit(":", 1)[0] == host}
            if len(matches) == 1:
                try:
                    await self._connect(matches.pop())
                except AdbError as exc:
                    self._toast(str(exc), severity="error")
                else:
                    self.refresh_wireless()
                    return
            if not isinstance(self.screen, ModalScreen):
                self.call_later(self._connect_by_address)
            self.refresh_wireless()

        self.push_screen(PairDialog(endpoint),
                         lambda values: self._job("connection", lambda: perform(*values)) if values else None)

    @on(DataTable.RowSelected, "#services")
    def wireless_selected(self, event: DataTable.RowSelected) -> None:
        if service := self.services.get(event.row_key.value or ""):
            if service.pairing:
                self._pair(service.endpoint)
            else:
                self._job("connection", lambda: self._connect(service.endpoint))

    @on(DataTable.RowSelected, "#recents")
    def recent_selected(self, event: DataTable.RowSelected) -> None:
        endpoint = event.row_key.value
        if endpoint and self._require_adb():
            self._job("connection", lambda: self._connect(endpoint))

    def _connect_by_address(self) -> None:
        if self._require_adb() is not None:
            self.push_screen(ValueDialog("Connect Wireless ADB", "IP address & port on the main Wireless debugging screen", submit="Connect"),
                             lambda address: self._job("connection", lambda: self._connect(address)) if address else None)

    def _switch_usb(self) -> None:
        adb = self._require_adb()
        if adb is None:
            return

        async def perform() -> None:
            endpoint = await adb.switch_usb_to_wifi()
            self._remember_endpoint(endpoint)
            self._toast(f"Connected to {endpoint}.")
            self.refresh_device()

        self._job("connection", perform)

    def _disconnect(self) -> None:
        adb = self._require_adb()
        device = self.device
        if adb is None or device is None or device.usb:
            self._toast("Select a Wi-Fi device to disconnect.", severity="warning")
            return

        async def perform() -> None:
            await adb.disconnect_device(device.serial)
            self._set_device(None)
            self._toast("Wi-Fi device disconnected.")
            self.refresh_device()

        self._job("connection", perform)

    @on(Button.Pressed)
    def button_pressed(self, event: Button.Pressed) -> None:
        button = event.button.id
        aliases = {"pair-tools": "pair", "pair-wireless": "pair", "remote-folder": "filter"}
        if button:
            self.action_command(aliases.get(button, button))

    def action_command(self, command: str) -> None:
        tab = self.active_tab
        if command == "rescan_or_pull":
            if tab == "apps":
                self.refresh_packages()
                return
            command = "pull"
        if command == "search":
            self.query_one("#app-search", Input).focus()
        elif command == "filter":
            self._cycle_filter() if tab == "apps" else self._switch_folder()
        elif command == "space":
            self._package_action("toggle") if tab == "apps" else self._toggle_log_pause()
        elif command == "clear" and tab == "logs":
            self._clear_log()
        elif command in {"toggle", "stop", "clear"}:
            self._package_action(command)
        elif command in {"screenshot", "mirror", "install", "push", "pull"}:
            self._device_tool(command)
        elif command == "export":
            self._export_log()
        elif command == "pair":
            self._pair()
        elif command == "wifi_shortcut" and self.can_reconnect:
            self._job("connection", self._reconnect)
        elif command in {"connect", "wifi_shortcut"}:
            self._connect_by_address()
        elif command == "disconnect":
            self._disconnect()
        elif command == "usb-wifi":
            self._switch_usb()


def main() -> None:
    DroidDeckApp().run()


if __name__ == "__main__":
    main()

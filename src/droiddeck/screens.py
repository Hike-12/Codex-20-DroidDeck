"""Keyboard-first dialogs used by DroidDeck."""

from typing import Generic, TypeVar

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from .adb import validate_endpoint


Result = TypeVar("Result")


class Dialog(ModalScreen[Result], Generic[Result]):
    BINDINGS = [("escape", "cancel", "Cancel")]

    def action_cancel(self) -> None:
        self.dismiss()

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_cancel()


class ConfirmDialog(Dialog[bool]):
    def __init__(self, title: str, detail: str, *, warning: bool = False) -> None:
        super().__init__()
        self.title = title
        self.detail = detail
        self.warning = warning

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.title, classes="dialog-title", markup=False)
            yield Static(self.detail, classes="dialog-detail", markup=False)
            with Horizontal(classes="dialog-actions"):
                yield Button("Cancel", id="cancel")
                yield Button(self.title, id="confirm", variant="error" if self.warning else "primary")

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        self.dismiss(True)


class ValueDialog(Dialog[str]):
    def __init__(self, title: str, label: str, *, initial: str = "", submit: str) -> None:
        super().__init__()
        self.title = title
        self.label = label
        self.initial = initial
        self.submit = submit

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.title, classes="dialog-title", markup=False)
            yield Static(self.label, classes="field-label", markup=False)
            yield Input(self.initial, id="value")
            yield Static("", id="dialog-error", classes="dialog-error", markup=False)
            with Horizontal(classes="dialog-actions"):
                yield Button("Cancel", id="cancel")
                yield Button(self.submit, id="submit-value", variant="primary")

    @on(Input.Submitted, "#value")
    @on(Button.Pressed, "#submit-value")
    def submit_value(self) -> None:
        if value := self.query_one("#value", Input).value.strip():
            self.dismiss(value)
        else:
            self.query_one("#dialog-error", Static).update("Enter a value to continue.")


class PairDialog(Dialog[tuple[str, str]]):
    def __init__(self, endpoint: str = "") -> None:
        super().__init__()
        self.endpoint = endpoint

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Pair Wireless ADB", classes="dialog-title")
            yield Static("Open Wireless debugging → Pair device with pairing code.", classes="dialog-detail")
            yield Static("IP:Port", classes="field-label")
            yield Input(self.endpoint, placeholder="192.168.1.10:37123", id="pair-endpoint")
            yield Static("6-digit Code", classes="field-label")
            yield Input(placeholder="000000", type="integer", password=True, max_length=6, id="pair-code")
            yield Static("", id="dialog-error", classes="dialog-error", markup=False)
            with Horizontal(classes="dialog-actions"):
                yield Button("Cancel", id="cancel")
                yield Button("Pair", id="submit-pair", variant="primary")

    def on_mount(self) -> None:
        field = "#pair-code" if self.endpoint else "#pair-endpoint"
        self.query_one(field, Input).focus()

    @on(Input.Submitted, "#pair-endpoint")
    def focus_code(self) -> None:
        self.query_one("#pair-code", Input).focus()

    @on(Input.Submitted, "#pair-code")
    @on(Button.Pressed, "#submit-pair")
    def submit_pair(self) -> None:
        endpoint = self.query_one("#pair-endpoint", Input).value.strip()
        code = self.query_one("#pair-code", Input).value
        if not endpoint or len(code) != 6 or not code.isascii() or not code.isdigit():
            self.query_one("#dialog-error", Static).update("Enter the pairing address and six digits.")
            return
        try:
            validate_endpoint(endpoint)
        except ValueError as exc:
            self.query_one("#dialog-error", Static).update(str(exc))
            self.query_one("#pair-endpoint", Input).focus()
            return
        self.dismiss((endpoint, code))

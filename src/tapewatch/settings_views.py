"""Save a tape filter and choose which signals should notify the operator."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeVar, cast

from pydantic import ValidationError
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from tapewatch.preferences import NAME_LIMIT, AlertRule, scanner_name
from tapewatch.themes import palette

if TYPE_CHECKING:
    from tapewatch.app import TapeWatchApp

SAVE_ERROR = "Couldn't save preferences. Check that the file is readable and writable."


Result = TypeVar("Result")


class SettingsModal(ModalScreen[Result]):
    @property
    def desk(self) -> TapeWatchApp:
        return cast("TapeWatchApp", self.app)

    def on_resize(self) -> None:
        self.set_class(self.size.height < 30, "short")

    def _status(self, message: str, *, warning: bool = False) -> None:
        self.query_one(".settings-status", Static).update(
            Text(message, style=palette().hot if warning else palette().muted)
        )


class ScannersModal(SettingsModal[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel"), ("ctrl+n", "name", "Name current")]
    AUTO_FOCUS = "#scanner-list"

    def __init__(self) -> None:
        super().__init__()
        self.confirm: str | None = None
        self.names: list[str] = []

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="scanners-box", classes="settings-box"):
            yield Static("SAVED SCANNERS", id="modal-title")
            yield Static(
                "Current   ·   " + self.desk.preferences.scan.label, id="modal-hint", markup=False
            )
            yield OptionList(id="scanner-list", markup=False)
            yield Input(
                id="scanner-name", placeholder="Name the current filters", max_length=NAME_LIMIT
            )
            yield Static(id="scanner-status", classes="settings-status", markup=False)
            with Horizontal(id="modal-buttons"):
                yield Button("Delete", id="delete-scan")
                yield Button("Cancel", id="cancel")
                yield Button("Save current", id="save-scan")
                yield Button("Load", variant="primary", id="load-scan")

    def on_mount(self) -> None:
        self._refresh_list()

    def _refresh_list(self) -> None:
        prefs = self.desk.preferences
        p = palette()
        choices = self.query_one(OptionList)
        choices.clear_options()
        self.names = sorted(prefs.scanners, key=str.casefold)
        choices.set_class(not self.names, "empty")
        self.query_one("#save-scan", Button).variant = "default" if self.names else "primary"
        self.query_one("#load-scan", Button).variant = "primary" if self.names else "default"
        for name in self.names:
            line = Text("● " if name == prefs.active else "  ", style=p.accent)
            line.append(name, style=f"bold {p.ink}")
            if prefs.linked_scopes(name):
                line.append("  • Alerts", style=p.accent)
            line.append("\n  " + prefs.scanners[name].label, style=p.muted)
            choices.add_option(Option(line))
        for key in ("#delete-scan", "#load-scan"):
            self.query_one(key, Button).disabled = not self.names
        if self.names:
            choices.highlighted = (
                self.names.index(prefs.active) if prefs.active in self.names else 0
            )
            choices.focus()
            self._status("↑/↓ Choose   Enter Load   Ctrl+N Name current   Esc Cancel")
        else:
            choices.add_option(
                Option("No saved scanners yet. Edit filters with i on the tape.", disabled=True)
            )
            self.action_name()
            self._status("Type a name, then press Enter to save these filters.")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if self.confirm and self.names and self.names[event.option_index] != self.confirm:
            self.confirm = None
            self._status("↑/↓ Choose   Enter Load   Ctrl+N Name current   Esc Cancel")

    def action_name(self) -> None:
        self.confirm = None
        self.query_one(Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_input_submitted(self) -> None:
        self._save()

    def _save(self) -> None:
        try:
            name = scanner_name(self.query_one(Input).value)
            prefs = self.desk.preferences
            updated = prefs.with_scanner(name, prefs.scan)
        except ValueError as exc:
            self._status(str(exc), warning=True)
            self.action_name()
            return
        if self.desk.save_preferences(updated):
            self.dismiss(name)
        else:
            self._status(SAVE_ERROR, warning=True)

    def _delete(self, name: str) -> None:
        try:
            updated = self.desk.preferences.without_scanner(name)
        except ValueError as exc:
            self._status(str(exc), warning=True)
            return
        if self.confirm != name:
            self.confirm = name
            self._status(
                f"Press Delete again to remove “{name}”. Current filters will stay.", warning=True
            )
            return
        if not self.desk.save_preferences(updated):
            self._status(SAVE_ERROR, warning=True)
            return
        self.confirm = None
        self._refresh_list()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.names[event.option_index])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        index = self.query_one(OptionList).highlighted
        if event.button.id == "cancel":
            self.action_cancel()
        elif event.button.id == "save-scan":
            self._save()
        elif index is not None and index < len(self.names):
            if event.button.id == "delete-scan":
                self._delete(self.names[index])
            else:
                self.dismiss(self.names[index])


class RulesModal(SettingsModal[None]):
    BINDINGS = [("escape", "cancel", "Cancel"), ("ctrl+s", "save", "Save")]
    AUTO_FOCUS = "#rule-scope"
    FIELDS = (
        ("Share whale $", "share_notional", "Option whale $", "option_premium"),
        ("Updates / 5m", "repeat_count", "Cooldown sec", "cooldown"),
        ("Reversal $", "reversal_premium", "Imbalance %", "imbalance_pct"),
    )

    def __init__(self) -> None:
        super().__init__()
        self.symbol: str | None = None

    def compose(self) -> ComposeResult:
        prefs = self.desk.preferences
        symbols = list(dict.fromkeys([*self.desk.tickers, *prefs.overrides]))
        scopes = [("Watchlist default", "*")] + [
            (s + ("   ·   Custom" if s in prefs.overrides else "   ·   Inherited"), s)
            for s in symbols
        ]
        names = [("All shares and options", "*")] + [
            (Text(name), str(i)) for i, name in enumerate(prefs.scanners)
        ]
        with VerticalScroll(id="rules-box", classes="settings-box"):
            yield Static("ALERT RULES", id="modal-title")
            yield Static(
                "Choose a scope first. Save each rule before changing scope.", id="modal-hint"
            )
            with Horizontal(classes="filter-row"):
                yield Static("Apply to")
                yield Select(scopes, value="*", allow_blank=False, id="rule-scope")
            with Horizontal(classes="filter-row"):
                yield Static("Scanner")
                yield Select(names, value="*", allow_blank=False, id="rule-scanner")
            for left, attr, right, attr2 in self.FIELDS:
                with Horizontal(classes="filter-row rule-entry"):
                    yield Static(left)
                    yield Input(id=attr)
                    yield Static(right, classes="right-label")
                    yield Input(id=attr2)
            yield Static(id="rule-status", classes="settings-status", markup=False)
            with Horizontal(id="modal-buttons"):
                yield Button("Reset", id="reset-rule")
                yield Button("Cancel", id="cancel")
                yield Button("Save rule", variant="primary", id="save-rule")

    def on_mount(self) -> None:
        self._populate()

    def _populate(self) -> None:
        prefs = self.desk.preferences
        rule = prefs.rule_for(self.symbol) if self.symbol else prefs.default_rule
        for _, first, _, second in self.FIELDS:
            for attr in (first, second):
                value = str(getattr(rule, attr))
                self.query_one("#" + attr, Input).value = value.removesuffix(".0")
        self.query_one("#rule-scanner", Select).value = (
            str(list(prefs.scanners).index(rule.scanner)) if rule.scanner else "*"
        )
        self.query_one("#reset-rule", Button).label = "Inherit" if self.symbol else "Reset"
        self._hint()

    def _hint(self) -> None:
        linked = self.query_one("#rule-scanner", Select).value != "*"
        self.query_one("#share_notional", Input).disabled = linked
        hint = "Linked scanner checks options only." if linked else "Whales require EXEC."
        self._status(
            f"{hint}  0 turns off a trigger.\n"
            "Reversals use 5m directional premium.  Ctrl+S Save    Esc Cancel"
        )

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "rule-scope":
            self.symbol = None if event.value == "*" else str(event.value)
            self._populate()
        else:
            self._hint()

    def action_cancel(self) -> None:
        self.dismiss()

    def on_input_submitted(self) -> None:
        self.action_save()

    def action_save(self) -> None:
        values = {field.id: field.value.strip() for field in self.query(Input)}
        scanner = str(self.query_one("#rule-scanner", Select).value)
        name = None if scanner == "*" else list(self.desk.preferences.scanners)[int(scanner)]
        try:
            rule = AlertRule.model_validate({**values, "scanner": name})
        except ValidationError as exc:
            issue = exc.errors()[0]
            attr = str(issue["loc"][0]) if issue["loc"] else "repeat_count"
            self._status(
                "Use nonnegative values. Updates must be 0 or ≥2.\n"
                "Imbalance must be 0–100%. Cooldown is 0–86400 whole seconds.",
                warning=True,
            )
            self.query_one("#" + attr, Input).focus()
            return
        self._commit(rule)

    def _commit(self, rule: AlertRule | None) -> None:
        prefs = self.desk.preferences.with_rule(self.symbol, rule)
        if self.desk.save_preferences(prefs):
            self.dismiss()
        else:
            self._status(SAVE_ERROR, warning=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save-rule":
            self.action_save()
        elif event.button.id == "reset-rule":
            self._commit(None)
        else:
            self.action_cancel()

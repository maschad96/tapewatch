"""Composable option filters plus TapeWatch's shared sentiment filter."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

from tapewatch.models import SentimentFilter
from tapewatch.scanner import Moneyness, OptionFilters


class FiltersModal(ModalScreen[tuple[OptionFilters, SentimentFilter] | None]):
    BINDINGS = [("escape", "cancel", "Cancel"), ("ctrl+r", "reset", "Reset")]
    AUTO_FOCUS = "#min-premium"

    def __init__(self, filters: OptionFilters, sentiment: SentimentFilter) -> None:
        super().__init__()
        self.current = filters
        self.sentiment = sentiment

    def compose(self) -> ComposeResult:
        f = self.current
        with VerticalScroll(id="filters-box"):
            yield Static("CUSTOM FILTERS", id="modal-title")
            yield Static(
                "Leave limits blank for any value. All conditions must match.", id="modal-hint"
            )
            with Horizontal(classes="filter-row"):
                yield Static("Min premium  $")
                yield Input(str(f.min_premium or ""), placeholder="Any", id="min-premium")
            with Horizontal(classes="filter-row"):
                yield Static("Days to expiry")
                yield Input(str(f.min_dte or ""), placeholder="Min", id="min-dte")
                yield Input(
                    "" if f.max_dte is None else str(f.max_dte), placeholder="Max", id="max-dte"
                )
            with Horizontal(classes="filter-row"):
                yield Static("Moneyness")
                yield Select(
                    [(v.value, v) for v in Moneyness],
                    value=f.moneyness,
                    allow_blank=False,
                    id="moneyness",
                )
            with Horizontal(classes="filter-row"):
                yield Static("Min volume / OI")
                yield Input(str(f.min_volume_oi or ""), placeholder="Any", id="volume-oi")
            with Horizontal(classes="filter-row"):
                yield Static("Tape signal")
                yield Select(
                    [(s.value.title(), s) for s in SentimentFilter],
                    value=self.sentiment,
                    allow_blank=False,
                    id="signal",
                )
            yield Static(
                "Signal applies to both tapes. Other limits apply to options.", id="filter-status"
            )
            with Horizontal(id="modal-buttons"):
                yield Button("Reset", id="reset")
                yield Button("Cancel", id="cancel")
                yield Button("Apply", variant="primary", id="apply")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_reset(self) -> None:
        self.dismiss((OptionFilters(), SentimentFilter.ALL))

    def on_input_submitted(self) -> None:
        self._apply()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "apply":
            self._apply()
        elif event.button.id == "reset":
            self.action_reset()
        else:
            self.action_cancel()

    def _apply(self) -> None:
        def value(name: str) -> str:
            return self.query_one("#" + name, Input).value.strip()

        try:
            low, high = int(value("min-dte") or 0), value("max-dte")
            filt = OptionFilters(
                min_premium=float(value("min-premium") or 0),
                min_dte=low,
                max_dte=int(high) if high else None,
                min_volume_oi=float(value("volume-oi") or 0),
                moneyness=Moneyness(str(self.query_one("#moneyness", Select).value)),
            )
        except (ValueError, OverflowError):
            self.query_one("#filter-status", Static).update(
                "Use nonnegative numbers and whole days. Min DTE must be ≤ max DTE."
            )
            return
        signal = SentimentFilter(str(self.query_one("#signal", Select).value))
        self.dismiss((filt, signal))

"""Versioned local workspace settings. Only explicitly listed fields reach disk."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tapewatch.classifier import OPTION_WHALE_PREMIUM, SHARE_WHALE_NOTIONAL
from tapewatch.models import OptionPrint, SentimentFilter, SharePrint
from tapewatch.scanner import REPEAT_COUNT, OptionFilters

NAME_LIMIT = 32


def scanner_name(value: str) -> str:
    name = " ".join(value.split())
    if not name or len(name) > NAME_LIMIT or not name.isprintable():
        raise ValueError(f"Enter a name with 1–{NAME_LIMIT} printable characters.")
    return name


@dataclass(frozen=True)
class Scan:
    filters: OptionFilters = OptionFilters()
    sentiment: SentimentFilter = SentimentFilter.ALL

    @property
    def label(self) -> str:
        return " · ".join(filter(None, (self.sentiment.value, self.filters.label)))

    def matches(self, item: SharePrint | OptionPrint) -> bool:
        if isinstance(item, OptionPrint) and not self.filters.matches(item):
            return False
        if self.sentiment == SentimentFilter.BULLISH:
            return item.sentiment.is_bullish
        if self.sentiment == SentimentFilter.BEARISH:
            return item.sentiment.is_bearish
        if self.sentiment == SentimentFilter.UNUSUAL:
            return item.is_unusual
        if self.sentiment == SentimentFilter.WHALE:
            return item.is_whale
        return True


class Validated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class AlertRule(Validated):
    """Zero disables a trigger. A linked scanner gates options and silences shares."""

    share_notional: float = Field(default=SHARE_WHALE_NOTIONAL, ge=0)
    option_premium: float = Field(default=OPTION_WHALE_PREMIUM, ge=0)
    repeat_count: int = Field(default=REPEAT_COUNT, ge=0)
    reversal_premium: float = Field(default=50_000, ge=0)
    imbalance_pct: float = Field(default=20, ge=0, le=100)
    cooldown: int = Field(default=300, ge=0, le=86400)
    scanner: str | None = None

    @model_validator(mode="after")
    def validate_repeat(self) -> Self:
        if self.repeat_count == 1:
            raise ValueError("Repeat count must be 0 or at least 2.")
        return self


class Preferences(Validated):
    version: Literal[1] = 1
    theme: str = "midnight"
    sidebar: bool = False
    zoom: Literal["split", "shares", "options"] = "split"
    chain_zoom: Literal["split", "calls", "puts"] = "split"
    strikes: Literal[15, 30] | None = 15
    ticker: str | None = None
    scan: Scan = Scan()
    active: str | None = None
    scanners: dict[str, Scan] = Field(default_factory=dict)
    default_rule: AlertRule = AlertRule()
    overrides: dict[str, AlertRule] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_links(self) -> Self:
        for name in self.scanners:
            if name != scanner_name(name):
                raise ValueError("Invalid scanner name")
        if self.active is not None and self.scanners.get(self.active) != self.scan:
            raise ValueError("Unknown active scanner")
        for rule in (self.default_rule, *self.overrides.values()):
            if rule.scanner is not None and rule.scanner not in self.scanners:
                raise ValueError("Unknown alert scanner")
        return self

    def rule_for(self, symbol: str) -> AlertRule:
        return self.overrides.get(symbol, self.default_rule)

    def with_rule(self, symbol: str | None, rule: AlertRule | None) -> Self:
        if rule and rule.scanner is not None and rule.scanner not in self.scanners:
            raise ValueError("Choose a saved scanner.")
        if symbol is None:
            return self.model_copy(update={"default_rule": rule or AlertRule()})
        overrides = self.overrides.copy()
        if rule is None:
            overrides.pop(symbol, None)
        else:
            overrides[symbol] = rule
        return self.model_copy(update={"overrides": overrides})

    def linked_scopes(self, name: str) -> list[str]:
        links = ["Watchlist"] if self.default_rule.scanner == name else []
        return links + [s for s, rule in self.overrides.items() if rule.scanner == name]

    def with_scanner(self, name: str, scan: Scan) -> Self:
        name = scanner_name(name)
        if any(n.casefold() == name.casefold() for n in self.scanners):
            raise ValueError("Name in use. Choose a different name.")
        return self.model_copy(
            update={
                "scanners": {**self.scanners, name: scan},
                "scan": scan,
                "active": name,
            }
        )

    def without_scanner(self, name: str) -> Self:
        if links := self.linked_scopes(name):
            raise ValueError("Unlink the alert rule first for " + ", ".join(links) + ".")
        scanners = self.scanners.copy()
        scanners.pop(name)
        return self.model_copy(
            update={
                "scanners": scanners,
                "active": None if self.active == name else self.active,
            }
        )


class PreferenceStore:
    def __init__(self, watchlist_path: Path) -> None:
        self.path = watchlist_path.with_name(
            "preferences.json"
            if watchlist_path.name == "watchlist.json"
            else watchlist_path.name + ".preferences.json"
        )
        self.blocked = False

    def load(self) -> Preferences:
        try:
            return Preferences.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return Preferences()
        except (ValueError, OSError, OverflowError):
            # Never overwrite an unreadable file or one created by a newer app.
            self.blocked = True
            return Preferences()

    def save(self, preferences: Preferences) -> None:
        if self.blocked:
            raise OSError("Preferences are read-only")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                dir=self.path.parent, mode="w", encoding="utf-8", delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(preferences.model_dump_json(indent=2) + "\n")
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

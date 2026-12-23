"""Semantic colors shared by Textual's stylesheet and Rich cells."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from textual._context import active_app
from textual.theme import Theme


@dataclass(frozen=True)
class Palette:
    name: str
    surface: str
    stripe: str
    panel: str
    rule: str
    selection: str
    flash: str
    ink: str
    text: str
    muted: str
    dim: str
    accent: str
    put: str
    up: str
    down: str
    hot: str

    def variables(self) -> dict[str, str]:
        return {f"tw-{k}": v for k, v in asdict(self).items() if k != "name"}

    def theme(self, key: str) -> Theme:
        return Theme(
            name=key,
            primary=self.accent,
            secondary=self.put,
            accent=self.accent,
            background=self.surface,
            surface=self.stripe,
            panel=self.panel,
            foreground=self.text,
            success=self.up,
            error=self.down,
            warning=self.hot,
            variables=self.variables(),
        )


MIDNIGHT = Palette(
    name="Midnight",
    surface="#080f1b",
    stripe="#0c1524",
    panel="#111f32",
    rule="#253950",
    selection="#203d59",
    flash="#133342",
    ink="#f0f6ff",
    text="#d1ddec",
    muted="#97acc4",
    dim="#768da8",
    accent="#52d8f5",
    put="#b8a1ef",
    up="#61d6aa",
    down="#ff8991",
    hot="#ffbd50",
)
PALETTES = {
    "midnight": MIDNIGHT,
    "bloomberg-amber": Palette(
        name="Bloomberg Amber",
        surface="#0e0e0e",
        stripe="#151412",
        panel="#201d17",
        rule="#493920",
        selection="#44351e",
        flash="#332c19",
        ink="#fff3dc",
        text="#edcd98",
        muted="#c8aa7c",
        dim="#a18e71",
        accent="#e6a451",
        put="#e2bfa9",
        up="#8cdca3",
        down="#ff9281",
        hot="#ffcf45",
    ),
    "monochrome": Palette(
        name="Monochrome",
        surface="#0b0b0b",
        stripe="#141414",
        panel="#1e1e1e",
        rule="#414141",
        selection="#393939",
        flash="#2a2a2a",
        ink="#ffffff",
        text="#e1e1e1",
        muted="#b9b9b9",
        dim="#959595",
        accent="#f6f6f6",
        put="#c2c2c2",
        up="#eeeeee",
        down="#bcbcbc",
        hot="#ffffff",
    ),
    "high-contrast": Palette(
        name="High Contrast",
        surface="#000000",
        stripe="#0c1016",
        panel="#151e2d",
        rule="#8b9ab0",
        selection="#2c4274",
        flash="#173e46",
        ink="#ffffff",
        text="#ffffff",
        muted="#e3ebff",
        dim="#c3d6ef",
        accent="#41f6ff",
        put="#efabff",
        up="#68ffac",
        down="#ff969c",
        hot="#ffdf36",
    ),
}


def palette() -> Palette:
    """Resolve per app so standalone formatters and simultaneous Pilots also work."""
    app = active_app.get(None)
    return PALETTES.get(app.theme, MIDNIGHT) if app else MIDNIGHT

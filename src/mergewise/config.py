"""Runtime configuration: `<config dir>/config.toml` over built-in defaults.

Config dir: `$MERGEWISE_HOME`, else `$XDG_CONFIG_HOME/mergewise`, else `~/.config/mergewise`.
Data dir: `$MERGEWISE_HOME/data`, else `$XDG_DATA_HOME/mergewise`, else `~/.local/share/mergewise`.
On Windows, without MERGEWISE_HOME, platformdirs decides. Tests always set MERGEWISE_HOME.
"""
import os
import sys
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

import platformdirs

APP = "mergewise"
# A ticket key in a branch name or title (`ABC-123`) links change requests across repos into one review set.
# Tech tokens that look like keys (UTF-8, SHA-256, ISO-8601, HTTP-2, ...) are not tickets.
DEFAULT_TICKET_KEY_REGEX = (
    r"(?<![A-Za-z0-9])(?!(?:UTF|SHA|ISO|PHP|HTTP|AES|RFC|TLS|SSL|MD|CVE|PEP|ES|ECMA|UTC|GMT|X)-\d)"
    r"[A-Z][A-Z0-9]+-\d+(?![A-Za-z0-9])"
)


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    home: Path | None
    config_dir: Path
    data_dir: Path
    port: int = 8766
    tick_s: int = 300
    settle_s: int = 600
    review_timeout_s: int = 1800
    ticket_key_regex: str = DEFAULT_TICKET_KEY_REGEX
    cors_origins: tuple[str, ...] = ("http://localhost:5173",)
    dashboard_url: str | None = None  # [ui] dashboard_url: where "Open dashboard" points
    # Legacy single-host settings (removed with the legacy package).
    host: str | None = None
    user_id: int | None = None


_TOML_KEYS = {f.name for f in fields(Config)} - {"home", "config_dir", "data_dir", "dashboard_url"}
_UI_KEYS = {"dashboard_url"}


def _dirs(home: Path | None) -> tuple[Path, Path]:
    if home is not None:
        return home, home / "data"
    if sys.platform == "win32":
        return Path(platformdirs.user_config_dir(APP)), Path(platformdirs.user_data_dir(APP))
    user = Path.home()
    config_base = Path(os.environ.get("XDG_CONFIG_HOME") or user / ".config")
    data_base = Path(os.environ.get("XDG_DATA_HOME") or user / ".local" / "share")
    return config_base / APP, data_base / APP


def load(home: Path | None = None) -> Config:
    if home is None and os.environ.get("MERGEWISE_HOME"):
        home = Path(os.environ["MERGEWISE_HOME"])
    config_dir, data_dir = _dirs(home)
    values: dict = {}
    path = config_dir / "config.toml"
    if path.is_file():
        with path.open("rb") as f:
            values = tomllib.load(f)
    ui = values.pop("ui", {})
    unknown = sorted(set(values) - _TOML_KEYS) + [f"ui.{k}" for k in sorted(set(ui) - _UI_KEYS)]
    if unknown:
        raise ConfigError(f"{path}: unknown keys {unknown}")
    values.update(ui)
    if "cors_origins" in values:
        values["cors_origins"] = tuple(values["cors_origins"])
    return Config(home=home, config_dir=config_dir, data_dir=data_dir, **values)

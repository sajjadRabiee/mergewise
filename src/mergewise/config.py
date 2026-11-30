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

from mergewise.application.ports.reviewer_agent import Extension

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
    cors_origins: tuple[str, ...] = ()  # browser origins besides the service's own; a dev server must opt in
    dashboard_url: str | None = None  # [ui] dashboard_url: where "Open dashboard" points
    dashboard_dir: str | None = None  # [ui] dashboard_dir: a dashboard build the service serves at /
    herdr: bool = False  # run reviews in Herdr terminals instead of headless
    extensions: tuple[Extension, ...] = ()  # [extensions.<name>]: none ship enabled


_TOML_KEYS = {f.name for f in fields(Config)} - {"home", "config_dir", "data_dir", "dashboard_url", "dashboard_dir",
                                                 "extensions"}
_UI_KEYS = {"dashboard_url", "dashboard_dir"}
_EXTENSION_LISTS = ("allowed_tools", "sandbox_read", "network_hosts")


def _extensions(path: Path, table) -> tuple[Extension, ...]:
    """`[extensions.<name>]`: a prompt fragment plus the tools, read paths and hosts it needs."""
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: [extensions] must be a table of tables")
    out = []
    for name, ext in sorted(table.items()):
        where = f"{path}: [extensions.{name}]"
        if not isinstance(ext, dict) or not isinstance(ext.get("prompt_fragment"), str):
            raise ConfigError(f"{where} needs prompt_fragment")
        unknown = sorted(set(ext) - {"prompt_fragment", *_EXTENSION_LISTS})
        if unknown:
            raise ConfigError(f"{where}: unknown keys {unknown}")
        lists = {}
        for key in _EXTENSION_LISTS:
            value = ext.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"{where}: {key} must be a list of strings")
            lists[key] = list(value)
        out.append(Extension(name, ext["prompt_fragment"], **lists))
    return tuple(out)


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
    extensions = _extensions(path, values.pop("extensions", {}))
    unknown = sorted(set(values) - _TOML_KEYS) + [f"ui.{k}" for k in sorted(set(ui) - _UI_KEYS)]
    if unknown:
        raise ConfigError(f"{path}: unknown keys {unknown}")
    values.update(ui)
    values["extensions"] = extensions
    if "cors_origins" in values:
        values["cors_origins"] = tuple(values["cors_origins"])
    return Config(home=home, config_dir=config_dir, data_dir=data_dir, **values)


def api_token_path(cfg: Config) -> Path:
    return cfg.config_dir / "api-token"


def ensure_api_token(cfg: Config) -> str:
    """The API bearer token in <config dir>/api-token (mode 0600), created with a random value on first use."""
    import secrets

    path = api_token_path(cfg)
    if path.is_file():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    os.chmod(path, 0o600)
    return token

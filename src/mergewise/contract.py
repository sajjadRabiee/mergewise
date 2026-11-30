"""Locate and load the v1 API contract (`api/openapi.yaml`).

The repo root holds the authoritative file. A built wheel carries a copy at `mergewise/api/openapi.yaml`
(hatch force-include), so an installed `mergewise dev-stub` finds it without the source tree.
"""
from functools import cache
from importlib import resources
from pathlib import Path

import yaml


def openapi_path() -> Path:
    packaged = resources.files("mergewise").joinpath("api/openapi.yaml")
    if packaged.is_file():
        return Path(str(packaged))
    source = Path(__file__).resolve().parents[2] / "api" / "openapi.yaml"
    if source.is_file():
        return source
    raise FileNotFoundError("api/openapi.yaml is neither packaged nor in the source tree")


@cache
def load_openapi() -> dict:
    return yaml.safe_load(openapi_path().read_text(encoding="utf-8"))

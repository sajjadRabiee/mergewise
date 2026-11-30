import re

KINDS = ("read", "write")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def check(connection_id: str, kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"secret kind must be one of {KINDS}")
    if not _ID.match(connection_id or ""):
        raise ValueError("bad connection id")

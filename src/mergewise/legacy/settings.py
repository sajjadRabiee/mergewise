"""Review timing the user can change from the dashboard, kept in the `state` table. config.TICK_S and config.SETTLE_S
are the defaults; every reader goes through tick_s()/settle_s() so a saved value applies everywhere at once."""
import sqlite3

from . import config
from .db import get_state

TICK_CHOICES_S = (60, 120, 300, 600, 900, 1800)  # "Check GitLab every" 1, 2, 5, 10, 15, 30 min
SETTLE_CHOICES_S = (0, 120, 300, 600, 1200)  # "Wait after the last push" 0, 2, 5, 10, 20 min
TICK_KEY, SETTLE_KEY = "setting:tick_s", "setting:settle_s"


def _read(conn: sqlite3.Connection, key: str, choices: tuple, default: int) -> int:
    """The saved value; the default when unset or not one of the choices (a hand-edited row cannot break the loop)."""
    try:
        v = int(get_state(conn, key) or "")
    except ValueError:
        return default
    return v if v in choices else default


def tick_s(conn: sqlite3.Connection) -> int:
    """Seconds the review loop waits between GitLab checks."""
    return _read(conn, TICK_KEY, TICK_CHOICES_S, config.TICK_S)


def settle_s(conn: sqlite3.Connection) -> int:
    """Seconds a head must be old before its set is due (the settle window)."""
    return _read(conn, SETTLE_KEY, SETTLE_CHOICES_S, config.SETTLE_S)


def refusal(tick: object, settle: object) -> str | None:
    """Why these values cannot be saved, or None. Only the exact choices, as ints."""
    def ok(v, choices):
        return isinstance(v, int) and not isinstance(v, bool) and v in choices
    if not ok(tick, TICK_CHOICES_S):
        return f"tick_s must be one of {list(TICK_CHOICES_S)}"
    if not ok(settle, SETTLE_CHOICES_S):
        return f"settle_s must be one of {list(SETTLE_CHOICES_S)}"
    return None


def save(conn: sqlite3.Connection, tick: int, settle: int) -> None:
    """Write both values in one transaction: a failure leaves neither changed."""
    why = refusal(tick, settle)
    if why is not None:
        raise ValueError(why)
    with conn:
        conn.executemany("INSERT INTO state(key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                         [(TICK_KEY, str(tick)), (SETTLE_KEY, str(settle))])

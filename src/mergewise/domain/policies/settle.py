"""The settle window: a set is due only once its newest head is `settle_s` old."""
from collections.abc import Iterable
from datetime import datetime


def newest_seen(seen: Iterable[datetime | None]) -> datetime | None:
    """When the newest head of a set was first seen; None when a member has no time yet (just seen)."""
    values = list(seen)
    if not values or any(v is None for v in values):
        return None
    return max(values)


def is_settled(newest: datetime | None, now: datetime, settle_s: int) -> bool:
    if newest is None:
        return settle_s <= 0
    return (now - newest).total_seconds() >= settle_s

"""Review timing the user changes at runtime (tick and settle window), and the service pause."""
from .errors import Invalid

TICK_CHOICES_S = (60, 120, 300, 600, 900, 1800)
SETTLE_CHOICES_S = (0, 120, 300, 600, 1200)
TICK_KEY, SETTLE_KEY = "setting:tick_s", "setting:settle_s"
PAUSED_KEY, PAUSED_BY_USER = "paused_reason", "service_paused"


def connection_pause_key(connection_id: str) -> str:
    """Per connection: posting failed with its write token, so it starts no new reviews."""
    return f"{PAUSED_KEY}:{connection_id}"


def _choice(v, choices) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v in choices


class ServiceSettings:
    def __init__(self, settings, default_tick_s: int, default_settle_s: int, review_timeout_s: int):
        self.repo = settings
        self.default_tick_s = default_tick_s if default_tick_s in TICK_CHOICES_S else 300
        self.default_settle_s = default_settle_s if default_settle_s in SETTLE_CHOICES_S else 600
        self.review_timeout_s = review_timeout_s

    def _read(self, key: str, choices, default: int) -> int:
        try:
            v = int(self.repo.get(key) or "")
        except ValueError:
            return default
        return v if v in choices else default

    def tick_s(self) -> int:
        return self._read(TICK_KEY, TICK_CHOICES_S, self.default_tick_s)

    def settle_s(self) -> int:
        return self._read(SETTLE_KEY, SETTLE_CHOICES_S, self.default_settle_s)

    def as_dict(self) -> dict:
        return {"tick_s": self.tick_s(), "settle_s": self.settle_s(), "review_timeout_s": self.review_timeout_s}

    def save(self, tick_s, settle_s) -> dict:
        """Both values or neither, each one of the exact choices."""
        if not _choice(tick_s, TICK_CHOICES_S):
            raise Invalid(f"tick_s must be one of {list(TICK_CHOICES_S)}")
        if not _choice(settle_s, SETTLE_CHOICES_S):
            raise Invalid(f"settle_s must be one of {list(SETTLE_CHOICES_S)}")
        self.repo.set(TICK_KEY, str(tick_s))
        self.repo.set(SETTLE_KEY, str(settle_s))
        return self.as_dict()

    # -- pause: by the user (no new ticks), or by record (write token broken: no new starts)
    def pause(self, reason: str | None) -> None:
        self.repo.set(PAUSED_BY_USER, reason or "paused")

    def resume(self) -> None:
        self.repo.delete(PAUSED_BY_USER)
        if self.repo.get(PAUSED_KEY) in ("write-token", "write-keychain"):
            self.repo.delete(PAUSED_KEY)  # the user says the token is fixed; record pauses again if it is not

    def paused(self) -> bool:
        return self.repo.get(PAUSED_BY_USER) is not None

    def pause_reason(self) -> str | None:
        return self.repo.get(PAUSED_BY_USER) or self.repo.get(PAUSED_KEY)

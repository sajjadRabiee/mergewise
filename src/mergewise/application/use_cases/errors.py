"""Errors use cases raise; the API maps each to a status and a stable `code`. No message carries a secret."""


class UseCaseError(Exception):
    code = "error"

    def __init__(self, message: str = "", code: str | None = None):
        super().__init__(message or self.code)
        if code:
            self.code = code


class NotFound(UseCaseError):
    code = "not_found"


class Conflict(UseCaseError):
    code = "conflict"


class Invalid(UseCaseError):
    code = "invalid"


class ConnectionRefused(UseCaseError):
    """The host or the token is not usable for this connection (nothing was saved)."""

    code = "connection-refused"

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code, code)


class Busy(UseCaseError):
    """A review is already running; only one runs at a time."""

    code = "busy"

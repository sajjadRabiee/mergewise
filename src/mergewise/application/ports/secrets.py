from typing import Literal, Protocol, runtime_checkable

SecretKind = Literal["read", "write"]


class SecretUnavailable(Exception):
    """The secret store failed (a locked keyring, a backend error): the token may exist but cannot be read now.
    Different from "no token", which get() answers with None. The message never holds a secret."""


@runtime_checkable
class SecretStore(Protocol):
    """Tokens per connection. Never logged, never returned by the API, never stored in the database."""

    def put(self, connection_id: str, kind: SecretKind, value: str) -> None: ...

    def get(self, connection_id: str, kind: SecretKind) -> str | None: ...

    def delete(self, connection_id: str, kind: SecretKind) -> None: ...


def token_env_name(connection_id: str, kind: str) -> str:
    """The environment variable that carries a connection's token when no keyring is usable."""
    return f"MERGEWISE_TOKEN_{connection_id.upper().replace('-', '_')}_{kind.upper()}"

"""Read-only tokens from the environment: MERGEWISE_TOKEN_<CONNECTION_ID>_<READ|WRITE> (id upper-cased, - → _)."""
import os

from mergewise.application.ports.secrets import token_env_name

from ._names import check
from .errors import SecretStoreError


def env_name(connection_id: str, kind: str) -> str:
    check(connection_id, kind)
    return token_env_name(connection_id, kind)


class EnvSecretStore:
    def __init__(self, environ=None):
        self._environ = environ

    @property
    def environ(self):
        return os.environ if self._environ is None else self._environ

    def get(self, connection_id: str, kind: str) -> str | None:
        return self.environ.get(env_name(connection_id, kind)) or None

    def put(self, connection_id: str, kind: str, value: str) -> None:
        raise SecretStoreError(f"set {env_name(connection_id, kind)} in the service environment instead")

    def delete(self, connection_id: str, kind: str) -> None:
        raise SecretStoreError(f"unset {env_name(connection_id, kind)} in the service environment instead")

    def __repr__(self) -> str:
        return "EnvSecretStore()"

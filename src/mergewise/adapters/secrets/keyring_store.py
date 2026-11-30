"""Tokens in the OS keyring: service `mergewise`, account `<connection_id>:<kind>`."""
import keyring
import keyring.errors

from ._names import check
from .errors import SecretStoreError


class KeyringSecretStore:
    def __init__(self, service: str = "mergewise", backend: keyring.backend.KeyringBackend | None = None):
        self.service = service
        self._backend = backend

    @property
    def backend(self):
        return self._backend or keyring.get_keyring()

    def put(self, connection_id: str, kind: str, value: str) -> None:
        check(connection_id, kind)
        try:
            self.backend.set_password(self.service, f"{connection_id}:{kind}", value)
        except Exception:  # noqa: BLE001 - backends raise anything (D-Bus, Keychain); never let it carry the value
            raise SecretStoreError(f"keyring could not store the {kind} token of {connection_id}") from None

    def get(self, connection_id: str, kind: str) -> str | None:
        check(connection_id, kind)
        try:
            return self.backend.get_password(self.service, f"{connection_id}:{kind}")
        except keyring.errors.NoKeyringError:
            return None  # no keyring on this machine at all: the token is simply not here
        except Exception:  # noqa: BLE001 - backends raise anything (D-Bus, Keychain); never let it carry the value
            raise SecretStoreError(f"keyring could not read the {kind} token of {connection_id}") from None

    def delete(self, connection_id: str, kind: str) -> None:
        check(connection_id, kind)
        try:
            self.backend.delete_password(self.service, f"{connection_id}:{kind}")
        except keyring.errors.PasswordDeleteError:
            pass  # nothing stored
        except Exception:  # noqa: BLE001 - backends raise anything (D-Bus, Keychain); never let it carry the value
            raise SecretStoreError(f"keyring could not delete the {kind} token of {connection_id}") from None

    def __repr__(self) -> str:
        return f"KeyringSecretStore(service={self.service!r})"

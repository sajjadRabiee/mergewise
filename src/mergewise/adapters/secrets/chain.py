"""Try several secret stores: get asks each in order (a failing store is skipped); put and delete go to the
first store only."""
from collections.abc import Sequence

from .errors import SecretStoreError


class ChainSecretStore:
    def __init__(self, stores: Sequence):
        if not stores:
            raise ValueError("ChainSecretStore needs at least one store")
        self.stores = list(stores)

    def get(self, connection_id: str, kind: str) -> str | None:
        for store in self.stores:
            try:
                value = store.get(connection_id, kind)
            except SecretStoreError:
                continue
            if value:
                return value
        return None

    def put(self, connection_id: str, kind: str, value: str) -> None:
        self.stores[0].put(connection_id, kind, value)

    def delete(self, connection_id: str, kind: str) -> None:
        self.stores[0].delete(connection_id, kind)

    def __repr__(self) -> str:
        return f"ChainSecretStore({self.stores!r})"

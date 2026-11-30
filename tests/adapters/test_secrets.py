"""Secret stores: OS keyring first, MERGEWISE_TOKEN_<ID>_<KIND> env vars as the fallback."""
import keyring.backend
import keyring.backends.fail
import keyring.errors
import pytest

from mergewise.adapters.secrets.chain import ChainSecretStore
from mergewise.adapters.secrets.env_store import EnvSecretStore
from mergewise.adapters.secrets.errors import SecretStoreError
from mergewise.adapters.secrets.keyring_store import KeyringSecretStore
from mergewise.application.ports.secrets import SecretStore

SECRET = "tok-SECRET"


class MemoryKeyring(keyring.backend.KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.data = {}

    def get_password(self, service, username):
        return self.data.get((service, username))

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def delete_password(self, service, username):
        if (service, username) not in self.data:
            raise keyring.errors.PasswordDeleteError("not found")
        del self.data[(service, username)]


class ExplodingKeyring(MemoryKeyring):
    def set_password(self, service, username, password):
        raise keyring.errors.PasswordSetError(f"cannot store {password}")

    def get_password(self, service, username):
        raise keyring.errors.KeyringLocked(f"locked while reading {username}")


def test_keyring_round_trip():
    kr = MemoryKeyring()
    store = KeyringSecretStore(backend=kr)
    assert isinstance(store, SecretStore)
    store.put("gl-1", "read", SECRET)
    assert kr.data == {("mergewise", "gl-1:read"): SECRET}
    assert store.get("gl-1", "read") == SECRET and store.get("gl-1", "write") is None
    store.delete("gl-1", "read")
    store.delete("gl-1", "read")  # deleting a missing secret is fine
    assert store.get("gl-1", "read") is None


def test_env_store_reads_upper_snake_names(monkeypatch):
    monkeypatch.setenv("MERGEWISE_TOKEN_GL_1_READ", SECRET)
    env = EnvSecretStore()
    assert env.get("gl-1", "read") == SECRET and env.get("gl-1", "write") is None
    with pytest.raises(SecretStoreError):
        env.put("gl-1", "write", "x")


def test_env_fallback_when_keyring_has_nothing_or_fails(monkeypatch):
    monkeypatch.setenv("MERGEWISE_TOKEN_GH_2_WRITE", SECRET)
    for backend in (MemoryKeyring(), keyring.backends.fail.Keyring(), ExplodingKeyring()):
        chain = ChainSecretStore([KeyringSecretStore(backend=backend), EnvSecretStore()])
        assert chain.get("gh-2", "write") == SECRET, backend


def test_chain_writes_to_first_store_only(monkeypatch):
    kr = MemoryKeyring()
    chain = ChainSecretStore([KeyringSecretStore(backend=kr), EnvSecretStore()])
    chain.put("gl-1", "read", SECRET)
    assert chain.get("gl-1", "read") == SECRET
    chain.delete("gl-1", "read")
    assert kr.data == {}


def test_secret_not_in_repr_or_errors(monkeypatch):
    monkeypatch.setenv("MERGEWISE_TOKEN_GL_1_READ", SECRET)
    kr = MemoryKeyring()
    stores = [KeyringSecretStore(backend=kr), EnvSecretStore()]
    chain = ChainSecretStore(stores)
    chain.put("gl-1", "write", SECRET)
    for s in [*stores, chain]:
        assert SECRET not in repr(s) and SECRET not in str(s)
    bad = KeyringSecretStore(backend=ExplodingKeyring())
    with pytest.raises(SecretStoreError) as e:
        bad.put("gl-1", "read", SECRET)
    assert SECRET not in str(e.value)
    assert e.value.__suppress_context__  # the backend's own message (it may echo the value) is not chained
    with pytest.raises(SecretStoreError) as e:
        bad.get("gl-1", "read")
    assert SECRET not in str(e.value)


def test_bad_kind_or_id_rejected():
    store = KeyringSecretStore(backend=MemoryKeyring())
    with pytest.raises(ValueError):
        store.put("gl-1", "admin", SECRET)
    with pytest.raises(ValueError):
        EnvSecretStore().get("gl:1", "read")


def test_default_backend_in_tests_is_the_fail_backend():
    assert KeyringSecretStore().get("gl-1", "read") is None  # no keyring: absent, not an error
    with pytest.raises(SecretStoreError):
        KeyringSecretStore().put("gl-1", "read", "x")

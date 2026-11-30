"""Manage connections and watched repos, on fakes."""
from datetime import UTC, datetime

import pytest

from mergewise.application.dto import AddConnection, UpdateConnection
from mergewise.application.ports.code_host import Account, HostError, TokenExpired, TokenInfo
from mergewise.application.testing import fakes
from mergewise.application.use_cases.errors import ConnectionRefused, NotFound
from mergewise.application.use_cases.manage_connections import ManageConnections
from mergewise.application.use_cases.watch_repos import WatchRepos
from mergewise.domain.connection import RepoScope

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
READ, WRITE = "tok-SECRET-read", "tok-SECRET-write"
RO = TokenInfo(read_only=True, verified=True, scopes=("read_api",))


class World:
    def __init__(self, hosts):
        self.stores = fakes.InMemoryStores()
        self.secrets = fakes.InMemorySecretStore()
        self.clock = fakes.FixedClock(T0)
        self.hosts = hosts
        self.built = []

        def factory(connection, token):
            self.built.append((connection.id, token))
            return self.hosts[token]

        self.manage = ManageConnections(self.stores.connections, self.secrets, factory, self.clock,
                                        self.stores.settings)
        self.watch = WatchRepos(self.stores.connections, self.secrets, factory)


def world(read=None, write=None, **extra):
    hosts = {READ: read or fakes.FakeCodeHost(token_info=RO), WRITE: write or fakes.FakeCodeHost(), **extra}
    return World(hosts)


def add(w, **kw):
    args = {"host_kind": "gitlab", "base_url": "https://gitlab.example.com", "label": "Work", "read_token": READ,
            **kw}
    return w.manage.add_connection(AddConnection(**args))


def test_add_validates_then_saves_and_returns_a_tokenless_view():
    w = world()
    view = add(w, write_token=WRITE)
    assert view.id == "gl-1" and view.account == "alice" and view.has_write_token
    assert view.read_only is True and view.verified and view.scopes == ("read_api",)
    assert view.scope == "selected" and view.repos == () and view.last_ok_at == T0
    assert w.secrets.get("gl-1", "read") == READ and w.secrets.get("gl-1", "write") == WRITE
    assert READ not in repr(view) and WRITE not in repr(view)
    assert w.stores.connections.get("gl-1").account == "alice"


def test_invalid_token_saves_nothing():
    w = world(read=fakes.FakeCodeHost(fail={"whoami": TokenExpired()}))
    with pytest.raises(ConnectionRefused) as e:
        add(w)
    assert e.value.code == "token-rejected" and READ not in str(e.value)
    assert w.stores.connections.list() == [] and w.secrets.get("gl-1", "read") is None


def test_host_down_saves_nothing():
    w = world(read=fakes.FakeCodeHost(fail={"whoami": HostError(502, "bad gateway")}))
    with pytest.raises(ConnectionRefused) as e:
        add(w)
    assert e.value.code == "host-error" and w.stores.connections.list() == []


def test_read_token_that_can_write_is_refused():
    w = world(read=fakes.FakeCodeHost(token_info=TokenInfo(read_only=False, verified=True, scopes=("api",))))
    with pytest.raises(ConnectionRefused) as e:
        add(w)
    assert e.value.code == "read-token-can-write" and w.stores.connections.list() == []


def test_github_unverified_is_saved_unverified():
    w = world(read=fakes.FakeCodeHost(token_info=TokenInfo(read_only=False, verified=False)))
    view = add(w, host_kind="github", base_url="https://github.com")
    assert view.id == "gh-1" and not view.verified and view.read_only is None and not view.has_write_token


def test_write_token_of_another_account_is_refused():
    other = fakes.FakeCodeHost(account=Account("9", "mallory"))
    w = world(write=other)
    with pytest.raises(ConnectionRefused) as e:
        add(w, write_token=WRITE)
    assert e.value.code == "write-token-other-account" and w.stores.connections.list() == []
    assert w.secrets.get("gl-1", "read") is None


def test_rejected_write_token_saves_nothing():
    w = world(write=fakes.FakeCodeHost(fail={"whoami": TokenExpired()}))
    with pytest.raises(ConnectionRefused) as e:
        add(w, write_token=WRITE)
    assert e.value.code == "write-token-rejected" and w.stores.connections.list() == []


def test_remove_deletes_secrets_and_connection():
    w = world()
    add(w, write_token=WRITE)
    w.manage.remove_connection("gl-1")
    assert w.stores.connections.get("gl-1") is None
    assert w.secrets.get("gl-1", "read") is None and w.secrets.get("gl-1", "write") is None
    with pytest.raises(NotFound):
        w.manage.remove_connection("gl-1")


def test_update_label_scope_and_tokens():
    new_read = "tok-SECRET-read-2"
    w = world(**{new_read: fakes.FakeCodeHost(token_info=RO)})
    add(w, write_token=WRITE)
    view = w.manage.update_connection("gl-1", UpdateConnection(label="Renamed", scope="all", read_token=new_read))
    assert view.label == "Renamed" and view.scope == "all" and w.secrets.get("gl-1", "read") == new_read
    view = w.manage.update_connection("gl-1", UpdateConnection(write_token=None))
    assert not view.has_write_token and w.secrets.get("gl-1", "write") is None
    view = w.manage.update_connection("gl-1", UpdateConnection(scope="selected", repos=("acme/api",)))
    assert view.repos == ("acme/api",) and view.label == "Renamed"


def test_update_with_a_writing_read_token_changes_nothing():
    bad = "tok-SECRET-bad"
    w = world(**{bad: fakes.FakeCodeHost(token_info=TokenInfo(read_only=False, verified=True, scopes=("api",)))})
    add(w)
    with pytest.raises(ConnectionRefused):
        w.manage.update_connection("gl-1", UpdateConnection(label="X", read_token=bad))
    assert w.secrets.get("gl-1", "read") == READ and w.stores.connections.get("gl-1").label == "Work"


def test_update_rejects_bad_scope():
    w = world()
    add(w)
    with pytest.raises(ValueError):
        w.manage.update_connection("gl-1", UpdateConnection(scope="everything"))


def test_test_connection_reports_and_records():
    w = world()
    add(w)
    w.clock.advance(minutes=5)
    result = w.manage.test_connection("gl-1")
    assert result.ok and result.account == "alice" and result.verified and result.error is None
    assert w.stores.connections.get("gl-1").last_ok_at == w.clock.now()
    w.hosts[READ].fail["whoami"] = TokenExpired("gl-1")
    result = w.manage.test_connection("gl-1")
    assert not result.ok and result.error == "token-expired"
    assert w.stores.connections.get("gl-1").last_error == "token-expired"


def test_test_connection_without_read_token():
    w = world()
    add(w)
    w.secrets.delete("gl-1", "read")
    assert w.manage.test_connection("gl-1").error == "no-read-token"


def test_list_and_get_views():
    w = world()
    add(w)
    assert [v.id for v in w.manage.list_connections()] == ["gl-1"]
    assert w.manage.get_connection("gl-1").label == "Work"
    with pytest.raises(NotFound):
        w.manage.get_connection("gl-9")


def test_set_scope_round_trip_and_watched_flags():
    host = fakes.FakeCodeHost(token_info=RO, repos=[fakes.repo("acme/api"), fakes.repo("acme/web")], page_size=1)
    w = world(read=host)
    add(w)
    w.watch.set_scope("gl-1", RepoScope("selected", frozenset({"acme/api"})))
    assert w.stores.connections.get("gl-1").scope == RepoScope("selected", frozenset({"acme/api"}))
    first = w.watch.list_repos("gl-1")
    assert [(r.full_name, r.watched) for r in first.repos] == [("acme/api", True)] and first.next_page == "1"
    second = w.watch.list_repos("gl-1", page=first.next_page)
    assert [(r.full_name, r.watched) for r in second.repos] == [("acme/web", False)] and second.next_page is None
    w.watch.set_scope("gl-1", RepoScope("all"))
    assert all(r.watched for r in w.watch.list_repos("gl-1", query="acme/w").repos)


def test_list_repos_unknown_connection():
    w = world()
    with pytest.raises(NotFound):
        w.watch.list_repos("gl-9")


# ---------- no usable keyring (H5) ----------

def headless(env):
    import keyring.backends.fail

    from mergewise.adapters.secrets.chain import ChainSecretStore
    from mergewise.adapters.secrets.env_store import EnvSecretStore
    from mergewise.adapters.secrets.keyring_store import KeyringSecretStore

    w = world()
    w.secrets = ChainSecretStore([KeyringSecretStore(backend=keyring.backends.fail.Keyring()), EnvSecretStore(env)])
    w.manage.secrets = w.secrets
    return w


def test_no_keyring_names_the_env_vars_and_burns_no_id():
    w = headless({})
    for _ in range(2):
        with pytest.raises(ConnectionRefused) as e:
            add(w, write_token=WRITE)
        assert e.value.code == "keyring-unavailable"
        assert "MERGEWISE_TOKEN_GL_1_READ" in str(e.value) and "MERGEWISE_TOKEN_GL_1_WRITE" in str(e.value)
        assert READ not in str(e.value) and w.stores.connections.list() == []


def test_the_same_add_succeeds_once_the_env_holds_the_tokens():
    w = headless({"MERGEWISE_TOKEN_GL_1_READ": READ, "MERGEWISE_TOKEN_GL_1_WRITE": WRITE})
    view = add(w, write_token=WRITE)
    assert view.id == "gl-1" and view.has_write_token


def test_env_holding_other_tokens_is_refused():
    w = headless({"MERGEWISE_TOKEN_GL_1_READ": "something-else"})
    with pytest.raises(ConnectionRefused) as e:
        add(w)
    assert e.value.code == "keyring-unavailable"


def test_a_chosen_id_is_used_and_must_be_free():
    w = world()
    assert add(w, id="work").id == "work"
    with pytest.raises(ConnectionRefused) as e:
        add(w, id="work")
    assert e.value.code == "id-taken"
    with pytest.raises(ConnectionRefused):
        add(w, id="Bad:Id")


def test_updating_the_write_token_clears_the_connections_pause():
    w = world()
    add(w, write_token=WRITE)
    w.stores.settings.set("paused_reason:gl-1", "write-token")
    w.manage.update_connection("gl-1", UpdateConnection(write_token=WRITE))
    assert w.stores.settings.get("paused_reason:gl-1") is None


def test_a_new_read_token_of_another_account_is_refused_while_the_write_token_stays():
    other_read = "tok-SECRET-read-B"
    w = world(**{other_read: fakes.FakeCodeHost(token_info=RO, account=Account("9", "mallory"))})
    add(w, write_token=WRITE)
    with pytest.raises(ConnectionRefused) as e:
        w.manage.update_connection("gl-1", UpdateConnection(read_token=other_read))
    assert e.value.code == "write-token-other-account"
    assert w.secrets.get("gl-1", "read") == READ and w.stores.connections.get("gl-1").account == "alice"

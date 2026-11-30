"""The service loop never wedges on one bad review, and a locked keyring never silently drops a review."""
from datetime import UTC, datetime

import pytest

from mergewise import config as config_mod
from mergewise.application.ports.code_host import TokenInfo
from mergewise.application.ports.reviewer_agent import AgentHandle, MemberResult, ReviewResult
from mergewise.application.ports.secrets import SecretUnavailable
from mergewise.application.testing import fakes
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.review import Review, ReviewStatus, Verdict
from mergewise.main import build_app

T0 = datetime(2026, 11, 30, 10, tzinfo=UTC)
A = ChangeRef("gl-1", "acme/api", 12)


class LockedSecrets(fakes.InMemorySecretStore):
    locked = False

    def get(self, connection_id, kind):
        if self.locked:
            raise SecretUnavailable(f"keyring locked ({kind} token of {connection_id})")
        return super().get(connection_id, kind)


@pytest.fixture
def app(tmp_path):
    host = fakes.FakeCodeHost(token_info=TokenInfo(read_only=True, verified=True))
    cr = ChangeRequest(A, "t", "bob", "https://x", "opened", False, "b", "main", "", "H1", True)
    host.change_requests[A] = cr
    secrets = LockedSecrets()
    a = build_app(config_mod.load(tmp_path), hosts=lambda c, t: host, agent=fakes.FakeAgent(), secrets=secrets,
                  clock=fakes.FixedClock(T0), port=0)
    from mergewise.application.dto import AddConnection
    a.connections.add_connection(AddConnection("gitlab", "https://gitlab.example.com", "W", "tok-r", "tok-w", "all"))
    a.stores.change_requests.upsert(cr, T0)
    a.stores.settings.set("baseline_done:gl-1", "1")
    yield a, host, secrets
    a.close()


def finished_review(a):
    rid = a.run_review.start([A], (A,), T0)
    a.run_review.agent.results[rid] = ReviewResult(rid, Verdict.NONE, [MemberResult(A, [], "Fine.", head_sha="H1")])
    a.run_review.agent.finish(AgentHandle(rid, "headless"))
    return rid


def test_a_record_error_does_not_wedge_the_service(app):
    a, _, _ = app
    rid = finished_review(a)
    a.stores.connections.remove("gl-1")  # record cannot find the connection any more
    a.service.review_cycle()
    r = a.stores.reviews.get(rid)
    assert r.status == ReviewStatus.FAILED and r.error.startswith("record-error") and a.stores.reviews.active() is None
    a.service.review_cycle()  # and the next cycle runs normally


def test_a_locked_keyring_fails_the_review_instead_of_dropping_it(app):
    a, host, secrets = app
    rid = finished_review(a)
    secrets.locked = True
    a.service.review_cycle()
    r = a.stores.reviews.get(rid)
    assert r.status == ReviewStatus.FAILED and r.error == "keychain" and not r.nothing_landed
    assert a.stores.change_requests.get(A).last_reviewed_head is None  # not counted as reviewed
    assert a.stores.settings.get("paused_reason:gl-1") == "write-keychain" and host.posted == []


def test_a_locked_keyring_is_a_connection_error_in_the_tick_and_state_still_answers(app):
    a, _, secrets = app
    secrets.locked = True
    report = a.poll.poll()
    assert report.errors == {"gl-1": "keychain"}
    from mergewise.adapters.http_api.routes import Request, Routes
    resp = Routes(a).state(Request("GET", {}, "", None))
    assert resp.status == 200 and resp.body["connections"][0]["has_write_token"] is False


def test_chain_raises_when_a_store_failed_and_none_answered():
    import keyring.backend
    import keyring.backends.fail
    import keyring.errors

    from mergewise.adapters.secrets.chain import ChainSecretStore
    from mergewise.adapters.secrets.env_store import EnvSecretStore
    from mergewise.adapters.secrets.keyring_store import KeyringSecretStore

    class Locked(keyring.backend.KeyringBackend):
        priority = 1

        def get_password(self, service, username):
            raise keyring.errors.KeyringLocked("locked")

        def set_password(self, *a):
            raise keyring.errors.KeyringLocked("locked")

        def delete_password(self, *a):
            raise keyring.errors.KeyringLocked("locked")

    with pytest.raises(SecretUnavailable):
        ChainSecretStore([KeyringSecretStore(backend=Locked()), EnvSecretStore({})]).get("gl-1", "write")
    assert ChainSecretStore([KeyringSecretStore(backend=Locked()),
                             EnvSecretStore({"MERGEWISE_TOKEN_GL_1_WRITE": "t"})]).get("gl-1", "write") == "t"
    # no keyring at all (a headless machine) is not a failure: the token is simply absent
    assert ChainSecretStore([KeyringSecretStore(backend=keyring.backends.fail.Keyring()),
                             EnvSecretStore({})]).get("gl-1", "write") is None


def test_review_kept_unused():
    assert Review


def test_data_dir_db_and_service_log_are_private(app):
    import stat as st

    a, _, _ = app
    data = a.config.data_dir
    assert st.S_IMODE(data.stat().st_mode) == 0o700
    assert st.S_IMODE((data / "mergewise.sqlite").stat().st_mode) == 0o600
    assert st.S_IMODE((data / "logs").stat().st_mode) == 0o700
    assert st.S_IMODE((data / "logs" / "service.log").stat().st_mode) == 0o600

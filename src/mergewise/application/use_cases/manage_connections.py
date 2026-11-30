"""The repository manager: add, update, test and remove connections (an account on a code host).

Tokens are validated against the host before anything is saved. A read token that the host says can write is
refused: the reviewer holds the read token, so it must not be able to post.
"""
from collections.abc import Callable
from dataclasses import replace

from mergewise.application.dto import UNSET, AddConnection, ConnectionView, TestResult, UpdateConnection
from mergewise.application.ports.clock import Clock
from mergewise.application.ports.code_host import CodeHost, HostError, TokenExpired, TokenInfo
from mergewise.application.ports.secrets import SecretStore, SecretUnavailable
from mergewise.application.ports.store import ConnectionRepo
from mergewise.domain.connection import Connection, RepoScope

from .errors import ConnectionRefused, NotFound

HostFactory = Callable[[Connection, str], CodeHost]
_PENDING = "pending"  # the id a connection has while its tokens are being checked, before it gets a real one


def _has(secrets: SecretStore, connection_id: str, kind: str) -> bool:
    try:
        return bool(secrets.get(connection_id, kind))
    except SecretUnavailable:
        return False  # the keyring is locked: shown as absent until it answers again


def view_of(c: Connection, secrets: SecretStore) -> ConnectionView:
    return ConnectionView(
        id=c.id, host_kind=c.host_kind, base_url=c.base_url, label=c.label, account=c.account,
        scope=c.scope.mode, repos=tuple(sorted(c.scope.repos)), has_write_token=_has(secrets, c.id, "write"),
        read_only=c.read_only, verified=c.verified, scopes=c.scopes, created_at=c.created_at,
        last_ok_at=c.last_ok_at, last_error=c.last_error)


def _error_code(exc: Exception) -> str:
    if isinstance(exc, TokenExpired):
        return "token-expired"
    if isinstance(exc, HostError):
        return f"host-error {exc.status}" if exc.status else "host-error"
    return "error"


class ManageConnections:
    def __init__(self, connections: ConnectionRepo, secrets: SecretStore, hosts: HostFactory, clock: Clock):
        self.connections = connections
        self.secrets = secrets
        self.hosts = hosts
        self.clock = clock

    # -- checks
    def _check_read(self, connection: Connection, token: str) -> tuple[str, TokenInfo]:
        host = self.hosts(connection, token)
        try:
            account = host.whoami()
            info = host.token_scopes()
        except TokenExpired:
            raise ConnectionRefused("token-rejected", "the host rejected the read token") from None
        except HostError as e:
            raise ConnectionRefused("host-error", f"the host failed: {e.status}") from None
        if info.verified and not info.read_only:
            raise ConnectionRefused("read-token-can-write",
                                    info.warning or "the read token can write; give the reviewer a read-only token")
        return account.username, info

    def _check_write(self, connection: Connection, token: str, account: str | None) -> None:
        try:
            who = self.hosts(connection, token).whoami()
        except TokenExpired:
            raise ConnectionRefused("write-token-rejected", "the host rejected the write token") from None
        except HostError as e:
            raise ConnectionRefused("host-error", f"the host failed: {e.status}") from None
        if account is not None and who.username != account:
            raise ConnectionRefused("write-token-other-account",
                                    "the write token belongs to another account than the read token")

    @staticmethod
    def _with_info(c: Connection, account: str, info: TokenInfo) -> Connection:
        return replace(c, account=account, read_only=info.read_only if info.verified else None,
                       verified=info.verified, scopes=tuple(info.scopes))

    def _get(self, connection_id: str) -> Connection:
        c = self.connections.get(connection_id)
        if c is None:
            raise NotFound(f"no connection {connection_id}")
        return c

    # -- use cases
    def add_connection(self, cmd: AddConnection) -> ConnectionView:
        now = self.clock.now()
        scope = RepoScope(cmd.scope, frozenset(cmd.repos))
        draft = Connection(_PENDING, cmd.host_kind, cmd.base_url.rstrip("/"), cmd.label, None, scope, now, None, None)
        account, info = self._check_read(draft, cmd.read_token)
        if cmd.write_token:
            self._check_write(draft, cmd.write_token, account)
        connection = replace(self._with_info(draft, account, info), id=self.connections.next_id(cmd.host_kind),
                             last_ok_at=now)
        self.secrets.put(connection.id, "read", cmd.read_token)
        try:
            if cmd.write_token:
                self.secrets.put(connection.id, "write", cmd.write_token)
            self.connections.add(connection)
        except BaseException:
            self.secrets.delete(connection.id, "read")
            self.secrets.delete(connection.id, "write")
            raise
        return view_of(connection, self.secrets)

    def update_connection(self, connection_id: str, cmd: UpdateConnection) -> ConnectionView:
        c = self._get(connection_id)
        if cmd.label is not UNSET:
            c = replace(c, label=str(cmd.label))
        if cmd.scope is not UNSET or cmd.repos is not UNSET:
            mode = c.scope.mode if cmd.scope is UNSET else cmd.scope
            repos = c.scope.repos if cmd.repos is UNSET else frozenset(cmd.repos or ())
            c = replace(c, scope=RepoScope(mode, repos))
        if cmd.read_token is not UNSET:
            account, info = self._check_read(c, str(cmd.read_token))
            c = replace(self._with_info(c, account, info), last_ok_at=self.clock.now(), last_error=None)
        if cmd.write_token not in (UNSET, None):
            self._check_write(c, str(cmd.write_token), c.account)
        # every check passed: now write
        if cmd.read_token is not UNSET:
            self.secrets.put(c.id, "read", str(cmd.read_token))
        if cmd.write_token is None:
            self.secrets.delete(c.id, "write")
        elif cmd.write_token is not UNSET:
            self.secrets.put(c.id, "write", str(cmd.write_token))
        self.connections.save(c)
        return view_of(c, self.secrets)

    def remove_connection(self, connection_id: str) -> None:
        self._get(connection_id)
        self.secrets.delete(connection_id, "read")
        self.secrets.delete(connection_id, "write")
        self.connections.remove(connection_id)

    def test_connection(self, connection_id: str) -> TestResult:
        c = self._get(connection_id)
        try:
            token = self.secrets.get(connection_id, "read")
        except SecretUnavailable:
            return TestResult(False, c.account, c.scopes, c.read_only, c.verified, "keychain")
        if not token:
            return TestResult(False, c.account, c.scopes, c.read_only, c.verified, "no-read-token")
        host = self.hosts(c, token)
        try:
            account = host.whoami()
            info = host.token_scopes()
        except HostError as e:
            code = _error_code(e)
            self.connections.save(replace(c, last_error=code))
            return TestResult(False, c.account, c.scopes, c.read_only, c.verified, code)
        c = replace(self._with_info(c, account.username, info), last_ok_at=self.clock.now(), last_error=None)
        self.connections.save(c)
        return TestResult(True, c.account, c.scopes, c.read_only, c.verified, None)

    def list_connections(self) -> list[ConnectionView]:
        return [view_of(c, self.secrets) for c in self.connections.list()]

    def get_connection(self, connection_id: str) -> ConnectionView:
        return view_of(self._get(connection_id), self.secrets)

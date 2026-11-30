"""Which repos a connection watches: all the read token can see, or a selected list (the repo picker)."""
from dataclasses import replace

from mergewise.application.dto import RepoPageView, RepoView
from mergewise.application.ports.secrets import SecretStore
from mergewise.application.ports.store import ConnectionRepo
from mergewise.domain.connection import Connection, RepoScope

from .errors import Invalid, NotFound
from .manage_connections import HostFactory


class WatchRepos:
    def __init__(self, connections: ConnectionRepo, secrets: SecretStore, hosts: HostFactory):
        self.connections = connections
        self.secrets = secrets
        self.hosts = hosts

    def _get(self, connection_id: str) -> Connection:
        c = self.connections.get(connection_id)
        if c is None:
            raise NotFound(f"no connection {connection_id}")
        return c

    def list_repos(self, connection_id: str, query: str = "", page: str | None = None) -> RepoPageView:
        """One page of the repos the read token can see, each marked watched or not."""
        c = self._get(connection_id)
        token = self.secrets.get(connection_id, "read")
        if not token:
            raise Invalid("the connection has no read token", "no-read-token")
        found = self.hosts(c, token).list_accessible_repos(query=query, page=page)
        return RepoPageView([RepoView(r.id, r.full_name, r.web_url, c.scope.allows(r.full_name))
                             for r in found.repos], found.next_page)

    def set_scope(self, connection_id: str, scope: RepoScope) -> Connection:
        c = replace(self._get(connection_id), scope=scope)
        self.connections.save(c)
        return c

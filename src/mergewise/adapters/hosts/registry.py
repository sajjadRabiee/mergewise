"""Host kinds → their adapter. The only place a host kind selects code; callers never branch on it."""
from collections.abc import Callable
from dataclasses import dataclass

from mergewise.application.ports.code_host import CodeHost
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.connection import Connection

from .github import host as github_host
from .github import mapping as github_mapping
from .gitlab import host as gitlab_host
from .gitlab import mapping as gitlab_mapping


@dataclass(frozen=True)
class HostKindAdapter:
    build: Callable[..., CodeHost]
    display_ref: Callable[[ChangeRef], str]
    network_hosts: Callable[[str], list[str]]


ADAPTERS: dict[str, HostKindAdapter] = {
    "gitlab": HostKindAdapter(gitlab_host.GitLabHost, gitlab_mapping.format_ref, gitlab_mapping.network_hosts),
    "github": HostKindAdapter(github_host.GitHubHost, github_mapping.format_ref, github_mapping.network_hosts),
}


def adapter(host_kind: str) -> HostKindAdapter:
    try:
        return ADAPTERS[host_kind]
    except KeyError:
        raise ValueError(f"unknown host kind {host_kind!r}") from None


def build_host(connection: Connection, token: str, transport=None) -> CodeHost:
    return adapter(connection.host_kind).build(connection, token, transport=transport)


def display_ref(ref: ChangeRef, host_kind: str) -> str:
    return adapter(host_kind).display_ref(ref)


def network_hosts(host_kind: str, base_url: str) -> list[str]:
    return adapter(host_kind).network_hosts(base_url)

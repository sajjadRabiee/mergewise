"""Cross-repo review sets: change requests that belong together are reviewed in one run.

Two change requests of the same connection join when they share a source branch (in different repos), share a
ticket key in their branch or title, or one links the other (links are parsed by the host adapter, which knows
its URL and reference formats). Joining is transitive. Never across connections.
"""
import re
from collections import defaultdict
from collections.abc import Mapping

from .change_request import ChangeRef, ChangeRequest


def ticket_keys(text: str, ticket_key_regex: str) -> set[str]:
    return set(re.findall(ticket_key_regex, text or ""))


def group_sets(crs: list[ChangeRequest], ticket_key_regex: str,
               links: Mapping[ChangeRef, set[ChangeRef]] | None = None) -> list[list[ChangeRef]]:
    links = links or {}
    parent: dict[ChangeRef, ChangeRef] = {c.ref: c.ref for c in crs}

    def find(x: ChangeRef) -> ChangeRef:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: ChangeRef, b: ChangeRef) -> None:
        if a.connection_id == b.connection_id:
            parent[find(a)] = find(b)

    by_branch: dict[tuple[str, str], list[ChangeRef]] = defaultdict(list)
    by_ticket: dict[tuple[str, str], list[ChangeRef]] = defaultdict(list)
    for c in crs:
        if c.source_branch:
            by_branch[(c.ref.connection_id, c.source_branch)].append(c.ref)
        for k in ticket_keys(f"{c.source_branch} {c.title}", ticket_key_regex):
            by_ticket[(c.ref.connection_id, k)].append(c.ref)
        for other in links.get(c.ref, ()):
            if other in parent:
                union(c.ref, other)

    for members in by_branch.values():
        for r in members[1:]:
            for first in members:
                if first.repo != r.repo:
                    union(first, r)
                    break
    for members in by_ticket.values():
        for r in members[1:]:
            union(members[0], r)

    groups: dict[ChangeRef, list[ChangeRef]] = defaultdict(list)
    for c in crs:
        groups[find(c.ref)].append(c.ref)
    return sorted((sorted(g) for g in groups.values()), key=lambda g: [r.key for r in g])


def set_key(refs: list[ChangeRef]) -> str:
    """The stable identity of a set: its member keys, sorted, joined with `+`."""
    return "+".join(sorted(r.key for r in refs))

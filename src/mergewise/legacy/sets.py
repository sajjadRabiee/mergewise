"""Cross-repo set detection: group related open MRs. Pure, no network or db."""
import re
from collections import defaultdict

from .config import HOST, TICKET_KEY_REGEX

_URL = re.compile(
    rf"https?://{re.escape(HOST)}/([\w.\-]+(?:/[\w.\-]+)+?)/-/merge_requests/(\d+)"
)
_SHORT = re.compile(r"(?<![\w/.\-])([\w.\-]+(?:/[\w.\-]+)+)!(\d+)")
_JIRA = re.compile(TICKET_KEY_REGEX)


def mr_ref(mr: dict) -> str:
    return mr["references"]["full"]


def linked_refs(text: str) -> set[str]:
    text = text or ""
    refs = {f"{p}!{n}" for p, n in _URL.findall(text)}
    refs |= {f"{p}!{n}" for p, n in _SHORT.findall(_URL.sub(" ", text))}
    return refs


def jira_keys(text: str) -> set[str]:
    return set(_JIRA.findall(text or ""))


def set_key(refs: list[str]) -> str:
    return "+".join(sorted(refs))


def _project(ref: str) -> str:
    return ref.rsplit("!", 1)[0]


def group(mrs: list[dict]) -> list[list[str]]:
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    refs = [mr_ref(m) for m in mrs]
    for r in refs:
        parent[r] = r

    by_branch: dict[str, list[str]] = defaultdict(list)
    by_jira: dict[str, list[str]] = defaultdict(list)
    for m, r in zip(mrs, refs):
        by_branch[m.get("source_branch") or ""].append(r)
        text = f"{m.get('source_branch') or ''} {m.get('title') or ''}"
        for k in jira_keys(text):
            by_jira[k].append(r)
        for other in linked_refs(f"{m.get('title') or ''}\n{m.get('description') or ''}"):
            if other in parent:
                union(r, other)

    for branch, members in by_branch.items():
        if not branch:
            continue
        for r in members[1:]:
            for first in members:
                if _project(first) != _project(r):
                    union(first, r)
                    break
    for members in by_jira.values():
        for r in members[1:]:
            union(members[0], r)

    groups: dict[str, list[str]] = defaultdict(list)
    for r in refs:
        groups[find(r)].append(r)
    return sorted(sorted(g) for g in groups.values())

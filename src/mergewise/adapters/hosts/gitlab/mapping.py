"""GitLab JSON → domain values, and GitLab's reference formats (`group/proj!12`, merge request URLs)."""
import re
from datetime import datetime

from mergewise.application.ports.code_host import Note, Thread
from mergewise.domain.change_request import ChangeRef, ChangeRequest

# Personal access token scopes that cannot write.
READONLY_SCOPES = frozenset({"read_api", "read_repository", "read_user"})

# GitLab renders the version as a link: "changed this line in [version 2 of the diff](/…/diffs?diff_id=…)"
LINE_CHANGED = re.compile(r"changed this line in \[?version \d+ of the diff")
_SHORT = re.compile(r"(?<![\w/.\-])([\w.\-]+(?:/[\w.\-]+)+)!(\d+)")


def format_ref(ref: ChangeRef) -> str:
    return f"{ref.repo}!{ref.number}"


def _mr_url(base_url: str) -> re.Pattern:
    return re.compile(rf"{re.escape(base_url.rstrip('/'))}/([\w.\-]+(?:/[\w.\-]+)+?)/-/merge_requests/(\d+)")


def parse_web_ref(text: str, connection_id: str, base_url: str | None = None) -> ChangeRef:
    """A ChangeRef from `group/proj!12` or a merge request URL (under `base_url` when given)."""
    s = text.strip()
    if s.startswith(("http://", "https://")):
        if base_url:
            m = _mr_url(base_url).fullmatch(s.rstrip("/"))
        else:
            m = re.fullmatch(r"https?://[^/]+/(.+?)/-/merge_requests/(\d+)/?", s)
        if m:
            return ChangeRef(connection_id, m.group(1), int(m.group(2)))
        raise ValueError(f"not a merge request URL: {text!r}")
    m = _SHORT.fullmatch(s)
    if not m:
        raise ValueError(f"not a GitLab reference: {text!r}")
    return ChangeRef(connection_id, m.group(1), int(m.group(2)))


def linked_refs(text: str, connection_id: str, base_url: str) -> set[ChangeRef]:
    text = text or ""
    url = _mr_url(base_url)
    refs = {ChangeRef(connection_id, p, int(n)) for p, n in url.findall(text)}
    refs |= {ChangeRef(connection_id, p, int(n)) for p, n in _SHORT.findall(url.sub(" ", text))}
    return refs


def repo_of(mr: dict) -> str:
    full = ((mr.get("references") or {}).get("full") or "")
    if "!" in full:
        return full.rsplit("!", 1)[0]
    raise ValueError(f"merge request {mr.get('iid')} has no full reference")


def change_request(mr: dict, connection_id: str, my_id: str | None) -> ChangeRequest:
    reviewers = {str(r.get("id")) for r in mr.get("reviewers") or []}
    state = mr.get("state") or "opened"
    return ChangeRequest(
        ref=ChangeRef(connection_id, repo_of(mr), int(mr["iid"])),
        title=mr.get("title") or "",
        author=((mr.get("author") or {}).get("username")) or "",
        web_url=mr.get("web_url") or "",
        state=state if state in ("opened", "closed", "merged") else "closed",
        draft=bool(mr.get("draft") or mr.get("work_in_progress")),
        source_branch=mr.get("source_branch") or "",
        target_branch=mr.get("target_branch") or "",
        description=mr.get("description") or "",
        head_sha=mr.get("sha") or "",
        i_am_reviewer=my_id is not None and my_id in reviewers,
    )


def parse_time(s: str | None) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.fromisoformat(s)  # 3.11+ parses a trailing Z
    except ValueError:
        return None


def push_time(versions, head: str) -> datetime | None:
    """When `head` was pushed: the newest `created_at` among the diff versions whose head is `head` (a force-push
    back to an older head counts from its latest push). Never commit dates: the author sets those."""
    stamps = [t for v in versions if isinstance(v, dict) and v.get("head_commit_sha") == head
              for t in [parse_time(v.get("created_at"))] if t is not None]
    return max(stamps) if stamps else None


def thread(d: dict) -> Thread:
    notes = tuple(
        Note(id=str(n.get("id")), author=(n.get("author") or {}).get("username") or "",
             author_id=str((n.get("author") or {}).get("id") or ""), body=n.get("body") or "",
             created_at=parse_time(n.get("created_at")), system=bool(n.get("system")),
             kind="line_changed" if n.get("system") and LINE_CHANGED.search(n.get("body") or "") else "")
        for n in d.get("notes") or [])
    first = (d.get("notes") or [{}])[0]
    pos = first.get("position") or {}
    path = pos.get("new_path") or pos.get("old_path")
    line = pos.get("new_line") or pos.get("old_line")
    return Thread(id=str(d.get("id")), notes=notes, path=path, line=line)


def network_hosts(base_url: str) -> list[str]:
    """Hosts a sandboxed reviewer must reach: the GitLab instance (API and git share it)."""
    from urllib.parse import urlsplit

    return [urlsplit(base_url).hostname or ""]

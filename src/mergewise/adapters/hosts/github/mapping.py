"""GitHub JSON → domain values, and GitHub's reference formats (`owner/repo#12`, pull request URLs)."""
import re
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from mergewise.application.ports.code_host import Note, Thread
from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.policies.classify import FileDiff

_SHORT = re.compile(r"(?<![\w/.\-])([\w.\-]+/[\w.\-]+)#(\d+)\b")


def api_base(base_url: str) -> str:
    """https://api.github.com for github.com; <base>/api/v3 for GitHub Enterprise Server."""
    base = base_url.rstrip("/")
    return "https://api.github.com" if urlsplit(base).hostname == "github.com" else f"{base}/api/v3"


def network_hosts(base_url: str) -> list[str]:
    host = urlsplit(base_url).hostname or ""
    return ["github.com", "api.github.com"] if host == "github.com" else [host]


def format_ref(ref: ChangeRef) -> str:
    return f"{ref.repo}#{ref.number}"


def _pr_url(base_url: str) -> re.Pattern:
    return re.compile(rf"{re.escape(base_url.rstrip('/'))}/([\w.\-]+/[\w.\-]+)/pull/(\d+)")


def parse_web_ref(text: str, connection_id: str, base_url: str = "https://github.com") -> ChangeRef:
    s = text.strip()
    m = _pr_url(base_url).fullmatch(s.rstrip("/")) if s.startswith("http") else _SHORT.fullmatch(s)
    if not m:
        raise ValueError(f"not a GitHub pull request reference: {text!r}")
    return ChangeRef(connection_id, m.group(1), int(m.group(2)))


def linked_refs(text: str, connection_id: str, base_url: str) -> set[ChangeRef]:
    text = text or ""
    url = _pr_url(base_url)
    refs = {ChangeRef(connection_id, r, int(n)) for r, n in url.findall(text)}
    refs |= {ChangeRef(connection_id, r, int(n)) for r, n in _SHORT.findall(url.sub(" ", text))}
    return refs


def next_page(link_header: str | None) -> str | None:
    """The `page` of the rel="next" link, or None on the last page."""
    for part in (link_header or "").split(","):
        if 'rel="next"' in part:
            url = part.split(";")[0].strip().strip("<>")
            return (parse_qs(urlsplit(url).query).get("page") or [None])[0]
    return None


def parse_time(s) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if isinstance(s, str) and s else None
    except ValueError:
        return None


def change_request(pr: dict, connection_id: str, repo: str, me: str | None) -> ChangeRequest:
    state = "merged" if pr.get("merged_at") else ("opened" if pr.get("state") == "open" else "closed")
    reviewers = {r.get("login") for r in pr.get("requested_reviewers") or []}
    base_repo = ((pr.get("base") or {}).get("repo") or {}).get("full_name") or repo
    return ChangeRequest(
        ref=ChangeRef(connection_id, base_repo, int(pr["number"])), title=pr.get("title") or "",
        author=(pr.get("user") or {}).get("login") or "", web_url=pr.get("html_url") or "", state=state,
        draft=bool(pr.get("draft")), source_branch=(pr.get("head") or {}).get("ref") or "",
        target_branch=(pr.get("base") or {}).get("ref") or "", description=pr.get("body") or "",
        head_sha=(pr.get("head") or {}).get("sha") or "", i_am_reviewer=me is not None and me in reviewers)


def _note(c: dict, prefix: str) -> Note:
    user = c.get("user") or {}
    return Note(id=f"{prefix}:{c['id']}", author=user.get("login") or "", author_id=str(user.get("id") or ""),
                body=c.get("body") or "", created_at=parse_time(c.get("created_at")))


def threads(review_comments: list[dict], issue_comments: list[dict]) -> list[Thread]:
    """Review comments grouped by the comment they reply to (thread id `rc:<root>`); each issue comment is its own
    thread (`ic:<id>`). Note ids carry the same prefix, so a delete knows which endpoint owns the note."""
    roots: dict[int, list[dict]] = {}
    for c in sorted(review_comments, key=lambda c: c.get("created_at") or ""):
        root = c.get("in_reply_to_id") or c["id"]
        roots.setdefault(root, []).append(c)
    out = []
    for root, cs in roots.items():
        first = cs[0]
        out.append(Thread(f"rc:{root}", tuple(_note(c, "rc") for c in cs), first.get("path"),
                          first.get("line") or first.get("original_line")))
    out += [Thread(f"ic:{c['id']}", (_note(c, "ic"),)) for c in issue_comments]
    return out


def file_diff(f: dict) -> FileDiff:
    status = f.get("status")
    name = f.get("filename") or ""
    return FileDiff(old_path=f.get("previous_filename") or name, diff=f.get("patch") or "", new_path=name,
                    new_file=status == "added", deleted_file=status == "removed", renamed_file=status == "renamed")

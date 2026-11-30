"""Auto lessons: derive proposals from outcomes, write them under a heading, undo exactly that line."""
import fcntl
import json
import os
import re
from datetime import datetime

from . import config

HEADINGS = ("Conventions", "False alarms", "Recurring issue classes", "Facts")
LET_GO = ("profile.md", "Rules I let go")
ALWAYS = ("profile.md", "Rules I always post")
SUFFIX_RE = re.compile(r"\s*\(auto, [^)]*\)\s*$")
TOKEN_RE = re.compile(r"`([a-z][a-z0-9_-]*(?::[a-z0-9_-]+)?)`")
EXCEPTION_RE = re.compile(r"not enforced|exception|let go|do not (?:post|raise|flag)|don't (?:post|raise|flag)|"
                          r"not applied|skip", re.I)
REJECT_N, ACCEPT_N = 3, 5
# The bullet the rejected>=3 branch of `derive` writes; the only auto bullet that may demote a rule.
THRESHOLD_TEXT = "`{rule}` is not enforced in this repo: it was rejected on {n}+ auto-posted comments; do not post it here."
THRESHOLD_RE = re.compile(r"^- `[^`]+` is not enforced in this repo: it was rejected on \d+\+ auto-posted comments; "
                          r"do not post it here\. \(auto, [^)]*\)\s*$")


def clean_line(text, limit: int = 300) -> str | None:
    """One markdown-safe line from untrusted text: no newlines, no heading or bullet lead, capped."""
    if not isinstance(text, str):
        return None
    line = re.sub(r"\s+", " ", text).strip()
    line = re.sub(r"^(?:[#>*+-]+\s*)+", "", line).strip()
    return line[:limit].rstrip() or None


def quote_text(text, limit: int = 200) -> str:
    """Untrusted reply text made inert for a lesson: no backticks, links, URLs or angle brackets."""
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text or "")
    t = re.sub(r"https?://\S+", "", t)
    t = t.replace("`", "").replace("<", "").replace(">", "").replace('"', "'")
    return (clean_line(t, limit) or "")


def reply_bullet(author, project, iid, text) -> str | None:
    q = quote_text(text)
    if not q:
        return None
    short = _short(project, iid)
    return f'Reported by @{author or "unknown"} on {short}: "{q}"'


def lesson_file(project: str) -> str:
    return f"lessons/{project.rsplit('/', 1)[-1]}.md"


def _norm(text: str) -> str:
    return SUFFIX_RE.sub("", re.sub(r"^- ", "", text.strip())).strip()


def _split(text: str) -> list[str]:
    return text.split("\n")  # joined back with "\n": byte-identical for everything not touched


def _section(lines: list[str], heading: str) -> tuple[int, int] | None:
    """(index of the heading line, index of the next heading or EOF)."""
    start = next((i for i, l in enumerate(lines) if l.rstrip() == f"## {heading}"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return start, end


def _bullets(lines: list[str]) -> list[str]:
    out, cur = [], None
    for l in lines:
        if l.startswith("- "):
            cur = [l]
            out.append(cur)
        elif l.strip() and cur is not None and l.startswith(" "):
            cur.append(l)
        else:
            cur = None
    return [" ".join(b) for b in out]


def _read(path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _known_rules(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT DISTINCT rule FROM comments WHERE rule IS NOT NULL")}


def _tokens(text: str, known: set[str]) -> set[str]:
    return {t for t in TOKEN_RE.findall(text) if ":" in t or t in known}


def _let_go_rules(conn) -> set[str]:
    lines = _split(_read(config.MEMORY_DIR / LET_GO[0]))
    sec = _section(lines, LET_GO[1])
    return _tokens("\n".join(lines[sec[0] + 1:sec[1]]), _known_rules(conn)) if sec else set()


def _exception_rules(conn, project: str) -> set[str]:
    lines = _split(_read(config.MEMORY_DIR / lesson_file(project)))
    sec = _section(lines, "Conventions")
    if not sec:
        return set()
    known = _known_rules(conn)
    out = set()
    for b in _bullets(lines[sec[0] + 1:sec[1]]):
        if SUFFIX_RE.search(b):  # auto bullet: only the threshold template counts, never a reply-derived one
            if not THRESHOLD_RE.match(b):
                continue
        elif not EXCEPTION_RE.search(b):
            continue
        out |= _tokens(b, known)
    return out


def _rejected_in_project(conn, project: str) -> set[str]:
    rows = conn.execute(
        "SELECT rule FROM comments WHERE project=? AND outcome='rejected' AND rule IS NOT NULL "
        "GROUP BY rule HAVING count(*) >= ?", (project, REJECT_N))
    return {r[0] for r in rows}


def demoted_rules(conn, project) -> list[str]:
    """Rules the review prompt lists as demoted: let go in the profile, excepted in this repo, or rejected 3+ times here."""
    return sorted(_let_go_rules(conn) | _exception_rules(conn, project) | _rejected_in_project(conn, project))


def _short(project: str, iid) -> str:
    from .runner import short_ref  # runner imports this module, so import lazily

    return short_ref(f"{project}!{'?' if iid is None else iid}")


def _iid_of_event(conn, row, payload: dict):
    """iid of the MR a refuted/fact event came from: the payload's, else the project's review finished nearest the event."""
    if payload.get("iid") is not None:
        return payload["iid"]
    project = payload.get("project")
    at = datetime.fromisoformat(row["at"]).timestamp()
    best = None
    for r in conn.execute("SELECT heads_json, finished_at FROM reviews WHERE finished_at IS NOT NULL AND heads_json LIKE ?",
                          (f"%{project}!%",)):
        for ref in json.loads(r["heads_json"] or "{}"):
            proj, _, iid = ref.rpartition("!")
            if proj == project and iid.isdigit():
                gap = abs(datetime.fromisoformat(r["finished_at"]).timestamp() - at)
                if best is None or gap < best[0]:
                    best = (gap, int(iid))
    return best[1] if best else None


def derive(conn, project) -> list[dict]:
    known_texts = {_norm(r["text"]) for r in conn.execute("SELECT text FROM lessons") if r["text"]}
    proposals: list[dict] = []

    def propose(file, heading, text, ids, proj, iid):
        text = clean_line(text, 400)
        if not text or _norm(text) in known_texts:
            return
        known_texts.add(_norm(text))
        proposals.append({"file": file, "heading": heading, "text": text, "source_comment_ids": sorted(ids),
                          "project": proj, "iid": iid})

    rows = [dict(r) for r in conn.execute(
        "SELECT id, project, iid, rule, outcome FROM comments WHERE rule IS NOT NULL "
        "AND outcome IN ('rejected','accepted') ORDER BY id")]
    by_rule: dict[str, list[dict]] = {}
    for r in rows:
        by_rule.setdefault(r["rule"], []).append(r)
    excepted, let_go = _exception_rules(conn, project), _let_go_rules(conn)
    always_lines = _split(_read(config.MEMORY_DIR / ALWAYS[0]))
    sec = _section(always_lines, ALWAYS[1])
    always_text = "\n".join(always_lines[sec[0]:sec[1]]) if sec else ""

    for rule, rs in sorted(by_rule.items()):
        rej = [r for r in rs if r["outcome"] == "rejected"]
        acc = [r for r in rs if r["outcome"] == "accepted"]
        here = [r for r in rej if r["project"] == project]
        if len(here) >= REJECT_N and rule not in excepted:
            propose(lesson_file(project), "Conventions",
                    THRESHOLD_TEXT.format(rule=rule, n=REJECT_N), [r["id"] for r in here], project, here[-1]["iid"])
        if here and len(rej) >= REJECT_N and len({r["project"] for r in rej}) >= 2 and rule not in let_go:
            propose(*LET_GO, f"`{rule}`: rejected on {REJECT_N}+ auto-posted comments across 2+ projects; do not post it.",
                    [r["id"] for r in rej], project, here[-1]["iid"])
        mine = [r for r in acc if r["project"] == project]
        if mine and len(acc) >= ACCEPT_N and not rej and f"`{rule}`" not in always_text:
            propose(*ALWAYS, f"`{rule}`: accepted on {ACCEPT_N}+ auto-posted comments and never rejected.",
                    [r["id"] for r in acc], project, mine[-1]["iid"])

    for c in conn.execute("SELECT id, iid, outcome FROM comments WHERE project=? AND outcome IN ('rejected','answered') "
                          "ORDER BY id", (project,)).fetchall():
        want = "correct" if c["outcome"] == "rejected" else "answer"
        text = None
        for e in conn.execute("SELECT payload_json FROM events WHERE comment_id=? AND type='reply' ORDER BY id", (c["id"],)):
            p = json.loads(e["payload_json"] or "{}")
            if p.get("label") == want and p.get("rule_text"):
                text = reply_bullet(p.get("author"), project, c["iid"], p["rule_text"])
        if text:
            propose(lesson_file(project), "False alarms" if c["outcome"] == "rejected" else "Conventions",
                    text, [c["id"]], project, c["iid"])

    for e in conn.execute("SELECT * FROM events WHERE comment_id IS NULL AND type IN ('refuted','fact') ORDER BY id"):
        p = json.loads(e["payload_json"] or "{}")
        if p.get("project") != project:
            continue
        iid = _iid_of_event(conn, e, p)
        if e["type"] == "refuted":
            where = f" at {p['file']}:{p['line']}" if p.get("file") and p.get("line") else ""
            text = model_bullet(p.get("review_id"), project, iid,
                                f"{p.get('rule')}{where} was a false alarm: {p.get('refutation')}")
            heading = "False alarms"
        else:
            text, heading = model_bullet(p.get("review_id"), project, iid, p.get("text")), "Facts"
        if text:
            propose(lesson_file(project), heading, text, [], project, iid)
    return proposals


def model_bullet(review_id, project, iid, text) -> str | None:
    """A refuted candidate or gathered fact from a review's result file. The review model read MR text other
    people wrote, so like a reply it is quoted inert and attributed, never written as the skill's own rule."""
    q = quote_text(text if isinstance(text, str) else None, 300)
    if not q:
        return None
    rid = review_id if isinstance(review_id, int) and not isinstance(review_id, bool) else "?"
    return f'Model (review {rid}) noted on {_short(project, iid)}: "{q}"'


def is_known(conn, text: str) -> bool:
    return any(_norm(r["text"]) == _norm(clean_line(text, 400) or text) for r in
               conn.execute("SELECT text FROM lessons WHERE text IS NOT NULL"))


def _locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fh = os.fdopen(fd, "r+b")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def _insert(lines: list[str], heading: str, bullet: str) -> list[str]:
    sec = _section(lines, heading)
    if sec is None:
        body = lines[:-1] if lines and lines[-1] == "" else lines
        return body + ["", f"## {heading}", "", bullet, ""]
    start, end = sec
    last = max((i for i in range(start + 1, end) if lines[i].strip()), default=None)
    if last is None:
        at = start + 2 if start + 1 < end and lines[start + 1] == "" else start + 1
        add = [bullet] if at > start + 1 else ["", bullet]
    else:
        at, add = last + 1, [bullet]
    if at >= len(lines) or lines[at].startswith("## "):
        add = add + [""]
    return lines[:at] + add + lines[at:]


def write(conn, proposal: dict, now: float) -> int:
    ids = proposal.get("source_comment_ids") or []
    project, iid = proposal.get("project"), proposal.get("iid")
    if project is None and ids:
        row = conn.execute("SELECT project, iid FROM comments WHERE id=?", (max(ids),)).fetchone()
        project, iid = row["project"], row["iid"]
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    bullet = f"- {proposal['text']} (auto, {_short(project, iid)}, {day})"
    path = config.MEMORY_DIR / proposal["file"]
    fh = _locked(path)
    try:
        text = fh.read().decode("utf-8")
        if not text:
            title = project if proposal["file"].startswith("lessons/") else proposal["file"]
            text = f"# {title}\n\n" + "".join(f"## {h}\n\n" for h in HEADINGS)
        new = "\n".join(_insert(_split(text), proposal["heading"], bullet))
        fh.seek(0)
        fh.write(new.encode("utf-8"))
        fh.truncate()
    finally:
        fh.close()
    cur = conn.execute(
        "INSERT INTO lessons(file, heading, text, source_comment_ids_json, written_at) VALUES (?,?,?,?,?)",
        (proposal["file"], proposal["heading"], bullet, json.dumps(ids), datetime.fromtimestamp(now).isoformat()))
    conn.commit()
    return cur.lastrowid


def undo(conn, lesson_id) -> bool:
    row = conn.execute("SELECT * FROM lessons WHERE id=?", (lesson_id,)).fetchone()
    if row is None or row["undone_at"] or not row["text"]:
        return False
    path = config.MEMORY_DIR / row["file"]
    if not path.exists():
        return False
    fh = _locked(path)
    try:
        lines = _split(fh.read().decode("utf-8"))
        sec = _section(lines, row["heading"])
        idx = next((i for i in range(sec[0] + 1, sec[1]) if lines[i] == row["text"]), None) if sec else None
        if idx is None:
            return False
        del lines[idx]
        fh.seek(0)
        fh.write("\n".join(lines).encode("utf-8"))
        fh.truncate()
    finally:
        fh.close()
    conn.execute("UPDATE lessons SET undone_at=? WHERE id=?", (datetime.now().isoformat(), lesson_id))
    conn.commit()
    return True

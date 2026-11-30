"""Lessons: what the outcomes of posted comments teach, written to the reviewer's memory files, each undoable.
A port of the legacy lessons module, keyed by connection and repo.

Text from replies and from the reviewer model is untrusted (other people wrote it, or steered it): it is only ever
written quoted, attributed and made inert (no backticks, links, URLs or angle brackets).
"""
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from mergewise.application.ports.clock import Clock
from mergewise.application.ports.memory import MemoryFiles
from mergewise.application.ports.store import LessonRecord
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.finding import Outcome

from .use_cases.errors import Conflict, NotFound

HEADINGS = ("Conventions", "False alarms", "Recurring issue classes", "Facts")
PROFILE = "profile.md"
LET_GO = "Rules I let go"
ALWAYS = "Rules I always post"
GENERAL = "lessons/_general.md"
REJECT_N, ACCEPT_N = 3, 5
SUFFIX_RE = re.compile(r"\s*\(auto, [^)]*\)\s*$")
TOKEN_RE = re.compile(r"`([a-z][a-z0-9_-]*(?::[a-z0-9_-]+)?)`")
EXCEPTION_RE = re.compile(r"not enforced|exception|let go|do not (?:post|raise|flag)|don't (?:post|raise|flag)|"
                          r"not applied|skip", re.IGNORECASE)
# The bullet the rejected>=3 rule writes; the only automatic bullet that may demote a rule.
THRESHOLD_TEXT = "`{rule}` is not enforced in this repo: it was rejected on {n}+ posted comments; do not post it here."
THRESHOLD_RE = re.compile(r"^- `[^`]+` is not enforced in this repo: it was rejected on \d+\+ posted comments; "
                          r"do not post it here\. \(auto, [^)]*\)\s*$")


def repo_slug(repo: str) -> str:
    return repo.replace("/", "-")


def lesson_file(connection_id: str, repo: str) -> str:
    return f"lessons/{connection_id}/{repo_slug(repo)}.md"


def clean_line(text, limit: int = 300) -> str | None:
    """One markdown-safe line: no newlines, no heading or bullet lead, capped."""
    if not isinstance(text, str):
        return None
    line = re.sub(r"\s+", " ", text).strip()
    line = re.sub(r"^(?:[#>*+-]+\s*)+", "", line).strip()
    return line[:limit].rstrip() or None


def quote_text(text, limit: int = 200) -> str:
    """Untrusted text made inert: no backticks, links, URLs or angle brackets."""
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text or "")
    t = re.sub(r"https?://\S+", "", t)
    t = t.replace("`", "").replace("<", "").replace(">", "").replace('"', "'")
    return clean_line(t, limit) or ""


def _norm(text: str) -> str:
    return SUFFIX_RE.sub("", re.sub(r"^- ", "", text.strip())).strip()


def _section(lines: list[str], heading: str) -> tuple[int, int] | None:
    start = next((i for i, line in enumerate(lines) if line.strip() == f"## {heading}"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return start, end


def _bullets(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("- ")]


def insert_bullet(text: str, heading: str, bullet: str) -> str:
    lines = text.split("\n")
    sec = _section(lines, heading)
    if sec is None:
        body = lines[:-1] if lines and lines[-1] == "" else lines
        return "\n".join(body + ["", f"## {heading}", "", bullet, ""])
    start, end = sec
    last = max((i for i in range(start + 1, end) if lines[i].strip()), default=None)
    if last is None:
        at = start + 2 if start + 1 < end and lines[start + 1] == "" else start + 1
        add = [bullet] if at > start + 1 else ["", bullet]
    else:
        at, add = last + 1, [bullet]
    if at >= len(lines) or lines[at].startswith("## "):
        add = add + [""]
    return "\n".join(lines[:at] + add + lines[at:])


def remove_bullet(text: str, heading: str, bullet: str) -> str | None:
    lines = text.split("\n")
    sec = _section(lines, heading)
    idx = next((i for i in range(sec[0] + 1, sec[1]) if lines[i] == bullet), None) if sec else None
    if idx is None:
        return None
    del lines[idx]
    return "\n".join(lines)


@dataclass
class Proposal:
    file: str
    heading: str
    text: str
    ref: ChangeRef | None
    source_comment_ids: list[int] = field(default_factory=list)


class Lessons:
    def __init__(self, stores, files: MemoryFiles, display_ref: Callable[[ChangeRef], str], clock: Clock):
        self.s = stores
        self.files = files
        self.display_ref = display_ref
        self.clock = clock

    # ------------------------------------------------------------------ reading
    def _section_text(self, path: str, heading: str) -> str:
        lines = self.files.read(path).split("\n")
        sec = _section(lines, heading)
        return "\n".join(lines[sec[0] + 1:sec[1]]) if sec else ""

    def _known_rules(self) -> set[str]:
        return {c.rule for c in self.s.comments.with_outcomes(tuple(Outcome)) if c.rule}

    def _tokens(self, text: str, known: set[str]) -> set[str]:
        return {t for t in TOKEN_RE.findall(text) if ":" in t or t in known}

    def _let_go_rules(self) -> set[str]:
        return self._tokens(self._section_text(PROFILE, LET_GO), self._known_rules())

    def _exception_rules(self, connection_id: str, repo: str) -> set[str]:
        known, out = self._known_rules(), set()
        for b in _bullets(self._section_text(lesson_file(connection_id, repo), "Conventions").split("\n")):
            if SUFFIX_RE.search(b):  # automatic bullet: only the threshold template counts
                if not THRESHOLD_RE.match(b):
                    continue
            elif not EXCEPTION_RE.search(b):
                continue
            out |= self._tokens(b, known)
        return out

    def _rejected_in_repo(self, connection_id: str, repo: str) -> set[str]:
        counts: dict[str, int] = {}
        for c in self.s.comments.with_outcomes((Outcome.REJECTED,)):
            if c.rule and c.ref.connection_id == connection_id and c.ref.repo == repo:
                counts[c.rule] = counts.get(c.rule, 0) + 1
        return {r for r, n in counts.items() if n >= REJECT_N}

    def demoted_rules(self, ref: ChangeRef) -> tuple[str, ...]:
        """Rules the review prompt lists as demoted for this repo: let go in the profile, excepted in this repo's
        lessons, or rejected three or more times here."""
        return tuple(sorted(self._let_go_rules() | self._exception_rules(ref.connection_id, ref.repo)
                            | self._rejected_in_repo(ref.connection_id, ref.repo)))

    # ------------------------------------------------------------------ deriving
    def _bullet_ref(self, ref: ChangeRef | None) -> str:
        return self.display_ref(ref) if ref is not None else "?"

    def reply_bullet(self, author: str | None, ref: ChangeRef, text) -> str | None:
        q = quote_text(text)
        return f'Reported by @{author or "unknown"} on {self._bullet_ref(ref)}: "{q}"' if q else None

    def model_bullet(self, review_id, ref: ChangeRef, text) -> str | None:
        q = quote_text(text if isinstance(text, str) else None, 300)
        if not q:
            return None
        rid = review_id if isinstance(review_id, int) and not isinstance(review_id, bool) else "?"
        return f'Model (review {rid}) noted on {self._bullet_ref(ref)}: "{q}"'

    def derive(self, connection_id: str, repo: str) -> list[Proposal]:
        known = {_norm(r.text) for r in self.s.lessons.list(limit=10**6) if r.text and r.undone_at is None}
        out: list[Proposal] = []

        def propose(file, heading, text, ref, ids):
            text = clean_line(text, 400)
            if not text or _norm(text) in known:
                return
            known.add(_norm(text))
            out.append(Proposal(file, heading, text, ref, sorted(ids)))

        here_file = lesson_file(connection_id, repo)
        decided = self.s.comments.with_outcomes((Outcome.REJECTED, Outcome.ACCEPTED))
        by_rule: dict[str, list] = {}
        for c in decided:
            if c.rule:
                by_rule.setdefault(c.rule, []).append(c)
        excepted, let_go = self._exception_rules(connection_id, repo), self._let_go_rules()
        always_text = self._section_text(PROFILE, ALWAYS)

        def is_here(c):
            return c.ref.connection_id == connection_id and c.ref.repo == repo

        for rule, cs in sorted(by_rule.items()):
            rej = [c for c in cs if c.outcome == Outcome.REJECTED]
            acc = [c for c in cs if c.outcome == Outcome.ACCEPTED]
            here = [c for c in rej if is_here(c)]
            if len(here) >= REJECT_N and rule not in excepted:
                propose(here_file, "Conventions", THRESHOLD_TEXT.format(rule=rule, n=REJECT_N), here[-1].ref,
                        [c.id for c in here])
            repos = {(c.ref.connection_id, c.ref.repo) for c in rej}
            if here and len(rej) >= REJECT_N and len(repos) >= 2 and rule not in let_go:
                propose(PROFILE, LET_GO, f"`{rule}`: rejected on {REJECT_N}+ posted comments across 2+ repos; "
                                         "do not post it.", here[-1].ref, [c.id for c in rej])
            mine = [c for c in acc if is_here(c)]
            if mine and len(acc) >= ACCEPT_N and not rej and f"`{rule}`" not in always_text:
                propose(PROFILE, ALWAYS, f"`{rule}`: accepted on {ACCEPT_N}+ posted comments and never rejected.",
                        mine[-1].ref, [c.id for c in acc])

        for c in self.s.comments.with_outcomes((Outcome.REJECTED, Outcome.ANSWERED)):
            if not is_here(c):
                continue
            want = "correct" if c.outcome == Outcome.REJECTED else "answer"
            text = None
            for e in self.s.events.for_comment(c.id):
                if e.type == "reply" and e.payload.get("label") == want and e.payload.get("rule_text"):
                    text = self.reply_bullet(e.payload.get("author"), c.ref, e.payload["rule_text"])
            if text:
                propose(here_file, "False alarms" if c.outcome == Outcome.REJECTED else "Conventions", text, c.ref,
                        [c.id])

        for e in self.s.events.unattached(("refuted", "fact")):
            try:
                ref = ChangeRef.parse_key(e.payload.get("ref") or "")
            except ValueError:
                continue
            if ref.connection_id != connection_id or ref.repo != repo:
                continue
            p = e.payload
            if e.type == "refuted":
                where = f" at {p['file']}:{p['line']}" if p.get("file") and p.get("line") else ""
                text = self.model_bullet(p.get("review_id"), ref,
                                         f"{p.get('rule')}{where} was a false alarm: {p.get('refutation')}")
                heading = "False alarms"
            else:
                text, heading = self.model_bullet(p.get("review_id"), ref, p.get("text")), "Facts"
            if text:
                propose(here_file, heading, text, ref, [])
        return out

    # ------------------------------------------------------------------ writing
    def _new_file(self, path: str, ref: ChangeRef | None) -> str:
        if path == PROFILE:
            return f"# Profile\n\n## {ALWAYS}\n\n## {LET_GO}\n\n"
        title = ref.repo if ref is not None and path.startswith("lessons/") else path
        return f"# {title}\n\n" + "".join(f"## {h}\n\n" for h in HEADINGS)

    def write(self, p: Proposal) -> int:
        now = self.clock.now()
        bullet = f"- {p.text} (auto, {self._bullet_ref(p.ref)}, {now.date().isoformat()})"
        self.files.update(p.file, lambda text: insert_bullet(text or self._new_file(p.file, p.ref), p.heading, bullet))
        return self.s.lessons.add(LessonRecord(
            None, p.ref.connection_id if p.ref else "", p.ref.repo if p.ref and p.file != PROFILE else None,
            p.file, p.heading, bullet, tuple(p.source_comment_ids), now))

    def undo(self, lesson_id: int) -> LessonRecord:
        """Remove exactly that bullet from its file."""
        rec = self.s.lessons.get(lesson_id)
        if rec is None:
            raise NotFound(f"no lesson {lesson_id}")
        if rec.undone_at is not None:
            raise Conflict(f"lesson {lesson_id} is already undone")
        removed = []

        def change(text: str) -> str:
            new = remove_bullet(text, rec.heading, rec.text)
            removed.append(new is not None)
            return text if new is None else new

        self.files.update(rec.file, change)
        if not removed or not removed[0]:
            raise Conflict(f"lesson {lesson_id} is no longer in {rec.file}")
        self.s.lessons.mark_undone(lesson_id, self.clock.now())
        return self.s.lessons.get(lesson_id)

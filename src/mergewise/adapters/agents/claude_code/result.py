"""Read and check `<work>/result.json`. Anything off the exact schema fails the review before anything is posted."""
import json
from pathlib import Path

from mergewise.application.ports.reviewer_agent import MemberResult, ResultComment, ResultError, ReviewResult
from mergewise.domain.change_request import ChangeRef
from mergewise.domain.finding import Confidence, FindingKind, Severity
from mergewise.domain.review import Verdict

COMMENT_REQUIRED_STR = ("file", "body", "severity", "confidence", "kind")
COMMENT_OPTIONAL_STR = ("rule", "pass", "other_ref")
COMMENT_KEYS = set(COMMENT_REQUIRED_STR) | set(COMMENT_OPTIONAL_STR) | {"line", "old_line"}
TOP_KEYS = {"review_id", "verdict", "error", "members", "refuted", "facts", "skipped_demoted"}


class _Bad(Exception):
    pass


def _int_or_none(v) -> bool:
    return v is None or (isinstance(v, int) and not isinstance(v, bool))


def _comment(c) -> ResultComment:
    if not isinstance(c, dict):
        raise _Bad("a comment is not an object")
    extra = sorted(set(c) - COMMENT_KEYS)
    if extra:
        raise _Bad(f"unknown comment keys {extra}")
    bad = [k for k in COMMENT_REQUIRED_STR if not isinstance(c.get(k), str)]
    bad += [k for k in COMMENT_OPTIONAL_STR if c.get(k) is not None and not isinstance(c.get(k), str)]
    if bad:
        raise _Bad(f"comment fields must be strings: {bad}")
    if not _int_or_none(c.get("line")) or not _int_or_none(c.get("old_line")):
        raise _Bad("comment line/old_line must be integers or null")
    try:
        severity, confidence, kind = Severity(c["severity"]), Confidence(c["confidence"]), FindingKind(c["kind"])
    except ValueError as e:
        raise _Bad(f"comment {e}") from None
    return ResultComment(path=c["file"] or None, line=c.get("line"), old_line=c.get("old_line"), severity=severity,
                         confidence=confidence, kind=kind, body=c["body"], rule=c.get("rule"), pass_=c.get("pass"),
                         other_ref=c.get("other_ref"))


def _member(m, refs: set[ChangeRef] | None) -> MemberResult:
    if not isinstance(m, dict) or not isinstance(m.get("ref"), str):
        raise _Bad("every member needs a ref")
    try:
        ref = ChangeRef.parse_key(m["ref"])
    except ValueError:
        raise _Bad(f"bad member ref {m['ref']!r}") from None
    if refs is not None and ref not in refs:
        raise _Bad(f"member {ref.key} is not in this review")
    head = m.get("head_sha")
    if head is not None and not isinstance(head, str):
        raise _Bad(f"{ref.key}: head_sha must be a string")
    payload = m.get("payload")
    if payload is None:
        return MemberResult(ref, None, head_sha=head)
    if not isinstance(payload, dict):
        raise _Bad(f"{ref.key}: payload is not an object")
    extra = sorted(set(payload) - {"comments", "summary"})
    if extra:
        raise _Bad(f"{ref.key}: unknown payload keys {extra}")
    comments = payload.get("comments", [])
    summary = payload.get("summary", "")
    if not isinstance(comments, list) or not isinstance(summary, str):
        raise _Bad(f"{ref.key}: comments must be a list and summary a string")
    try:
        return MemberResult(ref, [_comment(c) for c in comments], summary, head_sha=head)
    except _Bad as e:
        raise _Bad(f"{ref.key}: {e}") from None


def read_result(path: Path, review_id: int, refs: list[ChangeRef] | None = None) -> ReviewResult | ResultError:
    """The parsed result, or why it is unusable. `refs`, when given, are the only members allowed."""
    if not path.is_file():
        return ResultError("invalid-result", "the review wrote no result.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return ResultError("invalid-result", "result.json is not valid JSON")
    try:
        if not isinstance(data, dict):
            raise _Bad("not a JSON object")
        if data.get("review_id") != review_id:
            raise _Bad(f"review_id is {data.get('review_id')!r}, not {review_id}")
        verdict = data.get("verdict")
        if verdict is not None and verdict not in {v.value for v in Verdict}:
            raise _Bad(f"bad verdict {verdict!r}")
        members = data.get("members")
        if not isinstance(members, list) or not members:
            raise _Bad("members must be a non-empty list")
        error = data.get("error")
        if error is not None and not isinstance(error, str):
            raise _Bad("error must be a string or null")
        parsed = [_member(m, None if refs is None else set(refs)) for m in members]
    except _Bad as e:
        return ResultError("invalid-result", str(e))
    return ReviewResult(review_id=review_id, verdict=Verdict(verdict) if verdict else None, members=parsed,
                        error=error, raw=data)

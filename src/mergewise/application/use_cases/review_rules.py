"""Rules shared by the poll tick, Retry and Review now: which review at a set's current heads blocks it, and when
a failed one may be retried. Ported from the legacy select module."""
from mergewise.domain.review import Review, ReviewStatus

# record refusals that count the heads as reviewed: never retried at those heads
ADVANCE_REFUSALS = ("hand-reviewed", "not-mine", "secret-in-payload")


def latest_at_heads(history: list[Review], current: dict) -> Review | None:
    """The newest auto review of the set at exactly these heads (history is newest first)."""
    return next((r for r in history if r.kind == "auto" and r.status != ReviewStatus.BASELINE and r.heads == current),
                None)


def failed_at_heads(history: list[Review], current: dict) -> Review | None:
    """The latest auto review at these heads, when it failed or stalled and Retry was not pressed."""
    r = latest_at_heads(history, current)
    if r is not None and r.status in (ReviewStatus.FAILED, ReviewStatus.STALLED) and r.retry_requested_at is None:
        return r
    return None


def undone_at_heads(history: list[Review], current: dict) -> bool:
    """The latest auto review at these heads was undone: the heads count as reviewed, but Review now may redo it."""
    r = latest_at_heads(history, current)
    return r is not None and r.status == ReviewStatus.UNDONE


def retry_refusal(r: Review, history: list[Review], current: dict) -> str | None:
    """Why a failed or stalled review may not be retried (Retry, or Review now acting as one); None when it may.
    Only the latest auto review of its set, at the heads it has now, never one record refused on purpose, and never
    one whose posting started unless nothing landed: nothing is reviewed twice."""
    if r.status not in (ReviewStatus.FAILED, ReviewStatus.STALLED):
        return f"review is {r.status}, not stalled or failed"
    latest = max((x.id for x in history if x.kind == "auto"), default=None)
    if r.id != latest:
        return "not the latest auto review of its set"
    if r.heads != current:
        return "the set's heads moved on since this review"
    refusal = (r.error or "").split(":", 1)[0]
    if refusal in ADVANCE_REFUSALS:
        return f"{refusal}: record counted these heads as reviewed"
    if r.posted_at is not None and not r.nothing_landed:
        return "posting-started"
    return None

from datetime import UTC, datetime, timedelta

from mergewise.domain.change_request import ChangeRef, ChangeRequest
from mergewise.domain.policies.due import MemberState, SetHistory, order_due, set_status
from mergewise.domain.policies.exclusion import is_excluded
from mergewise.domain.policies.settle import is_settled, newest_seen

T0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
A, B = ChangeRef("gl-1", "acme/api", 1), ChangeRef("gl-1", "acme/web", 2)


def cr(ref=A, draft=False, author="bob", mine=True):
    return ChangeRequest(ref, "t", author, "https://gitlab.example.com/x", "opened", draft, "b", "main", "", "H1", mine)


def test_own_mr_not_excluded():
    assert not is_excluded(cr(author="alice"))


def test_draft_excluded():
    assert is_excluded(cr(draft=True))


def test_settle_boundary():
    assert is_settled(T0, T0 + timedelta(seconds=600), 600)
    assert not is_settled(T0, T0 + timedelta(seconds=599), 600)
    assert is_settled(T0, T0, 0)
    assert not is_settled(None, T0 + timedelta(days=1), 600)  # a head with no time yet counts as just seen


def test_newest_seen_is_the_latest_or_none():
    assert newest_seen([T0, T0 + timedelta(seconds=5)]) == T0 + timedelta(seconds=5)
    assert newest_seen([T0, None]) is None


def m(ref=A, head="H1", last=None, seen=T0, mine=True, open_=True):
    return MemberState(ref, open_, mine, head, last, seen)


NO_HISTORY = SetHistory(running=False, last_reviewed_heads=None, failed_at_heads=False, retry_refusal=None,
                        baseline_only=False)
LATER = T0 + timedelta(seconds=700)


def test_status_none_when_closed_or_not_mine():
    assert set_status([m(open_=False)], NO_HISTORY, LATER, 600) is None
    assert set_status([m(mine=False)], NO_HISTORY, LATER, 600) is None


def test_status_running_wins():
    assert set_status([m()], SetHistory(True, None, False, None, False), LATER, 600) == ("running", None)


def test_status_reviewed_at_heads_and_baseline_detail():
    assert set_status([m(last="H1")], NO_HISTORY, LATER, 600) == ("reviewed", None)
    base = SetHistory(False, None, False, None, baseline_only=True)
    assert set_status([m(last="H1")], base, LATER, 600) == ("reviewed", "baseline")
    # Review now on a baseline-only set: not reviewed, and settle does not apply
    assert set_status([m(last="H1", seen=LATER)], base, LATER, 600, forced=True) == ("due", None)


def test_status_reviewed_from_set_history():
    hist = SetHistory(False, {A: "H1"}, False, None, False)
    assert set_status([m()], hist, LATER, 600) == ("reviewed", None)


def test_status_failed_at_heads_and_retry_rules():
    hist = SetHistory(False, {A: "H0"}, failed_at_heads=True, retry_refusal=None, baseline_only=False)
    assert set_status([m()], hist, LATER, 600) == ("failed", "failed at head")
    assert set_status([m()], hist, LATER, 600, forced=True) == ("due", None)  # Review now retries it
    refused = SetHistory(False, {A: "H0"}, True, "hand-reviewed", False)
    assert set_status([m()], refused, LATER, 600, forced=True) == ("failed", "hand-reviewed")


def test_status_settle_then_due():
    young = T0 + timedelta(seconds=100)
    assert set_status([m(), m(B, seen=young)], NO_HISTORY, T0 + timedelta(seconds=650), 600) == ("settle", None)
    assert set_status([m(), m(B, seen=young)], NO_HISTORY, T0 + timedelta(seconds=700), 600) == ("due", None)
    assert set_status([m(seen=None)], NO_HISTORY, LATER, 600) == ("settle", None)
    assert set_status([m(seen=LATER)], NO_HISTORY, LATER, 600, forced=True) == ("due", None)


def test_order_due_forced_first_then_oldest_settled():
    sets = [([A], T0 + timedelta(seconds=50), False), ([B], T0, False), ([ChangeRef("gh-2", "acme/cli", 3)], T0 +
            timedelta(seconds=99), True)]
    assert order_due(sets) == [[ChangeRef("gh-2", "acme/cli", 3)], [B], [A]]


def test_undone_review_counts_as_reviewed_but_review_now_redoes_it():
    hist = SetHistory(False, {A: "H1"}, False, None, False, redo_allowed=True)
    assert set_status([m(last="H1")], hist, LATER, 600) == ("reviewed", None)
    assert set_status([m(last="H1", seen=LATER)], hist, LATER, 600, forced=True) == ("due", None)

"""Ported from the legacy outcomes tests: the outcome of one posted comment."""
from mergewise.domain.finding import Outcome
from mergewise.domain.policies.classify import Event, FileDiff, decide, is_bot, line_touched


def reply(label, note="n1"):
    return Event("reply", {"label": label, "note_id": note})


def test_confirm_then_correct_then_answer_order():
    assert decide("finding", [reply("correct"), reply("confirm")])[0] is Outcome.ACCEPTED
    assert decide("finding", [reply("correct")])[0] is Outcome.REJECTED
    assert decide("question", [reply("answer")])[0] is Outcome.ANSWERED
    assert decide("finding", [reply("answer")])[0] is Outcome.OPEN


def test_line_change_and_close():
    assert decide("finding", [Event("line_changed", {"note_id": "s1"})])[0] is Outcome.ACCEPTED
    assert decide("finding", [Event("commit_touch", {"to": "H2"})])[0] is Outcome.ACCEPTED
    assert decide("finding", [Event("closed", {"state": "merged"})]) == (
        Outcome.IGNORED, "merged with no reply and no change to the line")
    assert decide("finding", []) == (Outcome.OPEN, None)


def test_is_bot():
    assert is_bot("Jenkins_Bot") and is_bot("robotx") and is_bot("dependabot[bot]")
    assert is_bot("secscan1", extra={"secscan1"}) and not is_bot("alice") and not is_bot(None)


DIFF = "@@ -10,3 +10,3 @@\n ctx\n-old\n+new\n ctx2\n"


def test_line_touched_old_side_only():
    diffs = [FileDiff("a.py", DIFF)]
    assert line_touched(diffs, "a.py", 11)
    assert not line_touched(diffs, "a.py", 10) and not line_touched(diffs, "a.py", 12)
    assert not line_touched(diffs, "b.py", 11) and not line_touched(diffs, "a.py", None)

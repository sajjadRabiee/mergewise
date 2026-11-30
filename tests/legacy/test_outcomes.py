from mergewise.legacy import outcomes

C_FINDING = {"kind": "finding", "file": "src/A.php", "line": 10}
C_QUESTION = {"kind": "question", "file": "src/A.php", "line": 10}


def ev(type_, **payload):
    return {"type": type_, "payload": payload}


def reply(label, **kw):
    return ev("reply", note_id=1, label=label, rule_text=None, **kw)


def test_confirm_reply_accepts():
    out, evidence = outcomes.decide(C_FINDING, [reply("confirm")])
    assert out == "accepted" and "confirm" in evidence


def test_correct_reply_rejects():
    assert outcomes.decide(C_FINDING, [reply("correct")])[0] == "rejected"


def test_answer_on_question_is_answered():
    assert outcomes.decide(C_QUESTION, [reply("answer")])[0] == "answered"


def test_answer_on_finding_is_not_final():
    assert outcomes.decide(C_FINDING, [reply("answer")])[0] == "open"


def test_other_reply_is_not_final():
    assert outcomes.decide(C_FINDING, [reply("other")])[0] == "open"


def test_system_note_accepts():
    note = ev("system_note", note_id=5, body="changed this line in [version 2 of the diff](/x/-/diffs?diff_id=1)")
    assert outcomes.decide(C_FINDING, [note])[0] == "accepted"
    plain = ev("system_note", note_id=5, body="changed this line in version 3 of the diff")
    assert outcomes.decide(C_FINDING, [plain])[0] == "accepted"
    other = ev("system_note", note_id=6, body="added 1 commit")
    assert outcomes.decide(C_FINDING, [other])[0] == "open"


def test_commit_touch_accepts():
    assert outcomes.decide(C_FINDING, [ev("commit_touch", to="abc")])[0] == "accepted"


def test_merged_without_signal_ignored():
    assert outcomes.decide(C_FINDING, [ev("mr_closed", state="merged")])[0] == "ignored"
    assert outcomes.decide(C_FINDING, [ev("mr_closed", state="closed")])[0] == "ignored"


def test_merged_with_signal_keeps_signal():
    events = [ev("mr_closed", state="merged"), reply("confirm")]
    assert outcomes.decide(C_FINDING, events)[0] == "accepted"


def test_resolved_alone_stays_open():
    assert outcomes.decide(C_FINDING, [ev("resolved")]) == ("open", None)


def test_compare_failed_is_no_signal():
    assert outcomes.decide(C_FINDING, [ev("compare_failed", status=404)]) == ("open", None)


def test_precedence_confirm_over_correct_over_touch():
    events = [ev("commit_touch"), reply("correct"), reply("confirm")]
    assert outcomes.decide(C_FINDING, events)[0] == "accepted"
    assert outcomes.decide(C_FINDING, events[:2])[0] == "rejected"


def diff(old_path, new_path, body, **kw):
    return {"old_path": old_path, "new_path": new_path, "diff": body, **kw}


HUNK = "@@ -8,6 +8,6 @@\n ctx8\n ctx9\n-old10\n+new10\n ctx11\n ctx12\n ctx13\n"


def test_line_touched_old_range():
    cmp = {"diffs": [diff("src/A.php", "src/A.php", HUNK)]}
    assert outcomes.line_touched(cmp, "src/A.php", 10) is True
    # context lines inside the hunk are not changed lines
    assert outcomes.line_touched(cmp, "src/A.php", 9) is False
    assert outcomes.line_touched(cmp, "src/A.php", 13) is False
    assert outcomes.line_touched(cmp, "src/B.php", 10) is False


def test_line_touched_tracks_old_numbers_across_added_lines():
    body = "@@ -1,3 +1,5 @@\n a\n+x\n+y\n-b\n c\n@@ -20,2 +22,2 @@\n-t\n+u\n z\n"
    cmp = {"diffs": [diff("f.php", "f.php", body)]}
    assert outcomes.line_touched(cmp, "f.php", 2) is True    # "b" is old line 2
    assert outcomes.line_touched(cmp, "f.php", 3) is False   # "c"
    assert outcomes.line_touched(cmp, "f.php", 20) is True
    assert outcomes.line_touched(cmp, "f.php", 21) is False


def test_line_touched_deleted_file_and_rename():
    gone = {"diffs": [diff("a.php", "a.php", "@@ -1,2 +0,0 @@\n-a\n-b\n", deleted_file=True)]}
    assert outcomes.line_touched(gone, "a.php", 2) is True
    moved = {"diffs": [diff("old.php", "new.php", "", renamed_file=True)]}
    assert outcomes.line_touched(moved, "old.php", 5) is False


def test_line_touched_empty_inputs():
    assert outcomes.line_touched({}, "a", 1) is False
    assert outcomes.line_touched({"diffs": []}, "a", 1) is False
    assert outcomes.line_touched({"diffs": [diff("a", "a", "")]}, "a", 1) is False
    assert outcomes.line_touched({"diffs": [diff("a", "a", HUNK)]}, "a", None) is False


def test_is_bot():
    assert outcomes.is_bot("SecScan1") and outcomes.is_bot("Jenkins_Bot") and outcomes.is_bot("robotx")
    assert not outcomes.is_bot("alice")

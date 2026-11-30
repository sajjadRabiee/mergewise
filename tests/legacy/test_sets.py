from mergewise.legacy import sets


def mr(path, iid, branch="b", title="t", desc=""):
    return {
        "project_id": 1,
        "iid": iid,
        "references": {"full": f"{path}!{iid}"},
        "source_branch": branch,
        "title": title,
        "description": desc,
        "web_url": f"https://gitlab.example.com/{path}/-/merge_requests/{iid}",
    }


def test_same_branch_different_projects_join():
    a = mr("acme/api", 1, "ABC-12-gold")
    b = mr("acme/web", 2, "ABC-12-gold")
    assert sets.group([a, b]) == [["acme/api!1", "acme/web!2"]]


def test_same_branch_same_project_does_not_join():
    a = mr("acme/api", 1, "fix")
    b = mr("acme/api", 2, "fix")
    assert sets.group([a, b]) == [["acme/api!1"], ["acme/api!2"]]


def test_description_link_joins():
    a = mr("acme/api", 1, "x", desc="see https://gitlab.example.com/acme/web/-/merge_requests/2")
    b = mr("acme/web", 2, "y")
    assert sets.group([a, b]) == [["acme/api!1", "acme/web!2"]]


def test_short_ref_link_joins():
    a = mr("acme/api", 1, "x", desc="needs acme/web!2")
    b = mr("acme/web", 2, "y")
    assert sets.group([a, b]) == [["acme/api!1", "acme/web!2"]]


def test_jira_key_joins():
    a = mr("acme/api", 1, "x", title="ABC-77 add x")
    b = mr("acme/web", 2, "feature/ABC-77-y")
    assert len(sets.group([a, b])) == 1


def test_transitive():
    a = mr("acme/api", 1, "same")
    b = mr("acme/web", 2, "same", desc="acme/core-lib!3")
    c = mr("acme/core-lib", 3, "other")
    assert sets.group([c, a, b]) == [
        ["acme/api!1", "acme/core-lib!3", "acme/web!2"]
    ]


def test_unrelated_stay_single():
    a = mr("acme/api", 1, "a")
    b = mr("acme/web", 2, "b")
    assert sets.group([a, b]) == [["acme/api!1"], ["acme/web!2"]]


def test_link_to_unlisted_mr_ignored():
    a = mr("acme/api", 1, "a", desc="acme/other!9")
    assert sets.group([a]) == [["acme/api!1"]]


def test_helpers():
    assert sets.set_key(["b!2", "a!1"]) == "a!1+b!2"
    assert sets.mr_ref(mr("g/p", 5)) == "g/p!5"
    assert sets.linked_refs(
        "https://gitlab.example.com/g/sub/p/-/merge_requests/7 and g/q!8"
    ) == {"g/sub/p!7", "g/q!8"}
    assert sets.jira_keys("ABC-1 and abc-2 XYZ-30") == {"ABC-1", "XYZ-30"}


def test_jira_keys_skip_tech_tokens():
    for text in ("UTF-8", "SHA-256", "ISO-8601", "PHP-8", "HTTP-2 and AES-128"):
        assert sets.jira_keys(text) == set(), text
    assert sets.jira_keys("ABC-123") == {"ABC-123"}
    assert sets.jira_keys("feature/ABC-12_beta, DEF-7-x") == {"ABC-12", "DEF-7"}
    assert sets.jira_keys("xABC-1 ABC-1a") == set()  # word-ish boundaries on both sides


def test_acronyms_do_not_join_sets():
    a = mr("acme/api", 1, "a", title="Move to UTF-8 everywhere")
    b = mr("acme/web", 2, "b", title="UTF-8 output")
    assert len(sets.group([a, b])) == 2

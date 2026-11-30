import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "src/mergewise/legacy/scripts" / "gitlab_review.py"


def load():
    spec = importlib.util.spec_from_file_location("gitlab_review", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fake_http(discussion_status=200):
    def http(method, url, body=None):
        if method == "GET" and url.endswith("/changes"):
            return 200, {"changes": []}
        if method == "GET":
            return 200, {"title": "t", "web_url": "https://x/mr/1", "state": "opened",
                         "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "H9"}}
        if url.endswith("/discussions"):
            if discussion_status >= 300:
                return discussion_status, {"message": "bad line"}
            return 201, {"id": "d1", "notes": [{"id": 77}]}
        return 201, {"id": 88}
    return http


def run(tmp_path, capsys, comments, summary="sum", status=200):
    mod = load()
    mod.http = fake_http(status)
    payload = tmp_path / "p.json"
    payload.write_text(json.dumps({"comments": comments, "summary": summary}))
    mod.cmd_post(["acme/api!1", str(payload)])
    return json.loads(capsys.readouterr().out)


def test_post_result_includes_ids(tmp_path, capsys):
    out = run(tmp_path, capsys, [{"file": "a.php", "line": 3, "body": "x", "rule": "style:dto"}])
    assert out["posted"][0] == {"file": "a.php", "line": 3, "discussion_id": "d1", "note_id": 77,
                                "fallback": False, "rule": "style:dto", "body": "x"}
    assert out["summary_note_id"] == 88
    assert out["head_sha"] == "H9"
    assert out["inline_posted"] == 1 and out["summary_posted"] is True


def test_fallback_comment_has_note_id(tmp_path, capsys):
    out = run(tmp_path, capsys, [{"file": "a.php", "line": 3, "body": "x", "kind": "question"}], status=400)
    p = out["posted"][0]
    assert p["fallback"] is True and p["discussion_id"] is None and p["note_id"] == 88
    assert p["kind"] == "question"
    assert out["inline_failed"] == 1 and out["fallback_notes"] == 1


def test_post_out_flag_writes_same_json(tmp_path, capsys):
    mod = load()
    mod.http = fake_http()
    payload = tmp_path / "p.json"
    payload.write_text(json.dumps({"comments": [{"file": "a.php", "line": 3, "body": "x", "rule": "style:dto"}],
                                   "summary": "sum"}))
    out = tmp_path / "post.json"
    mod.cmd_post(["acme/api!1", str(payload), "--out", str(out)])
    stdout = capsys.readouterr().out
    assert out.read_text(encoding="utf-8") == stdout
    assert json.loads(stdout)["posted"][0]["note_id"] == 77


def test_every_urlopen_has_a_timeout():
    """M4: a hung GitLab connection must not hang record (or the hand path) forever."""
    import ast

    for name in ("gitlab_review.py", "replies.py"):
        tree = ast.parse((Path(__file__).resolve().parents[2] / "src/mergewise/legacy/scripts" / name).read_text())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "urlopen"]
        assert calls and all(any(k.arg == "timeout" for k in c.keywords) for c in calls), name

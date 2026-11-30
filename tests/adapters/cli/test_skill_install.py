"""`mergewise skill install`, the interactive skill, and the host verbs it uses outside a review."""
import io
import json
import re

import pytest
import yaml
from test_cli import HOST_ENV, Recorder, fake_host

from mergewise.adapters.cli import __main__ as cli
from mergewise.adapters.cli.api_client import ApiClient
from mergewise.adapters.cli.commands.skill import MARKER, skill_source
from mergewise.application.testing import fakes


def install(tmp_path, *extra):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["skill", "install", "--dir", str(tmp_path), *extra], stdout=out, stderr=err, environ={})
    return code, out.getvalue(), err.getvalue()


def test_install_into_tmp(tmp_path):
    code, out, _ = install(tmp_path)
    target = tmp_path / "mergewise"
    assert code == 0 and str(target) in out
    assert (target / "SKILL.md").is_file() and (target / MARKER).is_file()
    for ref in ("verification.md", "style.md", "legibility.md", "cross-repo.md", "learn.md"):
        assert (target / "references" / ref).is_file(), ref


def test_reinstall_updates_its_own_dir(tmp_path):
    install(tmp_path)
    (tmp_path / "mergewise" / "SKILL.md").write_text("old")
    assert install(tmp_path)[0] == 0
    assert (tmp_path / "mergewise" / "SKILL.md").read_text() != "old"


def test_refuses_foreign_dir(tmp_path):
    foreign = tmp_path / "mergewise"
    foreign.mkdir()
    (foreign / "SKILL.md").write_text("someone else's skill")
    code, _, err = install(tmp_path)
    assert code == 1 and "not written by mergewise" in err
    assert (foreign / "SKILL.md").read_text() == "someone else's skill"


def test_skill_md_frontmatter_valid():
    text = (skill_source() / "SKILL.md").read_text()
    m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    assert m
    meta = yaml.safe_load(m.group(1))
    assert meta["name"] == "mergewise" and isinstance(meta["description"], str)
    assert 0 < len(meta["description"]) <= 1024
    for verb in ("mergewise host fetch", "mergewise host post", "AskUserQuestion", "references/verification.md"):
        assert verb in text, verb


def test_host_verbs_outside_a_review_use_the_api_and_secret_store():
    host = fake_host()
    secrets = fakes.InMemorySecretStore()
    secrets.put("gl-1", "read", "tok-SECRET-read")
    tokens = []
    rec = Recorder({("GET", "/connections"): (200, [{"id": "gl-1", "host_kind": "gitlab",
                                                     "base_url": "https://gitlab.example.com", "label": "W"}])})
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["host", "fetch", "gl-1:acme/api:12"], client=ApiClient("http://x", "t", transport=rec),
                    stdin=io.StringIO(), stdout=out, stderr=err, environ={},
                    host_factory=lambda c, t: (tokens.append(t), host)[1], secrets=secrets)
    assert code == 0, err.getvalue()
    assert tokens == ["tok-SECRET-read"] and json.loads(out.getvalue())["title"] == "Add limits"


def test_host_approve_is_interactive_only():
    host = fake_host()
    secrets = fakes.InMemorySecretStore()
    secrets.put("gl-1", "write", "tok-SECRET-write")
    rec = Recorder({("GET", "/connections"): (200, [{"id": "gl-1", "host_kind": "gitlab",
                                                     "base_url": "https://gitlab.example.com", "label": "W"}])})
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["host", "approve", "gl-1:acme/api:12"], client=ApiClient("http://x", "t", transport=rec),
                    stdin=io.StringIO(), stdout=out, stderr=err, environ={}, host_factory=lambda c, t: host,
                    secrets=secrets)
    assert code == 0 and host.posted[-1][0] == "approve"
    code = cli.main(["host", "approve", "gl-1:acme/api:12"], stdin=io.StringIO(), stdout=out, stderr=err,
                    environ={**HOST_ENV, "MERGEWISE_REVIEWER": "1"}, host_factory=lambda c, t: host, secrets=secrets)
    assert code == 2


@pytest.mark.parametrize("name", ["SKILL.md"])
def test_skill_is_scrubbed_and_generic(name):
    text = (skill_source() / name).read_text()
    assert "/" + "Users/" not in text and "glab" not in text

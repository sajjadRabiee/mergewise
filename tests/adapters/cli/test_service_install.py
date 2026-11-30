"""`mergewise service install`: a launchd agent or a systemd user unit, from templates, never with fixed paths."""
import io
import plistlib
import sys
from pathlib import Path

from mergewise import config as config_mod
from mergewise.adapters.cli import __main__ as cli
from mergewise.adapters.cli.commands.service import launchd_plist, systemd_unit


def test_launchd_plist_has_no_hardcoded_home(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)  # the resolved claude path is derived, not hardcoded
    cfg = config_mod.load(tmp_path)
    data = launchd_plist(cfg, home=Path("/home/someone"))
    plist = plistlib.loads(data)
    assert plist["ProgramArguments"] == [sys.executable, "-m", "mergewise.adapters.cli", "serve"]
    assert plist["RunAtLoad"] and plist["KeepAlive"]
    env = plist["EnvironmentVariables"]
    assert env["HOME"] == "/home/someone" and env["MERGEWISE_HOME"] == str(tmp_path)
    assert plist["StandardErrorPath"].startswith(str(cfg.data_dir))
    text = data.decode()
    derived = (sys.executable, str(Path(sys.executable).parent), str(tmp_path))  # computed at install time
    for value in derived:
        text = text.replace(value, "")
    assert "/" + "Users/" not in text and "/home/" not in text.replace("/home/someone", "")


def test_systemd_unit_execstart(tmp_path):
    cfg = config_mod.load(tmp_path)
    unit = systemd_unit(cfg)
    assert f"ExecStart={sys.executable} -m mergewise.adapters.cli serve" in unit
    assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit
    assert f"Environment=MERGEWISE_HOME={tmp_path}" in unit


def test_install_writes_the_file_and_runs_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("subprocess.run", lambda *a, **k: calls.append(a))
    out = io.StringIO()
    target = tmp_path / "agents"
    code = cli.main(["service", "install", "--dir", str(target), "--platform", "linux"], stdout=out,
                    stderr=io.StringIO(), environ={"MERGEWISE_HOME": str(tmp_path)})
    assert code == 0 and (target / "mergewise.service").is_file() and calls == []
    assert "systemctl --user enable --now mergewise" in out.getvalue()
    out = io.StringIO()
    cli.main(["service", "install", "--dir", str(target), "--platform", "darwin"], stdout=out, stderr=io.StringIO(),
             environ={"MERGEWISE_HOME": str(tmp_path)})
    assert (target / "dev.mergewise.service.plist").is_file() and "launchctl" in out.getvalue()


def test_install_elsewhere_prints_instructions(tmp_path):
    out = io.StringIO()
    code = cli.main(["service", "install", "--dir", str(tmp_path), "--platform", "win32"], stdout=out,
                    stderr=io.StringIO(), environ={"MERGEWISE_HOME": str(tmp_path)})
    assert code == 0 and "mergewise serve" in out.getvalue() and list(tmp_path.iterdir()) == []


def test_units_find_claude_and_take_secrets_from_the_environment_only(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/opt/claude-bin/claude" if name == "claude" else None)
    cfg = config_mod.load(tmp_path)
    plist = plistlib.loads(launchd_plist(cfg, home=Path("/home/someone")))
    path = plist["EnvironmentVariables"]["PATH"].split(":")
    assert "/home/someone/.local/bin" in path and "/opt/claude-bin" in path
    assert "ANTHROPIC_API_KEY" not in plist["EnvironmentVariables"]
    unit = systemd_unit(cfg)
    assert "Environment=PATH=" in unit and "%h/.local/bin" in unit and "/opt/claude-bin" in unit
    assert "EnvironmentFile=-%h/.config/mergewise/service.env" in unit

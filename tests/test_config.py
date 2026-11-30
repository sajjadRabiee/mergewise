"""mergewise.config.load(): config.toml with defaults, rooted at MERGEWISE_HOME in tests."""
import re

from mergewise import config


def test_defaults_under_home(tmp_path):
    cfg = config.load(tmp_path)
    assert cfg.home == tmp_path
    assert cfg.config_dir == tmp_path and cfg.data_dir == tmp_path / "data"
    assert (cfg.port, cfg.tick_s, cfg.settle_s, cfg.review_timeout_s) == (8766, 300, 600, 1800)
    assert cfg.cors_origins == ("http://localhost:5173",)
    assert cfg.host is None and cfg.user_id is None and cfg.dashboard_url is None


def test_env_home_used_when_no_argument(tmp_path, monkeypatch):
    monkeypatch.setenv("MERGEWISE_HOME", str(tmp_path))
    assert config.load().config_dir == tmp_path


def test_xdg_dirs_when_no_home(tmp_path, monkeypatch):
    monkeypatch.delenv("MERGEWISE_HOME")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xc"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xd"))
    cfg = config.load()
    assert cfg.config_dir == tmp_path / "xc" / "mergewise" and cfg.data_dir == tmp_path / "xd" / "mergewise"


def test_dot_dirs_when_no_home_and_no_xdg(tmp_path, monkeypatch):
    monkeypatch.delenv("MERGEWISE_HOME")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = config.load()
    assert cfg.config_dir == tmp_path / ".config" / "mergewise"
    assert cfg.data_dir == tmp_path / ".local" / "share" / "mergewise"


def test_ui_dashboard_url(tmp_path):
    (tmp_path / "config.toml").write_text('[ui]\ndashboard_url = "http://localhost:5173"\n')
    assert config.load(tmp_path).dashboard_url == "http://localhost:5173"


def test_unknown_ui_key_is_an_error(tmp_path):
    (tmp_path / "config.toml").write_text('[ui]\ntheme = "dark"\n')
    try:
        config.load(tmp_path)
    except config.ConfigError as e:
        assert "theme" in str(e)
    else:
        raise AssertionError("unknown [ui] key accepted")


def test_config_toml_overrides(tmp_path):
    (tmp_path / "config.toml").write_text(
        'port = 9000\ntick_s = 60\nsettle_s = 0\nhost = "gitlab.example.com"\nuser_id = 4242\n'
        'cors_origins = ["http://localhost:3000"]\nticket_key_regex = "ABC-[0-9]+"\n')
    cfg = config.load(tmp_path)
    assert (cfg.port, cfg.tick_s, cfg.settle_s, cfg.host, cfg.user_id) == (9000, 60, 0, "gitlab.example.com", 4242)
    assert cfg.cors_origins == ("http://localhost:3000",) and cfg.ticket_key_regex == "ABC-[0-9]+"


def test_default_ticket_regex_skips_tech_tokens(tmp_path):
    rx = re.compile(config.load(tmp_path).ticket_key_regex)
    for text in ("UTF-8", "SHA-256", "ISO-8601", "PHP-8", "HTTP-2 and AES-128", "XPP-1a"):
        assert not rx.findall(text), text
    assert rx.findall("feature/ABC-12_beta and XYZ-7-x") == ["ABC-12", "XYZ-7"]


def test_unknown_key_is_an_error(tmp_path):
    (tmp_path / "config.toml").write_text("tik_s = 5\n")
    try:
        config.load(tmp_path)
    except config.ConfigError as e:
        assert "tik_s" in str(e)
    else:
        raise AssertionError("unknown key accepted")



def test_no_extensions_by_default(tmp_path):
    assert config.load(tmp_path).extensions == ()


def test_extensions_from_config_toml(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[extensions.metrics]\nprompt_fragment = "Check dashboards."\nallowed_tools = ["mcp__metrics__query"]\n'
        'network_hosts = ["metrics.example.com"]\n\n[extensions.notes]\nprompt_fragment = "Read the notes."\n')
    exts = config.load(tmp_path).extensions
    assert [e.name for e in exts] == ["metrics", "notes"]
    m = exts[0]
    assert m.prompt_fragment == "Check dashboards." and m.allowed_tools == ["mcp__metrics__query"]
    assert m.network_hosts == ["metrics.example.com"] and m.sandbox_read == []


def test_bad_extension_is_an_error(tmp_path):
    for bad in ('[extensions.x]\nallowed_tools = ["a"]\n', '[extensions.x]\nprompt_fragment = "p"\nshell = "rm"\n',
                '[extensions.x]\nprompt_fragment = "p"\nnetwork_hosts = "one"\n'):
        (tmp_path / "config.toml").write_text(bad)
        try:
            config.load(tmp_path)
        except config.ConfigError:
            continue
        raise AssertionError(f"accepted {bad!r}")

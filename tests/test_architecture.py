"""The Dependency Rule: domain <- application <- adapters <- main."""
import ast
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "mergewise"
FORBIDDEN_TOP = {"keyring", "sqlite3", "urllib", "http", "subprocess", "platformdirs", "yaml", "socket", "requests"}
ALLOWED_INTERNAL = {
    "domain": ("mergewise.domain",),
    "application": ("mergewise.domain", "mergewise.application"),
}


def _module_name(path: Path) -> str:
    rel = path.relative_to(PKG.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pkg = _module_name(path).rsplit(".", 0 if path.name == "__init__.py" else 1)[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield node.lineno, a.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = pkg.split(".")
                base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
                yield node.lineno, ".".join([*base, *([node.module] if node.module else [])])
            else:
                yield node.lineno, node.module


def violations(layer: str) -> list[str]:
    out = []
    for path in sorted((PKG / layer).rglob("*.py")):
        for line, name in _imports(path):
            top = name.split(".")[0]
            where = f"{path.relative_to(PKG)}:{line} imports {name}"
            if top in FORBIDDEN_TOP or top == "mergewise" and not name.startswith(ALLOWED_INTERNAL[layer]):
                out.append(where)
    return out


def test_architecture_dependency_rule():
    assert (PKG / "domain").is_dir() and (PKG / "application").is_dir()
    found = violations("domain") + violations("application")
    assert not found, "\n".join(found)


def test_checker_catches_a_forbidden_import(tmp_path, monkeypatch):
    fake = tmp_path / "mergewise"
    (fake / "domain").mkdir(parents=True)
    (fake / "application").mkdir()
    (fake / "domain" / "bad.py").write_text("import sqlite3\nfrom mergewise.adapters import x\nfrom ..legacy import y\n")
    monkeypatch.setattr(__import__(__name__), "PKG", fake)
    found = violations("domain")
    assert len(found) == 3, found


def test_no_legacy_imports():
    assert not (PKG / "legacy").exists()
    found = []
    for path in sorted(PKG.rglob("*.py")):
        for line, name in _imports(path):
            if name and name.startswith("mergewise.legacy"):
                found.append(f"{path.relative_to(PKG)}:{line}")
    assert not found, found

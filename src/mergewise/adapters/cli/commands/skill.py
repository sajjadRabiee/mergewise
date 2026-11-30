"""`mergewise skill install`: copy the interactive review skill into a Claude Code skills directory."""
import shutil
from pathlib import Path

from mergewise import __version__

MARKER = ".mergewise-skill"


def skill_source() -> Path:
    return Path(__file__).resolve().parents[3] / "reviewer" / "interactive"


def references_source() -> Path:
    return Path(__file__).resolve().parents[3] / "reviewer" / "references"


def install(ctx, args) -> int:
    root = Path(args.dir).expanduser()
    target = root / "mergewise"
    if target.exists() and not (target / MARKER).is_file():
        ctx.stderr.write(f"mergewise: {target} exists and was not written by mergewise; not touching it\n")
        return 1
    if target.exists():
        shutil.rmtree(target)
    (target / "references").mkdir(parents=True)
    shutil.copy2(skill_source() / "SKILL.md", target / "SKILL.md")
    for ref in sorted(references_source().glob("*.md")):
        shutil.copy2(ref, target / "references" / ref.name)
    (target / MARKER).write_text(f"installed by mergewise {__version__}\n", encoding="utf-8")
    ctx.stdout.write(f"installed the mergewise skill in {target}\n")
    return 0

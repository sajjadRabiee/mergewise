"""The reviewer's memory files on disk, under one directory. Writes are locked and atomic."""
import fcntl
import os
from collections.abc import Callable
from pathlib import Path


class MemoryDir:
    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, rel_path: str) -> Path:
        rel = Path(rel_path)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"memory paths are relative and stay inside the memory dir: {rel_path!r}")
        return self.root / rel

    def read(self, rel_path: str) -> str:
        path = self._path(rel_path)
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def update(self, rel_path: str, change: Callable[[str], str]) -> None:
        path = self._path(rel_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = path.with_name(path.name + ".lock")
        with open(lock, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            new = change(self.read(rel_path))
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, path)

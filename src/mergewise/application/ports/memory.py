"""The reviewer's memory files (profile and lessons), as text, addressed relative to the memory dir."""
from collections.abc import Callable
from typing import Protocol, runtime_checkable


@runtime_checkable
class MemoryFiles(Protocol):
    def read(self, rel_path: str) -> str:
        """The file's text, or "" when it does not exist."""
        ...

    def update(self, rel_path: str, change: Callable[[str], str]) -> None:
        """Replace the file's text with change(text), atomically and under a lock (creates it when missing)."""
        ...

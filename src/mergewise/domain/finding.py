"""What a review says about the code, and what became of it."""
from dataclasses import dataclass
from enum import StrEnum


class Severity(StrEnum):
    BLOCKER = "blocker"
    MAJOR = "major"
    MINOR = "minor"
    NIT = "nit"

    @property
    def rank(self) -> int:
        """0 is the worst."""
        return list(Severity).index(self)


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class FindingKind(StrEnum):
    FINDING = "finding"
    QUESTION = "question"


class Outcome(StrEnum):
    OPEN = "open"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    ANSWERED = "answered"
    IGNORED = "ignored"


@dataclass(frozen=True)
class Finding:
    path: str | None
    line: int | None
    severity: Severity
    confidence: Confidence
    kind: FindingKind
    body: str
    rule: str | None = None
    pass_: str | None = None

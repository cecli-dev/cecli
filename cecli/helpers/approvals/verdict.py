"""Public verdict and category types."""

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class ApprovalMode(str, Enum):
    MANUAL = "manual"
    AUTO = "auto"
    YOLO = "yolo"

    @classmethod
    def parse(cls, value, default=None):
        """Parse a mode, accepting the legacy boolean spellings."""
        if value is None:
            return default or cls.MANUAL

        if isinstance(value, cls):
            return value

        if isinstance(value, bool):
            return cls.AUTO if value else cls.MANUAL

        text = str(value).strip().lower()
        aliases = {
            "manual": cls.MANUAL,
            "ask": cls.MANUAL,
            "auto": cls.AUTO,
            "yes": cls.AUTO,
            "yes-always": cls.AUTO,
            "yolo": cls.YOLO,
            "yes-always-commands": cls.YOLO,
            "all": cls.YOLO,
            "none": cls.YOLO,
        }

        if text not in aliases:
            raise ValueError(f"Unknown approval mode {value!r}; expected manual, auto, or yolo")

        return aliases[text]


class BlockAction(str, Enum):
    ASK = "ask"
    BLOCK = "block"

    @classmethod
    def parse(cls, value, default=None):
        """Parse what auto mode does when a guard rule flags a command."""
        if value is None:
            return default or cls.BLOCK

        if isinstance(value, cls):
            return value

        text = str(value).strip().lower()
        aliases = {
            "ask": cls.ASK,
            "delegate": cls.ASK,
            "prompt": cls.ASK,
            "block": cls.BLOCK,
            "deny": cls.BLOCK,
        }

        if text not in aliases:
            raise ValueError(f"Unknown approval behavior {value!r}; expected ask or block")

        return aliases[text]


class Category(str, Enum):
    CATASTROPHE = "catastrophe"
    GIT = "git"
    REMOTE = "remote"
    CONTAINERS = "containers"
    COMPROMISE = "compromise"


CATEGORIES = tuple(category.value for category in Category)


@dataclass(frozen=True)
class GuardVerdict:
    decision: str = "allow"
    category: Optional[str] = None
    rule: str = ""
    reason: str = ""

    @property
    def blocked(self) -> bool:
        return self.decision == "block"

    def __bool__(self) -> bool:
        return self.blocked

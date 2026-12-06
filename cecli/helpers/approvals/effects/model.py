"""Effect model produced by command handlers and consumed by rule evaluation."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

# Path classes are deliberately coarse: rules combine them with command effects.
SYSTEM_TREE = "system_tree"
MACHINE_WIDE = "machine_wide_folder"
HOME_FOLDER = "home_folder"
PROJECT_ROOT = "project_root"
OUTSIDE_WORKSPACE = "outside_workspace"
TEMPORARY = "temporary"
CREDENTIAL = "credential"
RAW_STORAGE = "raw_storage"
OTHER = "other"


@dataclass(frozen=True)
class EvalContext:
    """Host facts available to analyzers."""

    cwd: Path
    home: Path
    project_root: Path
    os_name: str = "linux"
    env: Mapping[str, str] = field(default_factory=dict)

    def child(self, cwd: Path) -> "EvalContext":
        return EvalContext(
            cwd=cwd,
            home=self.home,
            project_root=self.project_root,
            os_name=self.os_name,
            env=self.env,
        )


@dataclass(frozen=True)
class Effect:
    """One normalized effect of a command.

    ``kind`` uses the ``domain.action`` vocabulary (``fs.delete``,
    ``git.force_push``, ``network.upload``, ...). ``target`` is an absolute path
    when statically known. ``attributes`` carries command-specific details such
    as ``recursive=True`` or ``url=...``.
    """

    kind: str
    command: str
    target: Optional[Path] = None
    path_class: Optional[str] = None
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def get(self, name: str, default: Any = None) -> Any:
        return self.attributes.get(name, default)

    @property
    def recursive(self) -> bool:
        return bool(self.attributes.get("recursive"))

    def classify(self, path_class: Optional[str]) -> "Effect":
        if path_class is None or self.path_class is not None:
            return self

        attributes = dict(self.attributes)
        return Effect(self.kind, self.command, self.target, path_class, attributes)


@dataclass(frozen=True)
class Finding:
    """A rule match."""

    rule: str
    category: str
    reason: str
    command: str = ""


@dataclass(frozen=True)
class Verdict:
    """Final guard decision."""

    blocked: bool = False
    category: Optional[str] = None
    rule: str = ""
    reason: str = ""
    command: str = ""

    def __bool__(self) -> bool:
        return self.blocked


ALLOW = Verdict()


# Connector values used by the parser and resolver.
CONNECTORS: Tuple[str, ...] = (";", "&&", "||", "|", "&", "\n")

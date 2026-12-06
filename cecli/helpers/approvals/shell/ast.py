"""Shell syntax tree shared by the lexer, parser, resolver, and effect models."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass(frozen=True)
class Word:
    """A shell word.

    ``value`` has quotes and escapes removed but keeps expansion syntax such as
    ``$HOME``. ``dynamic`` is true when the word contains an expansion or a
    command substitution, so callers must not treat ``value`` as a literal.
    ``substitution`` holds the raw source inside ``$(...)`` or backticks when
    present, so the resolver can analyze it recursively.
    """

    raw: str
    value: str
    quoted: bool = False
    dynamic: bool = False
    glob: bool = False
    substitution: Optional[str] = None

    def literal(self) -> Optional[str]:
        return None if self.dynamic else self.value


@dataclass(frozen=True)
class Redirect:
    """A redirection such as ``> file`` or ``2>&1``."""

    op: str
    target: Optional[Word] = None


@dataclass
class SimpleCommand:
    """One simple command in a pipeline."""

    words: List[Word] = field(default_factory=list)
    redirects: List[Redirect] = field(default_factory=list)
    connector: Optional[str] = None
    source: str = ""


@dataclass
class Pipeline:
    """Commands connected by pipes or list operators."""

    commands: List[SimpleCommand] = field(default_factory=list)


@dataclass
class Program:
    """A parsed shell program.

    ``functions`` maps function names to their body. Function bodies are
    analyzed recursively because an agent can define and then invoke one.
    """

    pipelines: List[Pipeline] = field(default_factory=list)
    functions: Dict[str, "Program"] = field(default_factory=dict)

    def iter_commands(self):
        for pipeline in self.pipelines:
            for command in pipeline.commands:
                yield command

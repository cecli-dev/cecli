"""Decision endpoints in the System One, OpenAI and Gemini dialects.

A decision endpoint answers typed questions about a state in one
non-generative pass. Three wire dialects are supported and selected with the
``api`` config key:

- ``system_one`` (default): TypeSafe Jev, ``POST /v1/systemone``, with a
  ``state`` plus a ``questions`` map and a yes/no type of ``noul``.
- ``openai``: OpenAI Decisions, ``POST /v1/decisions``, with an ``input`` plus
  a ``questions`` array and a yes/no type of ``predicate``.
- ``gemini``: Gemini Decisions, ``POST /v1beta/decisions``, with an ``input``
  plus a ``questions`` map and a yes/no type of ``noul``.

Four layers live here, from the wire up:

- :mod:`cecli.helpers.decisions.adapters` - per-dialect request building and
  response normalization.
- :mod:`cecli.helpers.decisions.types` - the question/answer vocabulary
  (``predicate`` / ``choice`` / ``score``) and canonical answer parsing.
- :mod:`cecli.helpers.decisions.api` - one call per decision (:func:`decide`,
  :func:`judge`, :func:`rate`) plus :func:`evaluate` / :func:`ask` for
  several questions over one state.
- :mod:`cecli.helpers.decisions.integrations` - the shorthand forms other cecli
  subsystems (hooks today) use, so their call sites stay one-liners.

Endpoint settings come from ``--decisions`` (or the ``decisions`` config-file
key), installed with :func:`configure`, or from ``DECISIONS_*`` /
``SYSTEM_ONE_*`` defaults.
"""

from cecli.helpers.decisions.adapters import (
    API_DIALECTS,
    DEFAULT_API,
    GEMINI,
    OPENAI,
    SYSTEM_ONE,
    GeminiAdapter,
    OpenAIAdapter,
    SystemOneAdapter,
    get_adapter,
    normalize_api,
)
from cecli.helpers.decisions.api import (
    DECIDE_QUESTION_ID,
    JUDGE_QUESTION_ID,
    RATE_QUESTION_ID,
    ask,
    decide,
    evaluate,
    judge,
    rate,
)
from cecli.helpers.decisions.client import DecisionsClient, DecisionsError
from cecli.helpers.decisions.config import (
    DEFAULT_API_BASE,
    DEFAULT_MODEL_NAME,
    DEFAULT_MODEL_NAMES,
    ENDPOINT_PATH,
    ENDPOINT_PATHS,
    DecisionsConfig,
    configure,
    get_config,
    is_configured,
    reset,
)
from cecli.helpers.decisions.types import (
    CHOICE,
    PREDICATE,
    QUESTION_TYPES,
    SCORE,
    ChoiceAnswer,
    DecisionsResponse,
    PredicateAnswer,
    RefusalAnswer,
    ScoreAnswer,
    build_payload,
    choice,
    parse_answer,
    parse_response,
    predicate,
    score,
)

__all__ = [
    "API_DIALECTS",
    "CHOICE",
    "DEFAULT_API",
    "DEFAULT_API_BASE",
    "DECIDE_QUESTION_ID",
    "DEFAULT_MODEL_NAME",
    "DEFAULT_MODEL_NAMES",
    "ENDPOINT_PATH",
    "ENDPOINT_PATHS",
    "GEMINI",
    "JUDGE_QUESTION_ID",
    "OPENAI",
    "PREDICATE",
    "QUESTION_TYPES",
    "RATE_QUESTION_ID",
    "SCORE",
    "SYSTEM_ONE",
    "ChoiceAnswer",
    "DecisionsClient",
    "DecisionsConfig",
    "DecisionsError",
    "DecisionsResponse",
    "GeminiAdapter",
    "OpenAIAdapter",
    "PredicateAnswer",
    "RefusalAnswer",
    "ScoreAnswer",
    "SystemOneAdapter",
    "ask",
    "build_payload",
    "choice",
    "configure",
    "decide",
    "evaluate",
    "get_adapter",
    "get_config",
    "is_configured",
    "judge",
    "normalize_api",
    "parse_answer",
    "parse_response",
    "predicate",
    "rate",
    "reset",
    "score",
]

---
parent: Configuration
nav_order: 46
description: Configure a decision endpoint (System One, OpenAI Decisions or Gemini Decisions) for instant structured judgements.
---

# Decisions

A *decisions* endpoint answers **typed questions** about a *state* in a single non-generative pass:
no tokens are streamed, and what comes back is a probability distribution rather than prose. It is
the fast, cheap complement to a chat model - routing, triage, gating, scoring and other "which one
of these?" decisions.

`cecli` speaks three wire dialects and selects one with the `api` config key:

| `api` | Dialect | Endpoint | Request evidence | Yes/no type |
|-------|---------|----------|------------------|-------------|
| `system_one` (default) | TypeSafe Jev | `POST {api_base}/v1/systemone` | `state` plus a `questions` map | `noul` |
| `openai` | OpenAI Decisions | `POST {api_base}/v1/decisions` | `input` plus a `questions` array | `predicate` |
| `gemini` | Gemini Decisions | `POST {api_base}/v1beta/decisions` | `input` plus a `questions` map | `noul` |

The Python API always uses `predicate` for the yes/no question type; the `noul` spelling only
appears on the System One and Gemini wires.

## Configuration

The endpoint is described with the same keys as a [model provider](model-providers.md), so
`decisions` reads like a slimmed-down `model-providers` entry:

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `api` | No | `system_one` | Wire dialect: `system_one`, `openai` or `gemini` (aliases: `jev`, `typesafe`, `decisions`, `openai-decisions`, `google`, `gemini-decisions`). |
| `api_base` | No | `http://127.0.0.1:8000` (`system_one`), `https://api.openai.com` (`openai`) or `https://generativelanguage.googleapis.com` (`gemini`) | Base URL of the endpoint. A trailing `v1`/`v1beta` is accepted; the dialect's path is appended as needed. |
| `api_key_env` | No | `["DECISIONS_API_KEY", "SYSTEM_ONE_API_KEY"]` (`system_one`), `["DECISIONS_API_KEY", "OPENAI_API_KEY"]` (`openai`) or `["DECISIONS_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"]` (`gemini`) | Environment variable names to probe, in order, for the API key. The first non-empty one wins. |
| `model_name` | No | `von-latest` (`system_one`), `gpt-6-luna` (`openai`) or `gemini-decision-1` (`gemini`) | Model name sent in every request body. |
| `extra_headers` | No | `{}` | Additional request headers, e.g. per-tenant routing or tracing headers. |
| `timeout` | No | `30` | Request timeout in seconds. |
| `max_retries` | No | `2` | Retries for `429`/`529` responses, with exponential backoff. |
| `supports_images` | No | `true` | Whether state and questions may contain images. Set `false` to reject image inputs with a clear error (aliases: `supports_vision`, `images`, `vision`). |

A System One endpoint in `~/.cecli/conf.yml` or `.cecli.conf.yml`:

```yaml
decisions:
  api: system_one
  api_base: "http://127.0.0.1:8000"
  api_key_env:
    - "SYSTEM_ONE_API_KEY"
  model_name: "von-1.3.0"
  extra_headers:
    x-tenant: "acme"
```

The same config against the OpenAI Decisions schema, directly or through a gateway such as
LiteLLM, OpenRouter or decisions-api.dev:

```yaml
decisions:
  api: openai
  api_base: "https://api.openai.com"
  api_key_env:
    - "OPENAI_API_KEY"
  model_name: "gpt-6-luna"
```

Or against Gemini Decisions:

```yaml
decisions:
  api: gemini
  api_base: "https://generativelanguage.googleapis.com"
  api_key_env:
    - "GEMINI_API_KEY"
  model_name: "gemini-decision-1"
```

Gemini authenticates with `x-goog-api-key`; System One and OpenAI use
`Authorization: Bearer <key>`. The adapter selects the right header automatically.

Or on the command line as a JSON/YAML string:

```bash
cecli --decisions '{"api": "gemini", "model_name": "gemini-decision-1"}'
```

CLI values are deep-merged over the config file, so a `--decisions` flag overrides individual keys
without discarding the rest of the file's settings. The older `--system-one` flag is accepted as an
alias for `--decisions`.

## Environment variables

With no configuration at all, only these variables are consulted. Nothing is probed for third-party
vendors: naming another environment variable or a remote endpoint is always an explicit
configuration choice, made with `api`, `api_base` and `api_key_env` above.

| Variable | Effect |
|----------|--------|
| `DECISIONS_API` | Selects the dialect (`system_one`, `openai` or `gemini`). |
| `DECISIONS_API_BASE` | Overrides the default `api_base` for any dialect. |
| `DECISIONS_API_KEY` | Supplies the API key for any dialect. |
| `DECISIONS_MODEL` | Overrides the default `model_name` for any dialect. |
| `SYSTEM_ONE_API_BASE` | System One fallback for `api_base`. |
| `SYSTEM_ONE_API_KEY` | System One fallback for the API key. |
| `SYSTEM_ONE_MODEL` | System One fallback for `model_name`. |
| `OPENAI_BASE_URL` / `OPENAI_API_BASE` | OpenAI fallback for `api_base` when `api: openai`. |
| `OPENAI_API_KEY` | OpenAI fallback for the API key when `api: openai`. |
| `OPENAI_MODEL` | OpenAI fallback for `model_name` when `api: openai`. |
| `GEMINI_API_BASE` / `GOOGLE_GENAI_API_BASE` | Gemini fallback for `api_base` when `api: gemini`. |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | Gemini fallback for the API key when `api: gemini`. |
| `GEMINI_MODEL` | Gemini fallback for `model_name` when `api: gemini`. |

Configuration (CLI or config file) always wins over the environment for the keys it sets.

## Question types

Every request carries shared evidence and typed questions. The front-facing question types are:

| Type | Question | Answer |
|------|----------|--------|
| `predicate` | A yes/no question, optionally with `true`/`false` criteria. | `predicate` (probability of yes), `confidence`, `yes`. |
| `choice` | What to decide, plus a `criteria` map of option to description. | `choice`, `probabilities`, `confidence`. |
| `score` | What to rate, plus an ordered `criteria` list of levels. | `score`, `legend`, `probabilities`, `confidence`. |

`instructions` and criteria values may be strings, objects or arrays, so a long question can carry
its own reference data and point at it by name in backticks. The selected adapter maps these to its
wire format automatically:

| Front-facing | System One request | OpenAI Decisions request | Gemini Decisions request |
|--------------|--------------------|--------------------------|--------------------------|
| `predicate` | `type: noul` | `type: predicate` | `type: noul` |
| predicate criteria | `criteria: {true, false}` | folded into `instructions` | `criteria: {true_description, false_description}` |
| `choice` + `criteria` map | `criteria: {option: description}` | `choices: [{value, description}]` | `criteria: {option: description}` |
| `score` + `criteria` list | `criteria: [level, ...]` | `levels: [{label}, ...]` | `criteria: [level, ...]` |

## Image inputs

The decision adapters accept cecli's canonical media parts, for example
`{"type": "image_url", "image_url": {"url": "data:image/png;base64,...", "detail": "high"}}`,
and chat message lists that contain them. Each dialect receives its own image wire format:

| Dialect | Image wire format |
|---------|-------------------|
| System One | Base64 PNG/JPEG images are stored in a top-level `assets` map and replaced by UUID reference strings; `TypeSafe-Danger-Zone-Images: true` is sent automatically when assets are present. |
| OpenAI Decisions | `{"type": "input_image", "image_url": "<data:|https:// URL>", "detail": ...}` parts inside messages or question instructions. |
| Gemini Decisions | `{"type": "image", "mime_type": ..., "data": ...}` or `{"type": "image", "uri": ..., "mime_type": ...}` blocks, with message roles flattened into text prefixes. |

Images are not accepted everywhere: Gemini Decisions questions are text-only (pass images in
`state`), and OpenAI/Gemini reject images nested inside structured JSON state. When `supports_images`
is `false`, any image input raises `ValueError`. Images a dialect cannot send - for example remote
URLs or non-PNG/JPEG data with System One - fall back to a short text placeholder.

System One rejects base64 images unless both width and height are between 280 and 1568 pixels;
resize images outside that range before sending.

### Gemini input

Gemini accepts `string | Content | Content[]` in its `input` field. The adapter passes strings and
content blocks through unchanged, translates canonical media parts and chat messages, and serializes
any other structured state (without images) to JSON text, the documented way to send plain data.
Content blocks use Gemini's schema, for example:

```python
response = await decisions.evaluate(
    state=[
        {"type": "text", "text": "Order 8821: headphones, $240, Gold tier."},
        {"type": "image", "uri": "https://example.test/photo.jpg", "mime_type": "image/jpeg"},
    ],
    questions={"is_damaged": decisions.predicate("Did the item arrive damaged?")},
)
```

## Using it from Python

The module mirrors the shape of the decision-model SDKs: one call per decision.

```python
import asyncio
from cecli.helpers import decisions

async def triage(message):
    owner = await decisions.decide(
        state=message,
        choices={"billing": "Payments, refunds", "technical": "Bugs, outages"},
        instructions="Which team should handle this?",
    )
    urgent = await decisions.judge(
        state=message,
        instructions="Does this need immediate attention?",
        criteria={"true": "Explicitly time-sensitive", "false": "No urgency"},
    )
    mood = await decisions.rate(
        state=message,
        levels=["Calm", "Frustrated", "Very angry"],
        instructions="How frustrated is the customer?",
    )

    return owner.choice, urgent.probability, urgent.confidence, mood.score
```

| Call | Returns |
|------|---------|
| `decide(state, choices, instructions)` | `ChoiceAnswer` - `.choice`, `.probabilities`, `.confidence` |
| `judge(state, instructions, criteria=None)` | `PredicateAnswer` - `.probability`, `.confidence`, `.yes` |
| `rate(state, levels, instructions)` | `ScoreAnswer` - `.score`, `.levels`, `.legend`, `.confidence` |
| `ask(state, questions)` / `evaluate(...)` | `DecisionsResponse` - `.answers`, `.model`, `.usage`, indexable by question id |

Several questions over one state cost one request, built with the question helpers:

```python
response = await decisions.evaluate(
    state={"ticket": "INC-4091", "message": "Gateway timeouts on authorizations."},
    questions={
        "intent": decisions.choice(
            "Nature of the ticket?", {"payment_failure": "Charges fail", "access_issue": "Login fails"}
        ),
        "is_urgent": decisions.predicate("Needs immediate SLA intervention?"),
        "severity": decisions.score("Rate severity.", ["Low", "Medium", "High", "Critical"]),
    },
)

response["intent"].choice     # 'payment_failure'
response["is_urgent"].probability
response["severity"].score
response.to_dict()            # plain nested dicts
```

Anything other than `2xx` raises `decisions.DecisionsError` (with `.status_code` when the request
itself succeeded); `429` and `529` are retried first, per `max_retries`.

## Adapters

`cecli.helpers.decisions.adapters` owns the per-dialect request building and response
normalization. Each adapter exposes:

- `endpoint_path`, `default_api_base`, `default_model_name`, `default_api_key_env`
- `build_headers(api_key, extra_headers, payload=None)`
- `build_payload(state, questions, model, supports_images=True)`
- `parse_response(payload)`

```python
from cecli.helpers.decisions.adapters import (
    GeminiAdapter,
    OpenAIAdapter,
    SystemOneAdapter,
    detect_adapter,
    get_adapter,
)

adapter = get_adapter("gemini")       # GeminiAdapter()
payload = adapter.build_payload(state, questions, "gemini-decision-1")
response = adapter.parse_response(body)
```

| Adapter | `api` | Notable wire differences |
|---------|-------|--------------------------|
| `SystemOneAdapter` | `system_one` | `state` + `questions` map; `noul`; bearer auth. |
| `OpenAIAdapter` | `openai` | `input` + `questions` array; `predicate`; choices/levels as entry lists; bearer auth. |
| `GeminiAdapter` | `gemini` | `input` + `questions` map; `noul`; `true_description`/`false_description`; `x-goog-api-key` auth. |

`detect_adapter(payload)` infers the dialect from a response (answers array for OpenAI, Gemini
usage fields for Gemini, map answers otherwise). `cecli.helpers.decisions.integrations` holds the
shorthand vocabulary on top of the typed calls - `evaluate(state, questions=…, decide=…, judge=…,
rate=…)` and its `build_questions()` translator - so cecli's own subsystems stay one-liners.

## Hook helper

Python hooks get the same decisions through
[`HookHelpers.decisions()`](hooks.md#decisionscoder-statenone-questionsnone-decidenone-judgenone-ratenone-modelnone-last_n20),
which returns plain dicts and defaults its state to the recent conversation:

```python
from cecli.hooks import BaseHook, HookHelpers
from cecli.hooks.types import HookType

class TriageHook(BaseHook):
    type = HookType.POST_TOOL

    async def execute(self, coder, metadata):
        verdict = await HookHelpers.decisions(
            coder,
            state=metadata["output"],
            judge="Does this output contain a secret or credential?",
        )

        if verdict["answers"]["judgment"]["predicate"] > 0.8:
            print("Redact before continuing")

        return True
```

## Notes

- **Describe the options.** A `judge` call without `criteria` is the weakest path; either say what
  yes and no mean, or phrase the decision as a described `choice`.
- **Act on confidence, not just the answer.** `confidence` is derived from the distribution, so a
  high-confidence `choice` can be acted on automatically while a low-confidence one should be
  escalated to a model or to the user.
- **Keep states small.** Long states are truncated by most servers; pass the record or the message
  that matters rather than the whole transcript.
- **Gemini details.** Yes/no probabilities stay between `0.01` and `0.99`, and choice option keys are
  sorted alphabetically before scoring, so name a catch-all `other` rather than
  `none_of_the_above`.

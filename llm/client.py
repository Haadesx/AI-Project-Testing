"""Provider-agnostic LLM client for the agent graph (BUILD_SPEC.md §3).

The graph needs one thing from a model: a **single-turn structured completion that
obeys a schema**. §3.4's Reader returns `{claim, anchor}[]` and never prose; §3.7's
CitationVerifier returns `{supported, reason}`. Everything else — streaming, tool
loops, multi-turn state — is out of scope here by design.

That narrow contract is what makes the provider a config value rather than a
rewrite, the same way `Retriever` (§3.3) keeps the retrieval choice falsifiable.
Swapping Anthropic for an OpenAI-compatible endpoint (DeepSeek, OpenRouter, a local
server) is a constructor change, not a refactor.

Deliberately NOT built on an agent framework. An agent harness owns its own loop,
system prompt, and stop conditions — fighting it for one clean JSON object is how
you end up with silently unparseable output and, via the anchor-or-drop rule,
answers that come back empty rather than visibly broken.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class StructuredOutputError(RuntimeError):
    """Model output could not be coerced to the requested schema.

    Raised rather than returning None so a malformed Reader response is loud.
    A silent empty list here is indistinguishable from "this page supports no
    claims", which is a legitimate and expected Reader result (§3.4).
    """

    def __init__(self, message: str, raw: str = "", attempts: int = 0) -> None:
        super().__init__(message)
        self.raw = raw
        self.attempts = attempts


@dataclass(frozen=True)
class ModelSpec:
    """Identifies a model and records what we can actually pin.

    `provenance` exists because pin quality is not uniform across providers
    (§4.4). A dated or dateless first-party ID maps to a fixed snapshot. An
    aggregator slug may route across backends and quantizations, so the ID is a
    weaker guarantee. Recording which kind you have is what lets an eval run
    state honestly how reproducible it is.
    """

    model_id: str
    provider: str
    created_at: str | None = None      # from the provider's models endpoint, if any
    pin_quality: str = "unknown"       # "snapshot" | "routed" | "unknown"
    notes: str = ""

    def as_provenance(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "provider": self.provider,
            "created_at": self.created_at,
            "pin_quality": self.pin_quality,
        }


@runtime_checkable
class LLMClient(Protocol):
    """One method. Anything more is scope the graph does not need."""

    spec: ModelSpec

    def complete_structured(
        self,
        *,
        system: str,
        user: str,
        schema: dict[str, Any],
        max_tokens: int = 4096,
    ) -> dict[str, Any]:
        """Return a dict validated against `schema`, or raise StructuredOutputError."""
        ...


# --------------------------------------------------------------------------- #
# Output coercion
#
# Providers differ in how reliably they emit bare JSON. Weaker models wrap it in
# prose or fences. Rather than assume native schema enforcement — which not every
# endpoint has — coerce defensively and let the caller retry once.
# --------------------------------------------------------------------------- #

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model response."""
    text = text.strip()
    if not text:
        raise StructuredOutputError("empty response", raw=text)

    for candidate in _candidates(text):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            # A Reader that returns a bare array is answering correctly in the
            # wrong envelope. Accept it rather than discarding real claims.
            return {"items": parsed}

    raise StructuredOutputError("no JSON object found in response", raw=text)


def _candidates(text: str):
    """Yield progressively more permissive slices of the response."""
    yield text
    for m in _FENCE.finditer(text):
        yield m.group(1).strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            yield text[start : end + 1]


def validate(obj: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Check required top-level keys and types.

    Intentionally shallow. Full JSON Schema validation belongs in the eval
    harness, not on the hot path — the goal here is to fail fast and loudly on
    the shapes the graph actually branches on.
    """
    required = schema.get("required", [])
    missing = [k for k in required if k not in obj]
    if missing:
        raise StructuredOutputError(f"missing required keys: {missing}", raw=json.dumps(obj))

    props = schema.get("properties", {})
    type_map = {
        "string": str, "integer": int, "number": (int, float),
        "boolean": bool, "array": list, "object": dict,
    }
    for key, rule in props.items():
        if key not in obj or obj[key] is None:
            continue
        expected = type_map.get(rule.get("type", ""))
        if expected and not isinstance(obj[key], expected):
            raise StructuredOutputError(
                f"key {key!r} expected {rule['type']}, got {type(obj[key]).__name__}",
                raw=json.dumps(obj),
            )
    return obj


def schema_instruction(schema: dict[str, Any]) -> str:
    """Append the contract to the system prompt.

    Belt and braces for endpoints without native schema enforcement — and
    harmless for those that have it.
    """
    return (
        "\n\nRespond with a single JSON object and nothing else. No prose, no "
        "explanation, no code fences. It must match this schema:\n"
        f"{json.dumps(schema, indent=2)}"
    )


# --------------------------------------------------------------------------- #
# Adapters
# --------------------------------------------------------------------------- #


@dataclass
class AnthropicClient:
    """First-party Anthropic. Model ID is the pin — there is no revision field (§4.4)."""

    model_id: str = "claude-opus-5"
    api_key: str | None = None
    spec: ModelSpec = field(init=False)

    def __post_init__(self) -> None:
        self.api_key = self.api_key or os.environ.get("ANTHROPIC_API_KEY")
        self.spec = ModelSpec(
            model_id=self.model_id,
            provider="anthropic",
            pin_quality="snapshot",
            notes="Dateless ID maps to a fixed snapshot; weights are not updated in place.",
        )

    def complete_structured(
        self, *, system: str, user: str, schema: dict[str, Any], max_tokens: int = 4096
    ) -> dict[str, Any]:
        import anthropic  # imported lazily so the module loads without the SDK

        client = anthropic.Anthropic(api_key=self.api_key)
        last: Exception | None = None
        for attempt in (1, 2):
            # NOTE: no temperature — rejected on this model generation.
            resp = client.messages.create(
                model=self.model_id,
                max_tokens=max_tokens,
                system=system + schema_instruction(schema),
                messages=[{"role": "user", "content": user}],
            )
            text = "".join(b.text for b in resp.content if b.type == "text")
            try:
                return validate(extract_json(text), schema)
            except StructuredOutputError as e:
                last, user = e, _retry_prompt(user, e)
        raise StructuredOutputError(
            f"schema not satisfied after 2 attempts: {last}",
            raw=getattr(last, "raw", ""), attempts=2,
        )


@dataclass
class OpenAICompatClient:
    """Any OpenAI-compatible endpoint — DeepSeek, OpenRouter, vLLM, Ollama.

    `pin_quality` defaults to "routed" for aggregators: the same slug can be served
    by different backends at different quantizations, so the ID is a weaker pin than
    a first-party snapshot. That is not disqualifying — it is why §4.4's canary gate
    exists — but an eval run should report it rather than imply a pin it doesn't have.
    """

    model_id: str
    base_url: str
    api_key: str | None = None
    provider: str = "openai-compatible"
    pin_quality: str = "routed"
    extra_body: dict[str, Any] = field(default_factory=dict)
    spec: ModelSpec = field(init=False)

    def __post_init__(self) -> None:
        self.api_key = self.api_key or os.environ.get("LLM_API_KEY")
        self.spec = ModelSpec(
            model_id=self.model_id,
            provider=self.provider,
            pin_quality=self.pin_quality,
            notes=(
                "Aggregator slug: backend and quantization may vary between calls. "
                "Pin the provider and disable fallbacks for a stronger guarantee."
                if self.pin_quality == "routed" else ""
            ),
        )

    def complete_structured(
        self, *, system: str, user: str, schema: dict[str, Any], max_tokens: int = 4096
    ) -> dict[str, Any]:
        from openai import OpenAI  # imported lazily

        client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        last: Exception | None = None
        for attempt in (1, 2):
            resp = client.chat.completions.create(
                model=self.model_id,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system + schema_instruction(schema)},
                    {"role": "user", "content": user},
                ],
                response_format={"type": "json_object"},
                **self.extra_body,
            )
            text = resp.choices[0].message.content or ""
            try:
                return validate(extract_json(text), schema)
            except StructuredOutputError as e:
                last, user = e, _retry_prompt(user, e)
        raise StructuredOutputError(
            f"schema not satisfied after 2 attempts: {last}",
            raw=getattr(last, "raw", ""), attempts=2,
        )


def _retry_prompt(original: str, err: StructuredOutputError) -> str:
    """One corrective retry. Beyond that the model isn't going to hold the contract."""
    return (
        f"{original}\n\nYour previous response could not be parsed: {err}\n"
        "Return only the JSON object, with no surrounding text."
    )


# --------------------------------------------------------------------------- #


def from_env() -> LLMClient:
    """Build a client from LLM_PROVIDER / LLM_MODEL / LLM_BASE_URL.

    Keeps provider choice out of the graph code entirely.

        LLM_PROVIDER=anthropic  LLM_MODEL=claude-opus-5
        LLM_PROVIDER=openai     LLM_MODEL=deepseek-chat  LLM_BASE_URL=https://api.deepseek.com
    """
    provider = os.environ.get("LLM_PROVIDER", "anthropic").lower()
    model = os.environ.get("LLM_MODEL")

    if provider == "anthropic":
        return AnthropicClient(model_id=model or "claude-opus-5")

    base_url = os.environ.get("LLM_BASE_URL")
    if not (model and base_url):
        raise ValueError(
            f"provider {provider!r} requires LLM_MODEL and LLM_BASE_URL to be set"
        )
    return OpenAICompatClient(
        model_id=model,
        base_url=base_url,
        provider=provider,
        pin_quality=os.environ.get("LLM_PIN_QUALITY", "routed"),
    )

# =============================================================================
# PH Agent Hub — Structured child output contract (Issue #759)
# =============================================================================
# A delegated child answers in free text by default.  A persona may instead
# declare ``output_schema`` (a JSON Schema object): the child then has to
# deliver its answer through a single-call ``structured_output`` tool, and the
# parent receives the JSON object rather than prose.
#
# Pure module: no ``agent_framework`` import and no dependency on an external
# schema library (``jsonschema`` is not a declared dependency of this app), so
# the validation rules below are deliberately a small, documented subset of
# JSON Schema: ``type``, ``required``, ``properties``, ``additionalProperties``,
# ``items`` and ``enum``.
# =============================================================================

from __future__ import annotations

import json
from typing import Any

#: Name of the tool a schema'd child must call for its answer.
STRUCTURED_OUTPUT_TOOL_NAME = "structured_output"

#: Child providers that can enforce a structured answer (Issue #760 adds the
#: external ones; the hub's own in-process MAF child always can).
STRUCTURED_OUTPUT_CAPABLE_PROVIDERS = frozenset({"hub"})

#: Named problems of a structured answer, also the ``reason`` suffix of the
#: failure payload the parent model receives.
PROBLEM_MISSING = "missing"
PROBLEM_INVALID = "invalid"


def provider_supports_structured_output(provider: Any) -> bool:
    """Whether *provider* can enforce a structured child answer.

    An empty/absent provider means the hub's own in-process child.  Since
    Issue #760 the answer comes from the provider registry (each provider
    advertises ``capabilities.output_schema``) so a new provider cannot claim
    a capability the hub has no way to check.
    """
    from .subagent_providers import capabilities_for, normalise_provider

    caps = capabilities_for(normalise_provider(provider))
    return bool(caps is not None and caps.output_schema)


def schema_problems(schema: Any) -> str | None:
    """Return why *schema* is not an acceptable ``output_schema``, or ``None``.

    A persona's schema must describe a JSON **object** (the tool's arguments
    are an object) with at least one declared property — an empty schema would
    make ``structured_output`` a no-argument tool and the contract meaningless.
    """
    if not isinstance(schema, dict):
        return "must be a JSON Schema object"
    if schema.get("type") != "object":
        return 'must declare "type": "object"'
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return 'must declare a non-empty "properties" object'
    try:
        json.dumps(schema)
    except (TypeError, ValueError):
        return "must be JSON-serialisable"
    return None


def output_schema_for(config: Any) -> dict | None:
    """Return the persona's usable ``output_schema``, or ``None``.

    An absent, malformed or unusable schema is ignored here: the admin
    validation in ``tool_service`` rejects those before a persona is saved, and
    a run must never fail because of a hand-edited row.
    """
    if not isinstance(config, dict):
        return None
    raw = config.get("output_schema")
    if raw is None or schema_problems(raw) is not None:
        return None
    return raw


_TYPE_CHECKS = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "number": lambda value: isinstance(value, (int, float))
    and not isinstance(value, bool),
    "integer": lambda value: isinstance(value, int)
    and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
}


def validate_instance(value: Any, schema: Any, path: str = "$") -> list[str]:
    """Validate *value* against the supported subset of *schema*.

    Returns a list of human-readable problems (empty when the value is valid).
    """
    if not isinstance(schema, dict):
        return []
    errors: list[str] = []

    expected = schema.get("type")
    if isinstance(expected, str) and expected in _TYPE_CHECKS:
        if not _TYPE_CHECKS[expected](value):
            return [f"{path}: expected {expected}"]
    elif isinstance(expected, list):
        if not any(
            isinstance(t, str) and t in _TYPE_CHECKS and _TYPE_CHECKS[t](value)
            for t in expected
        ):
            return [f"{path}: expected one of {expected}"]

    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        errors.append(f"{path}: not one of the allowed values")

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if isinstance(name, str) and name not in value:
                    errors.append(f"{path}.{name}: required")
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for name, sub_schema in properties.items():
                if name in value:
                    errors.extend(
                        validate_instance(value[name], sub_schema, f"{path}.{name}")
                    )
            if schema.get("additionalProperties") is False:
                extra = sorted(set(value) - set(properties))
                if extra:
                    errors.append(
                        f"{path}: unexpected key(s) {', '.join(extra)}"
                    )

    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            errors.extend(
                validate_instance(item, schema["items"], f"{path}[{index}]")
            )

    return errors


def answer_state(values: list, schema: dict) -> tuple[str | None, Any]:
    """Classify what the child delivered: ``(None, value)`` or ``(problem, None)``.

    ``problem`` is ``"missing"`` when the child never called the tool,
    ``"invalid"`` when the first captured value does not satisfy the schema.
    Only the first call counts (single-call guard).
    """
    if not values:
        return PROBLEM_MISSING, None
    value = values[0]
    if not isinstance(value, dict):
        return PROBLEM_INVALID, None
    if validate_instance(value, schema):
        return PROBLEM_INVALID, None
    return None, value


def structured_output_prompt_section(
    schema: dict, *, tool_name: str = STRUCTURED_OUTPUT_TOOL_NAME
) -> str:
    """The child system-prompt section that states the answer contract.

    The equivalent of dsh's ordering prompt: the child is told that plain text
    is not an answer and that exactly one call of *tool_name* carries it.
    """
    return (
        "## Structured answer required\n"
        f"You must deliver your answer by calling the `{tool_name}` tool "
        "exactly once, with one JSON object that satisfies this JSON Schema:\n\n"
        "```json\n"
        + json.dumps(schema, indent=2, ensure_ascii=False)
        + "\n```\n\n"
        "The object you pass to that tool is the answer the caller receives; "
        "plain text is not an accepted answer. Do not call the tool twice."
    )


def retry_prompt(schema: dict, problem: str) -> str:
    """The corrective message sent once when the contract was not satisfied."""
    detail = {
        PROBLEM_MISSING: (
            "your previous reply did not call the `structured_output` tool"
        ),
        PROBLEM_INVALID: (
            "the object you passed to `structured_output` did not satisfy the "
            "schema"
        ),
    }.get(problem, "your previous answer was not a valid structured answer")
    return (
        "You must call the `structured_output` tool now with a JSON object "
        f"that matches the schema ({detail}). Answer only through that tool.\n\n"
        "```json\n" + json.dumps(schema, ensure_ascii=False) + "\n```"
    )

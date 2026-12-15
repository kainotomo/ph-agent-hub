# =============================================================================
# PH Agent Hub — Credential-Bearing Tool Types
# =============================================================================
# Single owner of the "which tool types carry per-user credentials" sets
# (Issue #723).  The agent runner (auto-enable, auto-select retention,
# credential loading) and the session service (per-session account pinning)
# import these; no module keeps its own list literal, so a new
# credential-bearing type is added in exactly one place.
# =============================================================================

#: Tool types whose factory accepts ``user_credentials`` and whose rows may
#: therefore read ``user_tool_credentials`` (Issue #312).  Kept equal to the
#: ``user_credentials=`` dispatch in ``runner._build_tool_callables`` and to the
#: factories' signatures — enforced by ``tests/test_credential_tool_types.py``.
CREDENTIAL_TOOL_TYPES: frozenset[str] = frozenset(
    {"email", "calendar", "tasks", "erpnext", "github"}
)

#: Tool types whose sessions may pin one connected account in the tool drawer
#: (Issue #687) — always a subset of :data:`CREDENTIAL_TOOL_TYPES`.
#: Mirrored by ``ACCOUNT_TOOL_TYPES`` in
#: ``frontend/src/features/chat/components/SessionToolActivation.tsx``.
#: Declared as an ordered tuple so the validation message reads naturally.
_PERSONAL_ACCOUNT_TOOL_ORDER: tuple[str, ...] = (
    "email", "calendar", "tasks", "github",
)
PERSONAL_ACCOUNT_TOOL_TYPES: frozenset[str] = frozenset(
    _PERSONAL_ACCOUNT_TOOL_ORDER
)


def personal_account_tool_names() -> str:
    """Return the pinnable tool types for a human-readable message.

    Derived from :data:`PERSONAL_ACCOUNT_TOOL_TYPES`, so an error message
    can never list a stale set: ``"email, calendar, tasks and github"``.
    """
    names = [
        name for name in _PERSONAL_ACCOUNT_TOOL_ORDER
        if name in PERSONAL_ACCOUNT_TOOL_TYPES
    ]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + f" and {names[-1]}"

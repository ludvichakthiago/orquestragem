"""Pure P0.1 transition rules; not a scheduler or a persistent CAS implementation.

These checks establish legal edges only. Operational admission, acceptance,
claims and transaction boundaries must be enforced by the future state engine.
"""
try:
    from .contracts import ContractError, validate
except ImportError:
    from contracts import ContractError, validate


TASK_EDGES = {
    "draft": {"ready"},
    "ready": {"running", "blocked", "failed", "cancelled"},
    "running": {"validating", "blocked", "failed", "cancelled"},
    "validating": {"completed", "ready", "blocked", "failed", "cancelled"},
    "blocked": {"ready", "validating"},
    "completed": set(), "failed": set(), "cancelled": set(),
}
ATTEMPT_EDGES = {
    "prepared": {"dispatched", "failed", "cancelled"},
    "dispatched": {"running", "unknown", "failed", "cancelled"},
    "running": {"reported", "unknown", "failed", "cancelled"},
    "reported": {"validated", "failed", "cancelled"},
    "unknown": {"running", "reported", "failed", "cancelled"},
    "validated": set(), "failed": set(), "cancelled": set(),
}


def validate_transition(kind, current, target, *, expected_revision,
                        reason=None, reconciliation=None):
    """Reject invalid edges without modifying input or claiming completion.

Revision checking here is preflight only; callers must repeat it inside their
storage transaction. Unknown requires reconciliation, never timeout inference.
Terminal reopens are intentionally unsupported pending an audited command.
"""
    if kind not in ("Task", "Attempt"):
        raise ContractError("only Task and Attempt have mutable states")
    validate(kind, current)
    if type(expected_revision) is not int or expected_revision < 1:
        raise ContractError("expected_revision must be a positive integer")
    if current["revision"] != expected_revision:
        raise ContractError("revision conflict")
    edges = TASK_EDGES if kind == "Task" else ATTEMPT_EDGES
    if not isinstance(target, str) or target not in edges[current["state"]]:
        raise ContractError("invalid state transition")
    if target in {"blocked", "failed", "cancelled"}:
        if not isinstance(reason, str) or not reason.strip():
            raise ContractError("transition requires a reason")
    if kind == "Attempt" and current["state"] == "unknown":
        if not isinstance(reconciliation, str) or not reconciliation.strip():
            raise ContractError("unknown attempt requires reconciliation evidence")
    if kind == "Task" and current["state"] == "blocked" and target == "validating":
        if not isinstance(reconciliation, str) or not reconciliation.strip():
            raise ContractError("interrupted task requires verified reconciliation evidence")
    return None

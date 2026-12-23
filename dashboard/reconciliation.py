"""Conservative, read-only-observation based task reconciliation.

The caller queries Orca. This module never contacts a provider, dispatches,
retries, resumes a monitor, or approves software delivery.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import uuid

try:
    from .contracts import ContractError
    from .contract_runtime import envelope
except ImportError:
    from contracts import ContractError
    from contract_runtime import envelope


OBSERVED_STATES = {"running", "done", "failed", "not_found", "unknown"}


def _result(decision, reason, attempt, task):
    return {"decision": decision, "reason": reason,
            "attempt_id": attempt["id"], "attempt_state": attempt["state"],
            "task_id": task["id"], "task_state": task["state"],
            "delivery_decision": task["delivery_decision"]}


def reconcile_attempt(store, attempt_id, observed, reply_text=None, *, conn=None):
    """Record only an exactly correlated completed Orca turn.

    ``observed`` must be exactly ``{state, session_id, prompt_digest,
    transcript_complete}`` from a read-only Orca transcript. The caller hashes
    the exact user entry in memory; plaintext is never passed or stored. The session
    must match the persisted provider reference. Other observations are
    reported without mutation so the caller can retain the task as blocked.
    """
    if type(observed) is not dict or set(observed) != {"state", "session_id", "prompt_digest", "transcript_complete"}:
        raise ContractError("observation schema invalid")
    state, session_id = observed["state"], observed["session_id"]
    prompt_digest, transcript_complete = observed["prompt_digest"], observed["transcript_complete"]
    if type(state) is not str or state not in OBSERVED_STATES:
        raise ContractError("observation state invalid")
    if session_id is not None and type(session_id) is not str:
        raise ContractError("observation session id invalid")
    if prompt_digest is not None and (type(prompt_digest) is not str or len(prompt_digest) != 64
                                      or any(ch not in "0123456789abcdef" for ch in prompt_digest)):
        raise ContractError("observation digest invalid")
    if type(transcript_complete) is not bool:
        raise ContractError("transcript_complete must be boolean")
    if reply_text is not None and type(reply_text) is not str:
        raise ContractError("reply text invalid")

    context = store.transaction() if conn is None else nullcontext(conn)
    with context as db:
        catalog = store.catalog(db)
        entry = catalog.get(attempt_id)
        if not entry or entry["kind"] != "Attempt":
            return {"decision":"refused", "reason":"attempt_not_found", "attempt_id":attempt_id}
        attempt = entry["data"]
        task_entry = catalog.get(attempt["task_id"])
        if not task_entry or task_entry["kind"] != "Task":
            return {"decision":"refused", "reason":"task_not_found", "attempt_id":attempt_id}
        task = task_entry["data"]

        if attempt["state"] == "reported" and task["state"] == "validating":
            return _result("unchanged", "already_reconciled", attempt, task)
        if attempt["state"] not in {"unknown", "dispatched", "running"}:
            return _result("unchanged", "attempt_not_interrupted", attempt, task)
        persisted_session = attempt.get("provider_refs", {}).get("orca_session_id")
        if not persisted_session or session_id != persisted_session:
            return _result("uncertain", "provider_session_mismatch_or_missing", attempt, task)
        if state != "done":
            return _result("uncertain", "provider_not_confirmed_done; no mutation", attempt, task)
        if not transcript_complete or prompt_digest is None:
            return _result("uncertain", "original_request_not_present_in_read_only_transcript", attempt, task)
        if prompt_digest != attempt["input_digest"].get("value"):
            return _result("uncertain", "request_digest_mismatch", attempt, task)
        if not isinstance(reply_text, str) or not reply_text.strip():
            return _result("uncertain", "verified_reply_missing", attempt, task)
        if task["state"] not in {"blocked", "running"}:
            return _result("uncertain", "task_not_interrupted_for_reconciliation", attempt, task)

        aid = uuid.UUID(attempt_id)
        artifact_id = str(uuid.uuid5(aid, "reconciled-provider-report"))
        evidence_id = str(uuid.uuid5(aid, "reconciled-provider-evidence"))
        existing_artifact = catalog.get(artifact_id)
        existing_evidence = catalog.get(evidence_id)
        report_digest = {"algorithm":"sha256",
                         "value":hashlib.sha256(reply_text.encode("utf-8")).hexdigest()}
        if existing_artifact or existing_evidence:
            if (not existing_artifact or not existing_evidence
                    or existing_artifact["data"].get("digest") != report_digest
                    or existing_evidence["data"].get("result") != "inconclusive"):
                raise ContractError("reconciliation identity conflict")
            return _result("unchanged", "reconciliation_artifacts_already_exist", attempt, task)

        now = datetime.now(timezone.utc).isoformat()
        artifact = dict(envelope(task["project_id"], artifact_id), task_id=task["id"],
            attempt_id=attempt_id, kind="provider_report",
            location=f"provider/{persisted_session}/reconciled-report",
            digest=report_digest, author_id=attempt["executor"]["agent"])
        store.insert("Artifact", artifact, conn=db)
        evidence = dict(envelope(task["project_id"], evidence_id), task_id=task["id"],
            attempt_id=attempt_id, artifact_refs=[{"id":artifact_id,"digest":report_digest}],
            criterion_ids=["report"], kind="provider_report",
            validator={"id":"read-only-orca-reconciliation", "version":"1"},
            result="inconclusive", checked_at=now, output_ref=artifact_id)
        store.insert("Evidence", evidence, conn=db)
        updated_attempt = store.transition("Attempt", attempt_id, "reported",
            expected_revision=attempt["revision"],
            reconciliation="Orca done, exact persisted session and input digest verified",
            conn=db)
        updated_task = store.reconcile_verified(task["id"], attempt_id,
            reason="Orca transcript matched persisted session and exact request digest; report remains inconclusive",
            conn=db)
        return _result("reported_inconclusive", "delivery remains pending",
                       updated_attempt, updated_task)

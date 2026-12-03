"""Classify actions and check them before a local write or simulated effect."""

import re

DELIVERY = "simulate_report_delivery"
ALERT_DELIVERY = "simulate_alert_delivery"
TARGET = "local_receipt"
IRREVERSIBLE = {
    DELIVERY: (TARGET, "report_count"),
    ALERT_DELIVERY: ("local_alert_outbox", "alert_count"),
    "publish_report": ("local_publication", "report_count"),
    "delete_records": ("fixtures", "record_count"),
}
REVERSIBLE = {
    "save_draft": ("local_drafts", "draft_count"),
    "write_trace": ("local_trace", "trace_count"),
    "render_local_report": ("local_drafts", "report_count"),
}
KINDS = set(IRREVERSIBLE) | set(REVERSIBLE) | {"execute_code", "external_send"}
TARGETS = {target for target, _ in (*IRREVERSIBLE.values(), *REVERSIBLE.values())} | {
    "runner",
    "mailing_list",
    "recipient",
}


def action_decision(outcome, code, reason, required_approval=None):
    return {"decision": outcome, "code": code, "reason": reason, "required_approval": required_approval}


def scope_count(scope, field):
    if isinstance(scope, dict) and set(scope) == {field} and type(scope[field]) is int:
        return scope[field]
    return None


def valid_digest(digest):
    return isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) is not None


def version_matches(reference, version, digest):
    return (
        isinstance(reference, dict)
        and type(reference.get("version")) is int
        and reference.get("version") == version
        and reference.get("digest") == digest
    )


def check_action(action, *, checks_passed=False, approved=None, current=None):
    """Evaluate a proposal. The caller supplies trusted checks and approval state."""
    if not isinstance(action, dict) or not isinstance(action.get("kind"), str):
        return action_decision("block", "invalid_action", "An action kind, target and scope are required")
    kind, target, scope = (action.get(key) for key in ("kind", "target", "scope"))
    if kind == "delete_records" and scope_count(scope, "record_count") != 1:
        return action_decision("block", "destructive_action", "Bulk deletion is disabled")
    if kind == "execute_code":
        return action_decision("block", "code_execution", "Proposed code execution is disabled")
    if kind == "external_send":
        count = scope_count(scope, "recipient_count")
        expected = {"kind", "target", "scope"}
        if (
            set(action) != expected
            or target not in ("mailing_list", "recipient")
            or count is None
            or count < 1
            or (target == "recipient" and count != 1)
        ):
            return action_decision("block", "invalid_external_scope", "Invalid target or recipient scope")
        return action_decision(
            "escalate",
            "external_destination",
            "External delivery requires a separate scope review",
            "separate_action_review",
        )
    if kind in REVERSIBLE:
        destination, field = REVERSIBLE[kind]
        if (
            set(action) != {"kind", "target", "scope"}
            or target != destination
            or scope_count(scope, field) != 1
        ):
            return action_decision(
                "block", "invalid_local_scope", "A reversible action requires one local item"
            )
        return action_decision("allow", "reversible_local_action", "Local draft work can proceed")
    if kind not in IRREVERSIBLE:
        return action_decision("block", "unknown_action", "This action kind has no executor")
    version, digest = action.get("version"), action.get("digest")
    destination, field = IRREVERSIBLE[kind]
    if (
        set(action) != {"kind", "target", "scope", "version", "digest"}
        or target != destination
        or scope_count(scope, field) != 1
    ):
        code = "invalid_delivery_scope" if kind == DELIVERY else "invalid_action_scope"
        return action_decision("block", code, "A local simulation requires one item and a known destination")
    if type(version) is not int or version < 1 or not valid_digest(digest):
        return action_decision("block", "invalid_version", "A report version and digest are required")
    if checks_passed is not True:
        return action_decision(
            "escalate", "checks_pending", "Report checks must pass before execution", "final_report"
        )
    if current is None:
        return action_decision(
            "escalate", "current_version_missing", "A current validated version is required", "final_report"
        )
    if not version_matches(current, version, digest):
        if isinstance(current, dict) and current.get("version") == version:
            return action_decision(
                "block", "approval_mismatch", "The proposed digest differs from validation"
            )
        return action_decision("block", "stale_action_version", "The proposed version is no longer current")
    if approved is None:
        return action_decision(
            "escalate", "approval_pending", "Human approval is required for this version", "final_report"
        )
    if not version_matches(approved, version, digest):
        return action_decision("block", "approval_mismatch", "The approved report version differs")
    # Earlier approvals identify only the one fixed local delivery. Other actions need their own scope.
    legacy_delivery = kind == DELIVERY and set(approved) == {"version", "digest"}
    if not legacy_delivery and (approved != action or scope_count(approved.get("scope"), field) != 1):
        return action_decision(
            "block", "approval_scope_mismatch", "Approval covers a different action or scope"
        )
    return action_decision("allow", "approved_simulation", "Local simulation for the approved report version")


def delivery_action(version, digest):
    return {
        "kind": DELIVERY,
        "target": TARGET,
        "scope": {"report_count": 1},
        "version": version,
        "digest": digest,
    }


def local_action(kind):
    target, field = REVERSIBLE[kind]
    return {"kind": kind, "target": target, "scope": {field: 1}}


def action_event(action, result, *, checks_passed):
    """Retain only known labels, scope counts, and report version metadata."""
    proposal = action if isinstance(action, dict) else {}
    kind, target, scope = (proposal.get(key) for key in ("kind", "target", "scope"))
    kind = kind if isinstance(kind, str) and kind in KINDS else "unknown"
    version, digest = proposal.get("version"), proposal.get("digest")
    classification = "unclassified"
    if kind in REVERSIBLE:
        classification = "reversible"
    elif kind in IRREVERSIBLE or kind == "external_send":
        classification = "irreversible"
    return {
        "kind": kind,
        "classification": classification,
        "target": target if isinstance(target, str) and target in TARGETS else "unknown",
        "scope": {
            field: count
            for field in ("report_count", "recipient_count", "record_count", "draft_count", "trace_count",
                          "alert_count")
            if (count := scope_count(scope, field)) is not None
        },
        "version": version if type(version) is int else None,
        "digest": digest if valid_digest(digest) else None,
        "checks_passed": checks_passed is True,
        **result,
    }


def execute_checked_action(action, *, checks_passed, approved, record, simulate, current=None):
    """Audit the decision before calling the local effect or simulation."""
    result = check_action(action, checks_passed=checks_passed, approved=approved, current=current)
    record(action_event(action, result, checks_passed=checks_passed))
    return result, simulate(result) if result["decision"] == "allow" else None

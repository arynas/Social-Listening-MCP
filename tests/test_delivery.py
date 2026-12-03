import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from slmcp.actions import delivery_action
from slmcp.delivery import EXTERNAL_CREDENTIALS, DeliveryConflict, DeliveryUnavailable, delivery_adapter

DIGEST = "a" * 64
APPROVAL = delivery_action(1, DIGEST)
CURRENT = {"version": 1, "digest": DIGEST}
NOW = datetime(2026, 12, 3, tzinfo=UTC)


@pytest.mark.parametrize("name", ("email", "slack", "whatsapp"))
def test_external_adapter_remains_disabled_with_or_without_credentials(name):
    required = EXTERNAL_CREDENTIALS[name]
    with pytest.raises(DeliveryUnavailable, match=f"{name} delivery adapter is disabled") as missing:
        delivery_adapter(name, env={})
    assert all(variable in str(missing.value) for variable in required)
    with pytest.raises(DeliveryUnavailable, match=f"{name} delivery adapter is disabled") as configured:
        delivery_adapter(name, env=dict.fromkeys(required, "private-test-value"))
    assert "private-test-value" not in str(configured.value)


def test_outbox_only_enqueues_an_approved_local_delivery(tmp_path):
    delivery = delivery_adapter()
    trace = []
    with closing(sqlite3.connect(tmp_path / "review.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        delivery.prepare(db)

        def dispatch(action, *, approval=APPROVAL, current=CURRENT, content="message"):
            return delivery.dispatch(db, "report", action, content=content, clock=lambda: NOW,
                                     checks_passed=True, approved=approval, current=current,
                                     record=trace.append)

        bulk = {"kind": "external_send", "target": "mailing_list", "scope": {"recipient_count": 2}}
        wrong_target = {**APPROVAL, "target": "recipient"}
        for action, approved, current, code in (
            (APPROVAL, None, CURRENT, "approval_pending"),
            (APPROVAL, APPROVAL, {**CURRENT, "version": 2}, "stale_action_version"),
            (bulk, APPROVAL, CURRENT, "external_destination"),
            (wrong_target, APPROVAL, CURRENT, "invalid_delivery_scope"),
        ):
            result, receipt = dispatch(action, approval=approved, current=current)
            assert result["code"] == trace[-1]["code"] == code and receipt is None
            assert db.execute("SELECT count(*) FROM outbox").fetchone() == (0,)

        _, receipt = dispatch(APPROVAL)
        assert trace[-1]["code"] == "approved_simulation"
        assert dispatch(APPROVAL)[1] == receipt
        with pytest.raises(DeliveryConflict, match="different approved message"):
            dispatch(APPROVAL, content="changed after approval")
        contents, encoded_receipt = db.execute("SELECT content,receipt FROM outbox").fetchone()
        assert receipt == json.loads(encoded_receipt) and contents == "message"


def test_existing_alert_outbox_can_be_opened_and_reused(tmp_path):
    delivery = delivery_adapter()
    original = {"mode": "simulation", "version": 1, "digest": DIGEST, "at": NOW.isoformat()}
    with closing(sqlite3.connect(tmp_path / "review.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE outbox (id TEXT PRIMARY KEY, version INTEGER, digest TEXT, receipt TEXT)")
        db.execute("INSERT INTO outbox VALUES (?,?,?,?)", ("old", 1, DIGEST, json.dumps(original)))
        delivery.prepare(db)
        delivery.prepare(db)
        assert delivery.receipt(db, "old", 1) == original
        _, receipt = delivery.dispatch(db, "old", APPROVAL, content="old message", clock=lambda: NOW,
                                       checks_passed=True, approved=APPROVAL, current=CURRENT,
                                       record=lambda _: None)
        assert receipt == original and db.execute("SELECT count(*) FROM outbox").fetchone() == (1,)

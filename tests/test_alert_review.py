import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from slmcp.alert_filter import stable_id
from slmcp.alert_review import AlertError, AlertReviews, choose_copy, create_app

KEY = "x" * 32


def checked(kind="volume", identity="fixture"):
    scope = {
        "source": "fixture",
        "profile": "pilot",
        "topic": "banjir",
        "kind": "news",
        "task": "daily",
        "start": "2026-09-12",
        "end": "2026-09-12",
    }
    health = kind == "data_missing"
    draft = {
        "scope": {**scope, "timezone": "Asia/Jakarta"},
        "kind": kind,
        "figures": {} if health else {"relevant_count": 12},
        "links": [],
        "warnings": [],
    }
    return {
        "candidate_id": stable_id(identity),
        "event_id": stable_id(identity),
        "scope": scope,
        "status": "pass",
        "issues": [],
        "approval_draft": draft,
        "draft_sha256": stable_id(draft),
        "coverage": "missing" if health else "complete",
        "data_through": "2026-09-11" if health else "2026-09-12",
    }


def proposal(view, operation, note=""):
    return {"version": view["version"], "digest": view["digest"], "operation": operation, "note": note}


def outbox(store):
    with closing(sqlite3.connect(store.path)) as db:
        return db.execute("SELECT id,version FROM outbox ORDER BY id").fetchall()


@pytest.mark.parametrize("kind", ["volume", "negative", "data_missing"])
def test_valid_alert_requires_approval_and_retry_creates_one_simulation(tmp_path, kind):
    store = AlertReviews(tmp_path / "state.sqlite3")
    trace = checked(kind)
    view = store.publish(trace, choose_copy(trace, chat=lambda _: '{"choice":1}'))
    assert view["state"] == "awaiting_approval" and view["receipt"] is None and outbox(store) == []
    assert ("Label sentimen" in view["text"]) == (kind == "negative")
    assert ("relevant count: 12" in view["text"]) == (kind != "data_missing")
    with ThreadPoolExecutor() as workers:
        results = list(workers.map(lambda _: store.decide(view["id"], proposal(view, "approve")), range(4)))
    assert all(result["receipt"] == results[0]["receipt"] for result in results)
    receipt = results[0]["receipt"]
    assert receipt["mode"] == "simulation" and outbox(store) == [(view["id"], 1)]
    assert receipt["target"] == "local_alert_outbox"
    assert receipt["content_sha256"] == hashlib.sha256(view["text"].encode()).hexdigest()
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT content FROM outbox").fetchone() == (view["text"],)
        actions = db.execute("SELECT detail FROM events WHERE event='action_checked'").fetchall()
    assert len(actions) == 1 and json.loads(actions[0][0])["decision"] == "allow"


def test_rejection_and_old_version_do_not_deliver(tmp_path):
    store = AlertReviews(tmp_path / "state.sqlite3")
    trace = checked()
    first = store.publish(trace, choose_copy(trace))
    store.decide(first["id"], proposal(first, "changes", "Ringkas wording."))
    current = store.publish(trace, choose_copy(trace, choice=1))
    assert current["version"] == 2 and current["digest"] != first["digest"]
    assert store.get(first["id"], 1)["state"] == "superseded"
    with pytest.raises(AlertError, match="version_mismatch"):
        store.decide(first["id"], proposal(first, "approve"))
    assert store.decide(current["id"], proposal(current, "reject"))["state"] == "rejected"
    with pytest.raises(AlertError, match="alert_closed"):
        store.decide(current["id"], proposal(current, "approve"))
    assert outbox(store) == []


def test_model_json_fence_and_scheduler_retry_preserve_the_review_version(tmp_path):
    store = AlertReviews(tmp_path / "state.sqlite3")
    trace = checked("negative")
    first = store.stage(trace, lambda _: '```json\n{"choice":1}\n```')
    assert first["summary"] == choose_copy(trace, choice=1)
    reply_with_reasoning = 'Thinking first.\n```json\n{"choice":1}\n```'
    assert choose_copy(trace, chat=lambda _: reply_with_reasoning) == first["summary"]
    with pytest.raises(AlertError, match="invalid_alert_copy"):
        choose_copy(trace, chat=lambda _: '{"choice":1,"text":"unsupported"}')
    with pytest.raises(AlertError, match="invalid_alert_copy"):
        choose_copy(trace, chat=lambda _: 'Comparing {"choice":0} with {"choice":1}')

    store.decide(first["id"], proposal(first, "changes", "Tinjau kalimat ringkas."))
    revised = store.publish(trace, choose_copy(trace, choice=0))

    def no_model_call(_):
        pytest.fail("Scheduler retry must reuse the checked alert")

    assert store.stage(trace, no_model_call) == revised
    assert revised["version"] == 2 and outbox(store) == []


def test_expired_candidate_and_invalid_evidence_are_held(tmp_path):
    now = datetime(2026, 12, 3, tzinfo=UTC)
    store = AlertReviews(tmp_path / "state.sqlite3", clock=lambda: now)
    trace = checked()
    with pytest.raises(AlertError, match="validation_required"):
        store.publish({**trace, "data_through": "2026-09-11"}, "unverified")
    with pytest.raises(AlertError, match="invalid_alert_copy"):
        store.publish(trace, "unverified")
    view = store.publish(trace, choose_copy(trace))
    now += timedelta(days=1)
    assert store.get(view["id"])["state"] == "expired"
    with pytest.raises(AlertError, match="alert_closed"):
        store.decide(view["id"], proposal(view, "approve"))
    assert outbox(store) == []


def test_review_api_shares_one_state_and_hides_it_without_reviewer_key(tmp_path):
    store = AlertReviews(tmp_path / "state.sqlite3")
    trace = checked()
    view = store.publish(trace, choose_copy(trace))
    assert store.publish(trace, choose_copy(trace)) == view
    path = f"/alerts/{view['id']}"
    headers = {"Authorization": f"Bearer {KEY}"}
    with TestClient(create_app(store, KEY)) as first, TestClient(create_app(store, KEY)) as second:
        assert first.get("/alerts").status_code == 403
        assert first.post(path, json=proposal(view, "approve")).status_code == 403
        assert first.get("/alerts", headers=headers).json()[0]["receipt"] is None
        result = second.post(path, headers=headers, json=proposal(view, "approve"))
        assert result.status_code == 200 and result.json()["receipt"] is not None
        assert first.get(path, headers=headers).json()["receipt"] == result.json()["receipt"]


def test_outbox_write_failure_rolls_back_approval_and_can_be_retried(tmp_path):
    store = AlertReviews(tmp_path / "review.sqlite3")
    trace = checked()
    view = store.publish(trace, choose_copy(trace))
    with store.transaction() as db:
        db.execute("""CREATE TRIGGER fail_outbox BEFORE INSERT ON outbox
                   BEGIN SELECT RAISE(ABORT, 'outbox write failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="outbox write failed"):
        store.decide(view["id"], proposal(view, "approve"))
    assert store.get(view["id"]) == view and outbox(store) == []
    with store.transaction() as db:
        assert db.execute("SELECT count(*) FROM events WHERE event='action_checked'").fetchone()[0] == 0
        db.execute("DROP TRIGGER fail_outbox")
    assert store.decide(view["id"], proposal(view, "approve"))["receipt"] is not None
    assert outbox(store) == [(view["id"], 1)]

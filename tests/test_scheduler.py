import fcntl
import hashlib
import json
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

import slmcp.scheduler as scheduler_module
from slmcp.adapters.memory import MemoryAdapter
from slmcp.config import ConfigError, load_config
from slmcp.final_review import PENDING, ReviewConflict, create_server
from slmcp.orchestrator import read_json
from slmcp.reviewer import report_summary
from slmcp.scheduler import (
    Job,
    Profile,
    Scheduler,
    daily_check,
    due_jobs,
    load_schedule,
    replay_chat,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples/scheduler"


def at(value):
    return datetime.fromisoformat(value)


@pytest.fixture
def plan(tmp_path):
    source = {
        "config": str(EXAMPLES / "riverwatch.yaml"),
        "credit_name": "Synthetic data",
        "credit_url": "https://example.org/",
    }
    profile = {
        "name": "demo",
        "source": "first",
        "topics": ["Krakatau", "jalur sepeda"],
        "report_topic": "krakatau",
        "kinds": ["social"],
        "daily_at": "07:00",
        "weekly_at": "08:00",
    }
    path = tmp_path / "schedule.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "sources": {"first": source, "second": dict(source)},
                "profiles": [profile, {**profile, "source": "second"}],
            }
        )
    )
    return path


def make_scheduler(path, root, rendered=None):
    def render(inputs, folder):
        if rendered is not None:
            rendered.append(inputs)
        (folder / "report.pptx").write_bytes(b"PK-fake-test-deck")
        (folder / "report.pdf").write_bytes(b"%PDF-fake-test-export")
        check = {"status": "pass", "expected": report_summary(inputs), "issues": []}
        (folder / "check_report.json").write_text(json.dumps(check))

    return Scheduler(root, *load_schedule(path), lambda _: render, replay_chat(EXAMPLES / "responses.json"))


def daily(source, topic, day):
    target = date.fromisoformat(day)
    return Job(source, "demo", topic, "social", "daily", target, target)


def test_wib_day_and_monday_schedule():
    profile = Profile("demo", "first", ("krakatau",), "krakatau", ("news",), time(7), time(8))
    profiles = (profile,)
    sunday = tuple(due_jobs(profiles, at("2026-09-13T16:59:59+00:00")))
    assert [(job.task, job.end.isoformat()) for job in sunday] == [("daily", "2026-09-12")]
    assert not tuple(due_jobs(profiles, at("2026-09-13T17:00:00+00:00")))
    monday = tuple(due_jobs(profiles, at("2026-09-14T00:00:00+00:00")))
    assert [(job.task, job.end.isoformat()) for job in monday] == [("daily", "2026-09-13")]
    daily_job, weekly = due_jobs(profiles, at("2026-09-14T08:00:00+07:00"))
    assert daily_job == monday[0]
    assert (weekly.task, weekly.start.isoformat(), weekly.end.isoformat()) == (
        "weekly",
        "2026-09-07",
        "2026-09-13",
    )


def test_config_rejects_unknown_source_and_bad_time(plan):
    raw = yaml.safe_load(plan.read_text())
    raw["profiles"][0]["source"] = "unknown"
    plan.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="known source"):
        load_schedule(plan)
    raw["profiles"][0].update(source="first", weekly_at="25:00")
    plan.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="weekly_at"):
        load_schedule(plan)


def test_repeated_ticks_keep_distinct_sources_and_one_pending_report(plan, tmp_path):
    root = tmp_path / "jobs-state"
    rendered = []
    scheduler = make_scheduler(plan, root, rendered)
    ticks = [at("2026-09-14T08:00:00+07:00")]
    assert scheduler.run(ticks) == {"checked": 4, "awaiting_final_approval": 2}
    assert make_scheduler(plan, root, rendered).run(ticks) == {"skipped": 6}
    assert len(rendered) == 2
    jobs = list(due_jobs(scheduler.profiles, ticks[0]))
    assert len({job.id for job in jobs}) == 6
    for job in jobs:
        folder = root / "jobs" / job.id
        trace = read_json(folder / "trace.json")
        assert trace["timezone"] == "Asia/Jakarta"
        assert trace["steps"][0]["source"] == job.source
        if job.task == "weekly":
            review = scheduler.review_store.get(review_id=job.id)
            assert (review["state"], review["version"], review["receipt"]) == (
                "awaiting_final_approval",
                1,
                None,
            )
            assert review["scope"]["source"] == job.source
            assert read_json(folder / "result.json")["report_total"] == 12


def test_daily_suppresses_false_zeros_and_keeps_social_samples_private(plan, tmp_path):
    scheduler = make_scheduler(plan, tmp_path / "state")
    cases = {
        "2026-09-08": "complete",
        "2026-09-12": "complete",
        "2026-10-13": "missing",
        "2026-10-14": "baseline_incomplete",
        "2026-10-25": "no_recent_coverage",
    }
    for day, coverage in cases.items():
        job = daily("first", "krakatau", day)
        when = at(f"{day}T18:00:00+00:00")
        assert scheduler.run_job(job, when) == "checked"
        result = read_json(scheduler.root / "jobs" / job.id / "result.json")
        assert result["coverage"] == coverage
        if day == "2026-09-08":
            assert result["total"] == 0 and not result["candidates"]
        elif day == "2026-09-12":
            assert result["total"] == 12
            assert [(c["kind"], c["count"], c["samples"]) for c in result["candidates"]] == [
                ("volume", 12, []),
                ("negative", 12, []),
            ]
        else:
            assert "total" not in result
            assert all(candidate["kind"] == "data_missing" for candidate in result["candidates"])
    config = load_config(EXAMPLES / "riverwatch.yaml")
    outside = daily("first", "krakatau", "2026-10-25")
    unknown = daily_check(outside, config, MemoryAdapter([]))
    assert unknown == {"state": "checked", "coverage": "unknown", "candidates": []}


def test_publish_retry_uses_same_report_and_does_not_create_a_new_review(plan, tmp_path, monkeypatch):
    rendered = []
    scheduler = make_scheduler(plan, tmp_path / "state", rendered)
    when = at("2026-09-14T08:00:00+07:00")
    job = next(job for job in due_jobs(scheduler.profiles, when) if job.task == "weekly")
    publish = scheduler.review_store.publish_checked_job

    def disconnect(*args):
        publish(*args)
        raise OSError("private connection detail")

    monkeypatch.setattr(scheduler.review_store, "publish_checked_job", disconnect)
    assert scheduler.run_job(job, when) == "failed"
    first = scheduler.review_store.get(review_id=job.id)
    error_path = scheduler.root / "failures" / f"{job.id}.json"
    assert read_json(error_path)["error_type"] == "OSError"
    assert "private connection" not in error_path.read_text()
    monkeypatch.setattr(scheduler.review_store, "publish_checked_job", publish)
    assert scheduler.run_job(job, when) == "awaiting_final_approval"
    assert scheduler.run_job(job, when) == "skipped"
    assert scheduler.review_store.get(review_id=job.id) == first
    assert len(rendered) == 1 and not error_path.exists()


def test_lock_and_unavailable_profile_do_not_stop_other_jobs(plan, tmp_path):
    raw = yaml.safe_load(plan.read_text())
    raw["sources"]["first"]["config"] = "missing.yaml"
    plan.write_text(yaml.safe_dump(raw))
    scheduler = make_scheduler(plan, tmp_path / "state")
    when = at("2026-09-12T08:00:00+07:00")
    jobs = tuple(due_jobs(scheduler.profiles, when))
    held = next(job for job in jobs if job.source == "second")
    with (scheduler.root / "locks" / held.id).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert scheduler.run([when]) == Counter(failed=2, busy=1, checked=1)
    assert scheduler.run([when]) == Counter(failed=2, checked=1, skipped=1)


def test_scheduler_filters_real_csv_candidates_once_per_profile_day(plan, tmp_path):
    raw = yaml.safe_load(plan.read_text())
    for profile in raw["profiles"]:
        profile["alert_filter"] = {}
    plan.write_text(yaml.safe_dump(raw))
    root = tmp_path / "state"
    when = at("2026-09-13T08:00:00+07:00")
    scheduler = make_scheduler(plan, root)
    assert scheduler.run([when]) == Counter(checked=4, alerts_passed=2, alerts_held=2, alert_drafts_ready=2)
    assert make_scheduler(plan, root).run([when]) == Counter(
        skipped=4, alerts_passed=2, alerts_held=2, alert_drafts_ready=2,
    )
    traces = [read_json(path) for path in (root / "alert-traces").glob("*.json")]
    assert {trace["source"] for trace in traces} == {"first", "second"}
    for trace in traces:
        assert trace["date"] == "2026-09-12" and trace["timezone"] == "Asia/Jakarta"
        assert [entry["layers"]["economy"]["reason"] for entry in trace["decisions"]] == [
            "within_budget", "merged_into_event",
        ]
        assert all(not entry["candidate"]["samples"] for entry in trace["decisions"])


def test_alert_batch_waits_for_failed_daily_job_across_restarts(plan, tmp_path):
    raw = yaml.safe_load(plan.read_text())
    real_path = raw["sources"]["first"]["config"]
    raw["sources"]["first"]["config"] = "missing.yaml"
    for profile in raw["profiles"]:
        profile["alert_filter"] = {}
    plan.write_text(yaml.safe_dump(raw))
    root = tmp_path / "state"
    # Both ticks precede the weekly run. Each profile has two due daily checks per tick.
    ticks = [at("2026-09-13T07:00:00+07:00"), at("2026-09-14T07:00:00+07:00")]
    assert make_scheduler(plan, root).run(ticks[:1])["failed"] == 2
    raw["sources"]["first"]["config"] = real_path
    plan.write_text(yaml.safe_dump(raw))
    assert make_scheduler(plan, root).run(ticks[1:])["checked"] == 4
    traces = [read_json(path) for path in (root / "alert-traces").glob("*.json")]
    assert len(traces) == 2 and {trace["source"] for trace in traces} == {"second"}
    resumed = make_scheduler(plan, root).run(ticks)
    assert resumed == Counter(checked=2, skipped=6, alerts_passed=2, alerts_held=2, alert_drafts_ready=2)


@pytest.mark.parametrize(
    "issue",
    [None, "number_mismatch", "period_mismatch", "unverified_link", "stale_data", "warning_mismatch"],
)
def test_scheduler_validates_alert_before_exposing_approval_draft(plan, tmp_path, monkeypatch, issue):
    raw = yaml.safe_load(plan.read_text())
    raw["profiles"] = [{**raw["profiles"][0], "alert_filter": {}}]
    plan.write_text(yaml.safe_dump(raw))
    scheduler = make_scheduler(plan, tmp_path / "state")

    def draft(claims):
        if issue == "number_mismatch":
            # A JSON boolean cannot stand in for a number, even if Python would consider them equal.
            claims["figures"]["distinct_sources"] = True
        elif issue == "period_mismatch":
            claims["scope"]["end"] = "2026-09-11"
        elif issue == "unverified_link":
            claims["links"] = ["https://example.org/invented"]
        elif issue == "warning_mismatch":
            claims["warnings"] = ["Replacement for the verified warning."]
        return claims

    scheduler.alert_draft = draft
    if issue == "stale_data":
        check = scheduler_module.daily_check

        def stale(job, *args):
            return {**check(job, *args), "data_through": "2026-09-11"}

        monkeypatch.setattr(scheduler_module, "daily_check", stale)

    counts = scheduler.run([at("2026-09-13T07:00:00+07:00")])
    trace, = [read_json(file) for file in (scheduler.root / "alert-validation").glob("*.json")]
    assert trace["stage"] == "validation" and trace["scope"]["end"] == "2026-09-12"
    if issue is None:
        assert counts["alert_drafts_ready"] == 1
        assert trace["status"] == "pass" and trace["approval_draft"]["figures"]["relevant_count"] == 12
        assert trace["issues"] == [] and "draft_sha256" in trace
    else:
        assert counts["alert_drafts_held"] == 1 and not counts["alert_drafts_ready"]
        assert trace["status"] == "held" and "approval_draft" not in trace
        assert [finding["code"] for finding in trace["issues"]] == [issue]
        assert trace["issues"][0]["reason"]


@pytest.mark.parametrize(
    "issue",
    ["number_mismatch", "period_mismatch", "daily_date_mismatch", "unverified_link", "report_checks_failed"],
)
def test_weekly_validation_holds_before_registering_review(plan, tmp_path, issue):
    scheduler = make_scheduler(plan, tmp_path / "state")
    original = scheduler.renderer

    def renderer(source):
        def render(inputs, folder):
            original(source)(inputs, folder)
            path = folder / "report-inputs.json"
            draft = read_json(path)
            if issue == "number_mismatch":
                draft["facts"]["total"] += 1
            elif issue == "period_mismatch":
                draft["query"]["start_date"] = "2026-09-08"
            elif issue == "daily_date_mismatch":
                draft["facts"]["daily_trend"][0]["date"] = "2026-09-08"
            elif issue == "unverified_link":
                draft["source_credit"] = {"name": "Invented", "url": "https://example.org/invented"}
            else:
                (folder / "check_report.json").write_text('{"status":"fail"}')
            path.write_text(json.dumps(draft))
        return render

    scheduler.renderer = renderer
    when = at("2026-09-14T08:00:00+07:00")
    job = next(job for job in due_jobs(scheduler.profiles, when) if job.task == "weekly")
    assert scheduler.run_job(job, when) == "validation_held"
    assert scheduler.review_store.get(review_id=job.id) is None
    trace = read_json(scheduler.root / "jobs" / job.id / "trace.json")
    check, = [step for step in trace["steps"] if step["stage"] == "validation"]
    expected = "period_mismatch" if issue == "daily_date_mismatch" else issue
    assert check["status"] == "held" and [finding["code"] for finding in check["issues"]] == [expected]


def test_weekly_stale_source_records_reason_and_keeps_review_empty(plan, tmp_path):
    scheduler = make_scheduler(plan, tmp_path / "state")
    when = at("2026-10-19T08:00:00+07:00")
    job = next(job for job in due_jobs(scheduler.profiles, when) if job.task == "weekly")
    assert scheduler.run_job(job, when) == "coverage_unavailable"
    assert scheduler.review_store.get(review_id=job.id) is None
    trace = read_json(scheduler.root / "jobs" / job.id / "trace.json")
    check, = [step for step in trace["steps"] if step["stage"] == "validation"]
    assert check["data_through"] == "2026-10-14" and check["issues"][0]["code"] == "stale_data"


def test_weekly_interrupted_registration_rejects_changed_export(plan, tmp_path, monkeypatch):
    scheduler = make_scheduler(plan, tmp_path / "state")
    when = at("2026-09-14T08:00:00+07:00")
    job = next(job for job in due_jobs(scheduler.profiles, when) if job.task == "weekly")
    publish = scheduler.review_store.publish_checked_job

    def disconnect(*_):
        raise OSError("Connection interrupted before registration")

    monkeypatch.setattr(scheduler.review_store, "publish_checked_job", disconnect)
    assert scheduler.run_job(job, when) == "failed"
    monkeypatch.setattr(scheduler.review_store, "publish_checked_job", publish)
    folder = scheduler.root / "jobs" / job.id
    (folder / "report" / "report.pdf").write_bytes(b"%PDF-different-export")
    assert scheduler.run_job(job, when) == "failed"
    assert scheduler.run_job(job, when) == "failed"
    assert scheduler.review_store.get(review_id=job.id) is None
    trace = read_json(folder / "trace.json")
    holds = [step for step in trace["steps"] if step.get("status") == "held"]
    assert len(holds) == 1 and holds[0]["issues"][0]["code"] == "artifact_integrity_mismatch"


def test_scheduled_receipt_binds_validation_and_current_approval(plan, tmp_path):
    scheduler = make_scheduler(plan, tmp_path / "state")
    when = at("2026-09-14T08:00:00+07:00")
    job = next(job for job in due_jobs(scheduler.profiles, when) if job.task == "weekly")
    assert scheduler.run_job(job, when) == "awaiting_final_approval"
    store = scheduler.review_store
    report = store.get(review_id=job.id)
    token = report["token"]
    assert report["state"] == PENDING and report["receipt"] is None
    assert store.action_trace(job.id)[0]["code"] == "approval_pending"
    with closing(store.connect()) as conn:
        files = dict(conn.execute("SELECT name, content FROM artifacts WHERE token=?", (token,)))
    validated = json.loads(files["validation.json"])
    assert validated["inputs_sha256"] == hashlib.sha256(files["report-inputs.json"]).hexdigest()
    assert report["scope"]["validation_required"] is True
    with pytest.raises(ReviewConflict, match="pass validation"):
        store.publish_checked_job("missing-proof", report["scope"],
                                  {name: data for name, data in files.items() if name != "validation.json"})
    assert store.get(review_id="missing-proof") is None

    with store.transaction() as conn:
        conn.execute("UPDATE artifacts SET content=? WHERE token=? AND name='validation.json'",
                     (b'{"status":"held"}', token))
    with pytest.raises(ReviewConflict, match="checks must pass"):
        store.decide(token, report["digest"], "approve", "")
    assert store.get(review_id=job.id)["receipt"] is None
    assert store.action_trace(job.id)[-1]["code"] == "checks_pending"

    with store.transaction() as conn:
        conn.execute("UPDATE artifacts SET content=? WHERE token=? AND name='validation.json'",
                     (files["validation.json"], token))
    origin = "http://127.0.0.1:8771"
    server = create_server(store, origin)
    url = f"/final-review/{token}"
    with TestClient(server.streamable_http_app(), base_url=origin) as browser:
        page = browser.get(url)
        assert page.status_code == 200 and "checked post links" in page.text
        assert "2026-09-07 through 2026-09-13" in page.text and "Asia/Jakarta" in page.text
        form = {"action": "approve", "digest": report["digest"], "note": ""}
        page = browser.post(url, data=form, headers={"Origin": origin})
        assert page.status_code == 200 and "Simulated delivery recorded" in page.text
    approved = store.get(review_id=job.id)
    assert approved["receipt"]["mode"] == "simulation"
    assert store.decide(token, report["digest"], "approve", "")["receipt"] == approved["receipt"]
    local = read_json(scheduler.root / "jobs" / job.id / "trace.json")
    actions = [entry for entry in local["steps"] if entry["stage"] == "action"]
    assert [entry["kind"] for entry in actions] == ["save_draft", "render_local_report"]
    assert all(entry["classification"] == "reversible" and entry["decision"] == "allow" for entry in actions)

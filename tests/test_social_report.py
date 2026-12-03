import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from slmcp.adapters.base import Adapter, QueryError, filter_posts
from slmcp.config import load_config
from slmcp.orchestrator import review_frozen_brief
from slmcp.report import freeze_report_inputs
from slmcp.report_jobs import REPORT_OWNER, REPORT_TOKEN, ReportJobs
from slmcp.reviewer import report_summary
from slmcp.schema import from_dict
from slmcp.server import build_server

CONFIG = Path(__file__).resolve().parents[1] / "config.example.yaml"
DATES = {"start": "2026-11-03", "end": "2026-11-04"}


class RecordedPosts(Adapter):
    def __init__(self):
        self.rows = [
            self.post("2026-11-01", "facebook", 5, "neutral"),
            self.post("2026-11-03", "facebook", 0, "positive"),
            self.post("2026-11-03", "facebook", None, "negative"),
            self.post("2026-11-04", "instagram", 12, None),
            self.post("2026-11-04", "tiktok", None, "neutral"),
            self.post("2026-11-04", "news", None, "negative"),
        ]
        self.recorded = {date(2026, 11, day) for day in range(1, 5)}
        self.searches = []

    @staticmethod
    def post(day, platform, engagement, sentiment):
        return from_dict({"date": f"{day}T12:00:00+07:00", "text": "Example private excerpt",
                          "source": "Private account", "author": "Private account", "platform": platform,
                          "url": "https://example.test/private-account/post", "engagement": engagement,
                          "sentiment": sentiment})

    def _search(self, keyword, start, end):
        self.searches.append((start, end))
        return filter_posts(self.rows, keyword, start, end)

    def days_with_posts(self, start, end, source):
        return self.recorded


@pytest.fixture
def config():
    return replace(load_config(CONFIG), today="2026-11-10", max_analysis_days=31)


def freeze(adapter, config, keyword="Example"):
    return freeze_report_inputs(
        adapter, config, keyword, DATES["start"], DATES["end"], snapshot="Fixture", source="social",
    )


def test_freezes_only_aggregate_social_facts_and_uses_measured_engagement(config):
    adapter = RecordedPosts()
    result = freeze(adapter, config)
    assert adapter.searches == [(date(2026, 11, 1), date(2026, 11, 4))]
    facts = result["facts"]
    assert facts["total"] == 4
    assert facts["daily_trend"] == [{"date": "2026-11-03", "count": 2}, {"date": "2026-11-04", "count": 2}]
    assert facts["peak"] == {"at": "2026-11-03", "count": 2}
    assert facts["change"]["previous_total"] == 1 and facts["change"]["pct_change"] == 300
    assert set(facts["sentiment"]["counts"].values()) == {1}
    assert facts["platforms"] == [
        {"platform": "facebook", "posts": 2, "engagement": 0, "engagement_posts": 1},
        {"platform": "instagram", "posts": 1, "engagement": 12, "engagement_posts": 1},
        {"platform": "tiktok", "posts": 1, "engagement": None, "engagement_posts": 0},
    ]
    encoded = json.dumps(result).lower()
    assert not any(value in encoded for value in ("private account", "private excerpt", "private-account"))
    assert result["query"]["source"] == "social" and len(result["outline"]) == 4


def test_coverage_and_zero_matches_have_different_reports(config):
    adapter = RecordedPosts()
    empty = freeze(adapter, config, "absent")
    assert empty["data_available"] and empty["facts"]["total"] == 0
    assert empty["facts"]["peak"] is None and empty["facts"]["platforms"] == []
    adapter.recorded.remove(date(2026, 11, 1))
    partial = freeze(adapter, config)
    assert partial["data_available"] and partial["facts"]["change"] is None
    adapter.recorded.remove(date(2026, 11, 4))
    missing = freeze(adapter, config)
    assert not missing["data_available"] and missing["facts"] == {}
    assert "2026-11-04" in missing["warnings"][0] and len(missing["outline"]) == 1


def test_length_limit_is_checked_before_social_query(config):
    adapter = RecordedPosts()
    end = date(2026, 11, 4)
    with pytest.raises(QueryError, match="maximum is 31"):
        freeze_report_inputs(adapter, config, "Example", end - timedelta(days=31), end,
                             snapshot="Fixture", source="social")
    assert adapter.searches == []


def test_social_report_has_session_bound_final_approval(config, tmp_path, monkeypatch):
    adapter = RecordedPosts()
    monkeypatch.setattr("slmcp.server.build_adapter", lambda _: adapter)
    origin = "http://127.0.0.1:8769"
    auth = {REPORT_TOKEN: "k" * 43, REPORT_OWNER: "a" * 64}
    other = {**auth, REPORT_OWNER: "b" * 64}

    def render(inputs, directory):
        assert inputs["query"]["source"] == "social"
        (directory / "report.pptx").write_bytes(b"PK slides")
        (directory / "report.pdf").write_bytes(b"%PDF-1.7")
        receipt = {"status": "pass", "issues": [], "expected": report_summary(inputs)}
        (directory / "check_report.json").write_text(json.dumps(receipt))

    jobs = ReportJobs(tmp_path, origin, render, access_key=auth[REPORT_TOKEN])
    server = build_server(config, report_jobs=jobs, report_snapshot="Fixture")
    app = server.streamable_http_app(stateless_http=True, json_response=True)
    mcp_headers = {**auth, "Accept": "application/json, text/event-stream"}
    try:
        with TestClient(app, base_url=origin) as http:
            response = http.post("/mcp", headers=mcp_headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "build_report", "arguments": {"keyword": "Example", "dates": DATES,
                                                          "template": "social-pilot"},
                },
            })
            job = json.loads(response.json()["result"]["content"][0]["text"])
            assert job["summary"]["total"] == 4 and job["query"]["source"] == "social"
            base = f"/reports/{job['report_id']}"
            assert http.post(f"{base}/approval", headers=auth).status_code == 202
            jobs.executor.shutdown(wait=True)
            final = f"{base}/final-review"
            view = http.get(final, headers=auth).json()
            assert view["evidence"]["source"] == "social"
            assert "top_stories" not in view["evidence"]["facts"]
            replies = iter([
                {"findings": [{"text": "Ada postingan di beberapa platform.", "evidence": ["platforms"]}]},
                {"verdicts": [{"index": 1, "supported": "true", "reason": "Supported by platform data."}]},
                {"verdicts": [{"index": 1, "supported": True, "reason": "a" * 499 + " " + "b"}]},
            ])
            prompts = []

            def chat(messages):
                prompts.append(messages[0]["content"])
                if len(prompts) == 3:
                    assert "unquoted boolean" in messages[-1]["content"]
                return json.dumps(next(replies))

            drafts = review_frozen_brief(view["evidence"], chat, "Example model")
            assert "social media report" in prompts[0] and "unique reach" in prompts[1]
            bad_draft = {**drafts[0], "verdicts": [
                {"index": 1, "supported": False, "reason": "Bukti platform tidak mendukung klaim."},
            ]}
            assert http.post(final, headers=auth, json={
                "operation": "publish", "fingerprint": view["fingerprint"], "drafts": [bad_draft],
            }).status_code == 400
            assert http.get(final, headers=auth).json()["state"] == "review_required"
            pending = http.post(final, headers=auth, json={
                "operation": "publish", "fingerprint": view["fingerprint"], "drafts": drafts,
            }).json()
            assert pending["receipt"] is None and pending["scope"]["source"] == "social"
            approve = {"operation": "approve", "digest": pending["digest"], "version": pending["version"]}
            assert http.post(final, headers=other, json=approve).status_code == 404
            assert http.post(final, headers=auth, json={**approve, "digest": "0" * 64}).status_code == 409
            assert http.post(final, headers=auth, json={**approve, "version": 2}).status_code == 409
            assert http.get(final, headers=auth).json()["receipt"] is None
            result = http.post(final, headers=auth, json=approve).json()
            assert result["receipt"]["mode"] == "simulation"
            assert http.post(final, headers=auth, json=approve).json()["receipt"] == result["receipt"]
    finally:
        jobs.executor.shutdown()

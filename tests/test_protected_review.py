import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from apps.streamlit import agent, protected_reports
from slmcp.config import build_adapter, load_config
from slmcp.final_review import FinalReviews
from slmcp.orchestrator import review_frozen_brief
from slmcp.report import freeze_report_inputs
from slmcp.report_jobs import REPORT_OWNER, REPORT_TOKEN, ReportJobs
from slmcp.reviewer import report_summary
from slmcp.server import build_server

ORIGIN = "http://127.0.0.1:8769"
HEADERS = {REPORT_TOKEN: "k" * 43, REPORT_OWNER: "a" * 64}
OTHER = {**HEADERS, REPORT_OWNER: "b" * 64}


def render(inputs, folder):
    (folder / "report.pptx").write_bytes(b"PK checked slide")
    (folder / "report.pdf").write_bytes(b"%PDF-1.7 checked export")
    checks = {"status": "pass", "issues": [], "expected": report_summary(inputs)}
    (folder / "check_report.json").write_text(json.dumps(checks))


@pytest.fixture
def protected(tmp_path):
    config_path = Path(__file__).resolve().parents[1] / "config.example.yaml"
    config = replace(load_config(config_path), today="2026-11-10")
    inputs = freeze_report_inputs(build_adapter(config), config, "banjir", "2026-11-01", "2026-11-09",
                                  snapshot="Example data")
    jobs = ReportJobs(tmp_path, ORIGIN, render, access_key=HEADERS[REPORT_TOKEN])
    server = build_server(config, report_jobs=jobs, report_snapshot="Example data")
    try:
        with TestClient(server.streamable_http_app(stateless_http=True), base_url=ORIGIN) as http:
            yield jobs, inputs, http
    finally:
        jobs.executor.shutdown()


def ready_job(jobs, inputs, owner):
    report_id = jobs.create(inputs, owner=owner)["report_id"]
    jobs.run(report_id, inputs)
    assert jobs.status(report_id, owner=owner)["status"] == "ready"
    return report_id, f"/reports/{report_id}/final-review"


def reviewed_draft():
    return {
        "brief": {
            "status": "draft", "model": "Example model", "attempts": 1,
            "findings": [{"text": "Volume pemberitaan berubah sepanjang periode.", "evidence": ["trend"]}],
        },
        "verdicts": [{"index": 1, "supported": True, "reason": "Sesuai dengan tren harian."}],
    }


def test_protected_final_approval_gates_delivery_to_one_exact_version(protected):
    jobs, inputs, http = protected
    report_id, url = ready_job(jobs, inputs, HEADERS[REPORT_OWNER])
    _, other_url = ready_job(jobs, inputs, OTHER[REPORT_OWNER])
    initial = http.get(url, headers=HEADERS).json()
    publish = {"operation": "publish", "fingerprint": initial["fingerprint"], "drafts": [reviewed_draft()]}
    assert initial["state"] == "review_required" and initial["evidence"]["facts"]["total"] > 0
    assert initial["evidence"]["facts"]["top_stories"] == []
    assert http.get(url).status_code == 403
    assert http.post(url, json=publish).status_code == 403
    assert http.get(url, headers=OTHER).status_code == 404
    assert http.post(url, headers=OTHER, json=publish).status_code == 404
    assert http.post(other_url, headers=OTHER, json=publish).status_code == 409
    assert http.post(url, headers=HEADERS, json={"operation": "approve", "version": 1}).status_code == 409
    failed = reviewed_draft()
    failed["verdicts"][0]["supported"] = False
    assert http.post(url, headers=HEADERS, json={**publish, "drafts": [failed]}).status_code == 400
    assert http.get(url, headers=HEADERS).json()["state"] == "review_required"
    pending = http.post(url, headers=HEADERS, json=publish).json()
    assert pending["state"] == "awaiting_final_approval" and pending["receipt"] is None
    assert pending["scope"] == inputs["query"]
    assert http.post(url, headers=HEADERS, json=publish).json() == pending

    approve = {"operation": "approve", "version": pending["version"], "digest": pending["digest"]}
    assert http.post(url, headers=OTHER, json=approve).status_code == 404
    assert http.post(url, headers=HEADERS, json={**approve, "version": 2}).status_code == 409
    assert http.post(url, headers=HEADERS, json={**approve, "digest": "0" * 64}).status_code == 409
    file = jobs.root / report_id / "report.pdf"
    original = file.read_bytes()
    file.write_bytes(original + b"changed after review")
    assert http.post(url, headers=HEADERS, json=approve).status_code == 409
    file.write_bytes(original)
    assert http.get(url, headers=HEADERS).json()["receipt"] is None
    def submit(_):
        return http.post(url, headers=HEADERS, json=approve).json()

    with ThreadPoolExecutor(max_workers=2) as threads:
        first, repeated = threads.map(submit, range(2))
    assert first == repeated == http.get(url, headers=HEADERS).json()
    assert first["state"] == "approved"
    assert first["receipt"]["mode"] == "simulation" and first["receipt"]["digest"] == approve["digest"]
    assert set(first["receipt"]["artifacts"]) == {"report/report.pptx", "report/report.pdf"}
    store = FinalReviews(jobs.root / "final-reviews.sqlite3")
    assert [entry["code"] for entry in store.action_trace(report_id)] == [
        "approval_pending", "approval_mismatch", "approved_simulation",
    ]


def test_protected_review_stays_held_after_rejection(protected):
    jobs, inputs, http = protected
    outline = jobs.create(inputs, owner=HEADERS[REPORT_OWNER])
    assert http.get(f"/reports/{outline['report_id']}/final-review", headers=HEADERS).status_code == 409
    report_id, url = ready_job(jobs, inputs, HEADERS[REPORT_OWNER])
    initial = http.get(url, headers=HEADERS).json()
    pending = http.post(url, headers=HEADERS, json={
        "operation": "publish", "fingerprint": initial["fingerprint"], "drafts": [reviewed_draft()],
    }).json()
    decision = {"operation": "reject", "version": pending["version"], "digest": pending["digest"]}
    assert http.post(url, headers=HEADERS, json=decision).json()["state"] == "rejected"
    assert http.post(url, headers=HEADERS, json={**decision, "operation": "approve"}).status_code == 409
    assert http.get(url, headers=HEADERS).json()["receipt"] is None
    store = FinalReviews(jobs.root / "final-reviews.sqlite3")
    assert all(entry["decision"] != "allow" for entry in store.action_trace(report_id))


def test_frozen_review_revises_using_the_same_evidence(protected):
    jobs, inputs, http = protected
    _, url = ready_job(jobs, inputs, HEADERS[REPORT_OWNER])
    evidence = http.get(url, headers=HEADERS).json()["evidence"]
    replies = iter([
        {"findings": [{"text": "Banjir menyebabkan kerugian besar.", "evidence": ["trend"]}]},
        {"verdicts": [{"index": 1, "supported": False, "reason": "Tren hanya menghitung berita."}]},
        {"findings": reviewed_draft()["brief"]["findings"]},
        {"verdicts": reviewed_draft()["verdicts"]},
    ])
    prompts = []

    def chat(messages):
        prompts.append(messages)
        return json.dumps(next(replies))

    drafts = review_frozen_brief(evidence, chat, "Example model")
    assert len(drafts) == 2
    assert prompts[0][1] == prompts[2][1]
    assert "Tren hanya menghitung berita." in prompts[2][-1]["content"]
    assert drafts[-1]["verdicts"][0]["supported"] is True

    fingerprint = http.get(url, headers=HEADERS).json()["fingerprint"]
    pending = http.post(url, headers=HEADERS, json={
        "operation": "publish", "fingerprint": fingerprint, "drafts": drafts,
    }).json()
    assert pending["state"] == "awaiting_final_approval"
    assert pending["analysis"] == drafts[-1]["brief"]


def test_frozen_review_checks_again_after_dropping_an_unsupported_claim(protected):
    jobs, inputs, http = protected
    _, url = ready_job(jobs, inputs, HEADERS[REPORT_OWNER])
    prepared = http.get(url, headers=HEADERS).json()
    grounded = reviewed_draft()["brief"]["findings"][0]
    unsupported = {"text": "Banjir menyebabkan kerugian besar.", "evidence": ["trend"]}
    accepted = reviewed_draft()["verdicts"][0]
    rejected = {"index": 2, "supported": False, "reason": "Tren hanya menghitung berita."}
    replies = iter([
        {"findings": [grounded, unsupported]},
        {"verdicts": [accepted, rejected]},
        {"verdicts": [accepted]},
    ])

    def chat(messages):
        reply = next(replies)
        if reply == {"verdicts": [accepted]}:
            claims = json.loads(messages[-1]["content"])["findings"]
            assert claims == [{"index": 1, **grounded}]
        return json.dumps(reply)

    drafts = review_frozen_brief(prepared["evidence"], chat, "Example model")
    assert len(drafts) == 2 and drafts[-1]["brief"]["findings"] == [grounded]
    pending = http.post(url, headers=HEADERS, json={
        "operation": "publish", "fingerprint": prepared["fingerprint"], "drafts": drafts,
    }).json()
    assert pending["receipt"] is None and pending["analysis"]["findings"] == [grounded]


@pytest.mark.parametrize("model_label", ["Model A", "Model B"])
def test_streamlit_final_decision_requires_an_explicit_button(protected, tmp_path, monkeypatch, model_label):
    app_test = pytest.importorskip("streamlit.testing.v1").AppTest
    jobs, inputs, http = protected
    source_config = tmp_path / "sources.yaml"
    source_config.write_text(json.dumps({
        "default": {"label": "Public snapshot"},
        "alternate": {"label": "Example data", "mcp_url": f"{ORIGIN}/mcp",
                      "access_code_env": "TEST_SOURCE_CODE", "report_access_env": "TEST_REPORT_SERVICE_KEY"},
    }))
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "protected_reports", protected_reports)
    monkeypatch.setenv("SLMCP_SOURCES_CONFIG", str(source_config))
    monkeypatch.setenv("TEST_SOURCE_CODE", "demo-code")
    monkeypatch.setenv("TEST_REPORT_SERVICE_KEY", HEADERS[REPORT_TOKEN])
    settings = agent.load_settings(env={"SLMCP_MCP_URL": "http://127.0.0.1:8870/mcp"})
    labels = ("Model A", "Model B")
    profiles = tuple(replace(settings.profiles[0], label=label, model=label) for label in labels)
    monkeypatch.setattr(agent, "load_settings", lambda: replace(settings, profiles=profiles))
    calls, decisions = [], []

    def model(profile):
        assert profile.model == model_label

        def chat(messages, tools):
            assert tools == []
            calls.append(messages)
            draft = reviewed_draft()
            if len(calls) == 1:
                body = {"findings": draft["brief"]["findings"]}
            else:
                body = {"verdicts": draft["verdicts"]}
            return {"content": json.dumps(body)}

        return chat

    def report_request(url, report_id, headers, *, final_review=False, decision=None):
        assert url == f"{ORIGIN}/mcp"
        path = f"/reports/{report_id}/{'final-review' if final_review else 'approval'}"
        if decision is not None:
            decisions.append(decision["operation"])
            response = http.post(path, headers=headers, json=decision)
        else:
            response = http.get(path, headers=headers)
        return response.raise_for_status().json()

    monkeypatch.setattr(agent, "openai_chat", model)
    monkeypatch.setattr(protected_reports, "report_request", report_request)
    path = Path(__file__).resolve().parents[1] / "apps/streamlit/app.py"
    app = app_test.from_file(str(path)).run()

    def click(label):
        next(button for button in app.button if button.label == label).click().run()
        assert not app.exception

    app.selectbox[0].select(model_label).run()
    app.text_input[0].set_value("demo-code")
    click("Buka akses")
    app.selectbox(key="source_choice").select("alternate").run()
    owner = app.session_state["report_owner"]
    click("Status final review")
    assert any("Belum ada laporan di chat ini" in item.value for item in app.info)
    assert calls == [] and decisions == []
    older_id, _ = ready_job(jobs, inputs, owner)
    report_id, url = ready_job(jobs, inputs, owner)
    for saved in (older_id, report_id):
        app.session_state["chat"]["turns"].append({
            "question": "Make a report", "answer": "Outline ready", "groups": ["Krakatau reports"],
            "model": model_label, "seconds": 0,
            "steps": [{"name": "build_report", "result": {"report_id": saved}}],
        })
    app.run()
    click("Status final review")
    assert app.session_state["private_report"] == report_id
    assert calls == [] and decisions == []
    assert any("tertahan" in info.value for info in app.info)
    click("Jalankan review final")
    assert len(calls) == 2 and decisions == ["publish"]
    assert not any(secret in json.dumps(calls) for secret in (owner, HEADERS[REPORT_TOKEN], "demo-code"))
    assert http.get(url, headers={**HEADERS, REPORT_OWNER: owner}).json()["receipt"] is None
    click("Setujui final")
    assert decisions == ["publish", "approve"]
    assert any("Tanda terima simulasi tercatat" in item.value for item in app.success)
    click("Kembali ke chat")
    click("Status final review")
    assert any("Tanda terima simulasi tercatat" in item.value for item in app.success)
    assert len(calls) == 2 and decisions == ["publish", "approve"]
    click("Chat baru")
    assert "report_owner" not in app.session_state and "private_report" not in app.session_state
    assert not any(button.label == "Setujui final" for button in app.button)

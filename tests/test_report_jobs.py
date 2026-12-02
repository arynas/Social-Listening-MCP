import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path
from threading import Event

from mcp import Client
from starlette.testclient import TestClient

from slmcp.config import load_config
from slmcp.report import freeze_report_inputs
from slmcp.report_jobs import REPORT_OWNER, REPORT_TOKEN, ReportJobs, ReportRenderer
from slmcp.server import build_server

CONFIG = Path(__file__).parents[1] / "config.example.yaml"
ORIGIN = "http://127.0.0.1:8769"
REQUEST = {"keyword": "banjir", "dates": {"start": "2026-11-01", "end": "2026-11-09"}}


def call(server, name, args):
    async def run():
        async with Client(server) as client:
            result = await client.call_tool(name, args)
            assert not result.is_error
            return json.loads(result.content[0].text)

    return asyncio.run(run())


def write_outputs(path, passed):
    (path / "report.pptx").write_bytes(b"pptx output")
    (path / "report.pdf").write_bytes(b"pdf output")
    (path / "check_report.json").write_text(json.dumps({"status": "pass" if passed else "fail"}))


def wait_for_status(jobs, report_id, status):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        result = jobs.status(report_id)
        if result["status"] == status:
            return result
        time.sleep(.01)
    raise AssertionError(result)


def test_outline_waits_for_browser_approval_and_queues_only_once(tmp_path):
    rendering, finish = Event(), Event()
    requests = []

    def render(inputs, path):
        requests.append(inputs)
        rendering.set()
        assert finish.wait(4)
        write_outputs(path, passed=True)

    jobs = ReportJobs(tmp_path, ORIGIN, render)
    config = replace(load_config(CONFIG), today="2026-11-10")
    server = build_server(config, report_jobs=jobs, report_snapshot="synthetic")
    try:
        with TestClient(server.streamable_http_app(), base_url=ORIGIN) as browser:
            outline = call(server, "build_report", REQUEST)
            report_id, approval = outline["report_id"], outline["approval_url"]
            assert outline["status"] == "awaiting_approval" and outline["pages"] == 4
            review = browser.get(approval)
            assert "Approve outline and render" in review.text
            assert review.headers["Referrer-Policy"] == "same-origin"
            assert browser.post(approval, headers={"Origin": "https://example.invalid"}).status_code == 403
            assert browser.post(approval, headers={"Origin": "null"}).status_code == 403
            assert requests == []
            not_ready = f"/reports/{report_id}/report.pdf"
            assert browser.get(not_ready).status_code == 404

            approved = browser.post(approval, headers={"Origin": ORIGIN})
            assert approved.status_code == 202 and "Sedang diproses" in approved.text
            assert rendering.wait(2)
            assert browser.post(approval, headers={"Origin": ORIGIN}).status_code == 200
            assert "downloads" not in call(server, "report_status", {"report_id": report_id})
            assert browser.get(not_ready).status_code == 404
            finish.set()

            wait_for_status(jobs, report_id, "ready")
            ready = call(server, "report_status", {"report_id": report_id})
            assert len(requests) == 1
            for ext, url in ready["downloads"].items():
                delivered = browser.get(url)
                assert delivered.content == f"{ext} output".encode()
                assert "attachment" in delivered.headers["Content-Disposition"]
            assert browser.get(f"/reports/{report_id}/check_report.json").status_code == 404
    finally:
        finish.set()
        jobs.executor.shutdown()


def test_rejected_render_can_retry_and_ready_job_survives_restart(tmp_path):
    attempts = []

    def render(inputs, directory):
        attempts.append(inputs)
        write_outputs(directory, passed=len(attempts) > 1)

    jobs = ReportJobs(tmp_path, ORIGIN, render)
    config = replace(load_config(CONFIG), today="2026-11-10")
    server = build_server(config, report_jobs=jobs, report_snapshot="synthetic")
    try:
        with TestClient(server.streamable_http_app(), base_url=ORIGIN) as browser:
            request = dict(REQUEST, dates={"start": "2026-08-18", "end": "2026-08-31"})
            outline = call(server, "build_report", request)
            assert outline["pages"] == 1 and "summary" not in outline
            report_id, approval = outline["report_id"], outline["approval_url"]
            assert browser.post(approval, headers={"Origin": ORIGIN}).status_code == 202
            failed = wait_for_status(jobs, report_id, "failed")
            assert "downloads" not in failed
            assert "Retry rendering" in browser.get(approval).text
            assert browser.post(approval, headers={"Origin": ORIGIN}).status_code == 200
            assert len(attempts) == 1
            assert browser.post(approval + "?retry=1", headers={"Origin": ORIGIN}).status_code == 202
            ready = wait_for_status(jobs, report_id, "ready")
            assert len(attempts) == 2
            assert attempts[1]["data_available"] is False and attempts[1]["facts"] == {}
    finally:
        jobs.executor.shutdown()
    restarted = ReportJobs(tmp_path, ORIGIN, render)
    try:
        assert ready == restarted.status(report_id)
    finally:
        restarted.executor.shutdown()


def test_protected_report_needs_service_key_and_same_chat_owner(tmp_path):
    rendered = []

    def render(inputs, path):
        rendered.append(inputs)
        write_outputs(path, passed=True)

    key = "k" * 43
    owner = "a" * 64
    authorized = {REPORT_TOKEN: key, REPORT_OWNER: owner}
    other_chat = {**authorized, REPORT_OWNER: "b" * 64}
    jobs = ReportJobs(tmp_path, ORIGIN, render, access_key=key)
    config = replace(load_config(CONFIG), today="2026-11-10", max_analysis_days=31)
    server = build_server(config, report_jobs=jobs, report_snapshot="fixture snapshot")
    try:
        app = server.streamable_http_app(stateless_http=True, json_response=True)
        with TestClient(app, base_url=ORIGIN) as http:
            def tool(name, args, headers=None):
                response = http.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                                      **(headers or {})}, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                })
                assert response.status_code == 200, response.text
                return json.loads(response.json()["result"]["content"][0]["text"])

            assert tool("build_report", REQUEST) == {"error": "Report access denied"}
            outline = tool("build_report", REQUEST, authorized)
            assert outline["pages"] == 4 and "approval_url" not in outline
            report_id = outline["report_id"]
            url = f"/reports/{report_id}/approval"
            assert rendered == []
            assert http.get(url).status_code == 403
            assert http.post(url, headers={REPORT_OWNER: owner}).status_code == 403
            assert http.post(url, headers=other_chat).status_code == 404
            assert tool("report_status", {"report_id": report_id}, other_chat)["error"] == "Report not found"
            assert http.get(url, headers=authorized).json()["query"] == outline["query"]
            assert http.get(f"/reports/{report_id}/report.pdf", headers=authorized).status_code == 404
            assert http.post(url, headers=authorized).status_code == 202
            assert http.post(url, headers=authorized).status_code == 200
            for _ in range(100):
                ready = tool("report_status", {"report_id": report_id}, authorized)
                if ready["status"] == "ready":
                    break
                time.sleep(.01)
            assert ready["formats"] == ["pptx", "pdf"] and "downloads" not in ready
            assert len(rendered) == 1 and rendered[0]["facts"]["total"] == outline["summary"]["total"]
            for ext in ready["formats"]:
                file_url = f"/reports/{report_id}/report.{ext}"
                assert http.get(file_url).status_code == 403
                assert http.get(file_url, headers=other_chat).status_code == 404
                received = http.get(file_url, headers=authorized)
                assert received.content == f"{ext} output".encode()
                assert received.headers["Cache-Control"] == "no-store"
    finally:
        jobs.executor.shutdown()


def test_protected_inputs_read_live_data_once_and_freeze_prior_period():
    from slmcp.config import build_adapter

    config = replace(load_config(CONFIG), today="2026-11-10", max_analysis_days=31)
    adapter = build_adapter(config)
    search = adapter.search
    requests = []

    def record(keyword, start, end, **options):
        requests.append((start.isoformat(), end.isoformat()))
        return search(keyword, start, end, **options)

    adapter.search = record
    inputs = freeze_report_inputs(adapter, config, "banjir", "2026-11-01", "2026-11-09", snapshot="fixture")
    assert requests == [("2026-10-23", "2026-11-09")]
    assert inputs["data_available"] and inputs["facts"]["total"] > 0
    assert inputs["query"]["snapshot"] == "fixture"
    assert sum(day["count"] for day in inputs["facts"]["daily_trend"]) == inputs["facts"]["total"]


def test_report_renderer_canonicalizes_root_credit_url():
    render = ReportRenderer(Path("renderer.py"), "python", "Example", "https://example.test")
    assert render.source_url == "https://example.test/"
    assert replace(render, source_url="https://example.test/credits").source_url == "https://example.test/credits"

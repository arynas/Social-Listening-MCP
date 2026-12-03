"""Check source configuration and chat-scoped data source isolation."""

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from apps.streamlit import agent, protected_reports
from apps.streamlit.sources import SourceConfigError, load_sources, unlock_sources, visible_sources
from slmcp.report_jobs import REPORT_OWNER, REPORT_TOKEN
from slmcp.schema import WIB

PUBLIC = "http://127.0.0.1:8870/mcp"
PRIVATE = "http://127.0.0.1:8871/mcp"


def config(tmp_path, **extra):
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({
        "default": {"label": "Public snapshot", "today": "2026-10-15"},
        "live": {"label": "Example live", "mcp_url": PRIVATE, "access_code_env": "TEST_SOURCE_CODE", **extra},
    }))
    return path


def test_access_code_grants_only_the_matching_source(tmp_path, monkeypatch):
    sources = load_sources(PUBLIC, config(tmp_path))
    monkeypatch.delenv("TEST_SOURCE_CODE", raising=False)
    assert not unlock_sources(sources, "dummy")
    assert list(visible_sources(sources, ["live"])) == ["default"]
    monkeypatch.setenv("TEST_SOURCE_CODE", "dummy")
    assert not unlock_sources(sources, "wrong")
    assert list(visible_sources(sources, ())) == ["default"]
    assert unlock_sources(sources, "dummy") == ["live"]
    allowed = visible_sources(sources, ["live"])
    assert allowed["default"].reference_date() == "2026-10-15"
    assert allowed["live"].reference_date() == datetime.now(WIB).date().isoformat()


@pytest.mark.parametrize(("extra", "message"), [
    ({"today": "tomorrow"}, "Set today"),
    ({"access_code_env": None}, "environment variable"),
    ({"access_code": "dummy"}, "unsupported fields"),
    ({"label": "Public snapshot"}, "distinct label"),
    ({"mcp_url": PUBLIC}, "separate MCP URLs"),
    ({"mcp_url": "https://user:dummy@example.test/mcp"}, "Set a plain HTTP"),
])
def test_invalid_source_settings_fail_without_echoing_details(tmp_path, extra, message):
    with pytest.raises(SourceConfigError, match=message) as exc:
        load_sources(PUBLIC, config(tmp_path, **extra))
    assert "dummy" not in str(exc.value)


def test_picker_isolates_tool_route_and_history_and_relocks_on_new_chat(tmp_path, monkeypatch):
    app_test = pytest.importorskip("streamlit.testing.v1").AppTest
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setenv("SLMCP_SOURCES_CONFIG", str(config(tmp_path)))
    monkeypatch.setenv("SLMCP_MCP_URL", PUBLIC)
    monkeypatch.setenv("TEST_SOURCE_CODE", "dummy-test-code")
    spec = {"type": "function", "function": {"name": "news_recap", "parameters": {}}}
    route_reads = []
    calls = []
    system_prompts = []

    def tools(groups, urls):
        assert groups == ("Social Listening",)
        route_reads.append(urls["data"])
        return [spec], {"news_recap": urls["data"]}

    def tool_call(route):
        def call(name, arguments):
            url = route[name]
            calls.append(url)
            return json.dumps({"data_available": True, "total": 3 if url == PUBLIC else 9}), False
        return call

    def fake_chat(_profile):
        def reply(messages, _tools):
            system_prompts.append(messages[0]["content"])
            if messages[-1]["role"] == "tool":
                return {"content": "Done"}
            return {"tool_calls": [{"id": "recap", "function": {"name": "news_recap", "arguments": "{}"}}]}
        return reply

    monkeypatch.setattr(agent, "group_tools", tools)
    monkeypatch.setattr(agent, "routed_caller", tool_call)
    monkeypatch.setattr(agent, "openai_chat", fake_chat)
    path = Path(__file__).resolve().parents[1] / "apps/streamlit/app.py"
    app = app_test.from_file(str(path)).run()

    def selector():
        return app.selectbox(key="source_choice")

    def unlock(code):
        app.text_input[0].set_value(code)
        next(b for b in app.button if b.label == "Buka akses").click().run()

    def ask():
        app.session_state["tool:Social Listening"] = True
        app.chat_input[0].set_value("Berapa jumlah berita?").run()
        assert not app.exception

    assert selector().options == ["Public snapshot"]
    unlock("wrong")
    assert [error.value for error in app.error] == ["Kode akses tidak valid."]
    assert selector().options == ["Public snapshot"]
    ask()
    assert calls == [PUBLIC]
    assert "2026-10-15" in system_prompts[-1]
    assert PRIVATE not in route_reads

    unlock("dummy-test-code")
    assert selector().options == ["Public snapshot", "Example live"]
    selector().select("live").run()
    assert not app.session_state["chat"]["turns"]
    assert all(b.label not in {"Laporan", "Status final review"} for b in app.button)
    app.session_state["tool:Krakatau reports"] = True
    ask()
    assert calls == [PUBLIC, PRIVATE]
    assert datetime.now(WIB).date().isoformat() in system_prompts[-1]
    assert "**9 berita**" in app.session_state["chat"]["turns"][-1]["answer"]

    selector().select("default").run()
    assert app.session_state["chat"] == {"history": [], "turns": []}
    assert selector().options == ["Public snapshot", "Example live"]

    next(b for b in app.button if b.label == "Chat baru").click().run()
    assert selector().options == ["Public snapshot"]
    assert app.session_state["chat"] == {"history": [], "turns": []}
    app.session_state["tool:Krakatau reports"] = False
    ask()
    assert calls == [PUBLIC, PRIVATE, PUBLIC]

    fresh = app_test.from_file(str(path)).run()
    assert fresh.selectbox(key="source_choice").options == ["Public snapshot"]


@pytest.mark.parametrize("via_shortcut", [False, True])
def test_protected_report_requires_approval_and_relocks(tmp_path, monkeypatch, via_shortcut):
    app_test = pytest.importorskip("streamlit.testing.v1").AppTest
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "protected_reports", protected_reports)
    monkeypatch.setenv("SLMCP_MCP_URL", PUBLIC)
    settings = config(tmp_path, report_access_env="TEST_REPORT_SERVICE_KEY", today="2026-12-03")
    monkeypatch.setenv("SLMCP_SOURCES_CONFIG", str(settings))
    monkeypatch.setenv("TEST_SOURCE_CODE", "sample-code")
    monkeypatch.setenv("TEST_REPORT_SERVICE_KEY", "k" * 43)
    report_id = "r" * 32
    view = {"report_id": report_id, "status": "awaiting_approval", "outline": ["Coverage"], "warnings": [],
            "query": {"keyword": "topic", "snapshot": "fixture", "start_date": "2026-10-01",
                      "end_date": "2026-10-02"}}
    requests = []
    model_messages = []
    tool_calls = []
    spec = {"type": "function", "function": {"name": "build_report", "parameters": {}}}
    monkeypatch.setattr(agent, "group_tools", lambda *_: ([spec], {"build_report": PRIVATE}))

    def mcp_call(url, headers):
        assert url == PRIVATE and headers[REPORT_TOKEN] == "k" * 43

        def call(name, arguments):
            tool_calls.append((name, arguments))
            return json.dumps(view), False

        return call

    def report_request(url, requested, headers, **options):
        assert url == PRIVATE and requested == report_id and headers[REPORT_OWNER]
        requests.append(options)
        if options.get("approve"):
            view["status"] = "queued"
        return view

    def model(messages, _tools):
        model_messages.extend(messages)
        if messages[-1]["role"] == "tool":
            return {"content": "Outline ready."}
        return {"tool_calls": [{"id": "outline", "function": {"name": "build_report", "arguments": "{}"}}]}

    monkeypatch.setattr(agent, "mcp_caller", mcp_call)
    monkeypatch.setattr(agent, "openai_chat", lambda _: model)
    monkeypatch.setattr(protected_reports, "report_request", report_request)
    path = Path(__file__).resolve().parents[1] / "apps/streamlit/app.py"
    app = app_test.from_file(str(path)).run()

    def click(label):
        next(button for button in app.button if button.label == label).click().run()
        assert not app.exception

    app.text_input[0].set_value("sample-code")
    click("Buka akses")
    app.selectbox(key="source_choice").select("live").run()
    if via_shortcut:
        click("Laporan")
        assert not model_messages
        assert tool_calls == [("build_report", {"keyword": "Krakatau", "template": "news-pilot",
                                                "dates": {"start": "2026-11-23", "end": "2026-11-29"}})]
        turn = app.session_state["chat"]["turns"][-1]
        assert turn["steps"][0]["by_button"]
        assert "2026-11-23 sampai 2026-11-29" in turn["question"]
    else:
        app.toggle(key="tool:Krakatau reports").set_value(True).run()
        app.chat_input[0].set_value("Make a report").run()
        assert model_messages and tool_calls == [("build_report", {})]
    owner = app.session_state["report_owner"]
    assert owner not in json.dumps(model_messages) and "k" * 43 not in json.dumps(model_messages)
    assert requests == []
    click("Buka halaman persetujuan")
    assert requests == [{}]
    click("Setujui outline dan render")
    assert sum(bool(options.get("approve")) for options in requests) == 1
    assert [info.value for info in app.info] == ["Sedang diproses."]
    click("Chat baru")
    assert app.selectbox(key="source_choice").options == ["Public snapshot"]
    assert "report_owner" not in app.session_state and "private_report" not in app.session_state

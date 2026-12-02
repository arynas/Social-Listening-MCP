"""Regression tests for factual answers in the Streamlit demo."""

import json
import sys
from pathlib import Path

import pytest

from apps.streamlit import agent
from apps.streamlit.answers import data_answer


def step(name, **result):
    return {"name": name, "result": result}


def test_spike_counts_keep_volume_and_negative_spikes_separate():
    event = {"start": "2026-09-05", "end": "2026-09-08", "peak": "2026-09-06", "count": 676}
    negative = {"start": "2026-09-23", "end": "2026-09-23", "peak": "2026-09-23", "count": 7}
    answer = data_answer([step("detect_spikes", data_available=True, keyword="anak krakatau",
                               spike_count=2, spikes=[event], negative_spike_count=3,
                               negative_spikes=[negative])])
    volume, negative = answer.split("**Lonjakan volume berita negatif**")
    assert "**Lonjakan volume** — 2" in volume
    assert "puncak 676 pada 2026-09-06" in volume
    assert "2026-09-23" not in volume
    assert "— 3" in negative
    assert "puncak 7 pada 2026-09-23" in negative
    assert "Tool menyertakan sebagian rincian lonjakan." in answer


def test_compare_peak_uses_the_maximum_and_keeps_true_ties():
    answer = data_answer([step("compare_keywords", data_available=True,
                               per_keyword=[{"keyword": "banjir", "total": 248},
                                            {"keyword": "gempa", "total": 245}],
                               trend={"labels": ["2026-10-04", "2026-10-07", "2026-10-11"],
                                      "counts": {"banjir": [36, 12, 36], "gempa": [49, 33, 22]}},
                               pairs=[{"a": "banjir", "b": "gempa", "total_diff": 3}])])
    assert "**banjir** — 248 berita" in answer
    assert "**gempa** — 245 berita" in answer
    assert "Puncak volume **49** pada 2026-10-04." in answer
    assert "Puncak volume **36** pada 2026-10-04, 2026-10-11." in answer
    assert "2026-10-07" not in answer


TREND_RESULT = {
    "data_available": True, "keyword": "prabowo", "start_date": "2026-10-01", "end_date": "2026-10-14",
    "total": 1072, "sentiment_total": {"counts": {"positive": 411, "negative": 107, "neutral": 554},
                                      "pct": {"positive": 38.3, "negative": 10.0, "neutral": 51.7}},
    "peak": {"at": "2026-10-01", "count": 205},
    "change": {"previous_start": "2026-09-17", "previous_end": "2026-09-30",
               "previous_total": 753, "pct_change": 42.4},
    "must_tell_user": ["Sentiment labels are estimates"],
}


def test_trend_uses_tool_sentiment_peak_and_previous_period():
    answer = data_answer([step("entity_trend", **TREND_RESULT)])
    assert "**1.072 berita**" in answer
    assert "**Netral**" in answer
    assert "Netral 554 (51,7%)" in answer
    assert "**205** pada 2026-10-01" in answer
    assert "2026-09-17 sampai 2026-09-30" in answer
    assert "**42,4%**" in answer
    assert "Sentiment labels are estimates" in answer


def test_outside_coverage_shows_dates_without_inventing_a_count():
    answer = data_answer([step("entity_trend", data_available=False,
                               asked_period={"start": "2026-12-01", "end": "2026-12-31"},
                               data_covers={"start": "2026-09-01", "end": "2026-10-14"})])
    assert "tidak tersedia untuk 2026-12-01 sampai 2026-12-31" in answer
    assert "Cakupan data 2026-09-01 sampai 2026-10-14" in answer
    assert "0 berita" not in answer
    assert "Puncak" not in answer


def test_zero_in_coverage_is_preserved_and_no_peak_is_invented():
    answer = data_answer([step("news_recap", data_available=True, keyword="banjir", total=0,
                               trend={"points": [{"start": "2026-10-13", "end": "2026-10-13", "total": 0}]})])
    assert "**0 berita**" in answer
    assert "Puncak" not in answer
    assert "Sentimen terbanyak" not in answer


def test_plain_chat_and_report_or_review_only_keep_the_model_answer():
    assert data_answer([]) == ""
    assert data_answer([step("report_status", status="ready")]) == ""
    assert data_answer([step("get_analyst_final_review", state="approved")]) == ""


@pytest.mark.parametrize("model", ["Qwen3.6-27B", "Torcons-Pax"])
@pytest.mark.parametrize("capped", [False, True])
def test_streamlit_shows_and_stores_tool_facts_when_the_model_final_is_wrong(monkeypatch, model, capped):
    app_test = pytest.importorskip("streamlit.testing.v1").AppTest
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setenv("TORCONS_BASE_URL", "https://example.test/v1")
    spec = {"type": "function", "function": {"name": "entity_trend", "parameters": {}}}
    result = TREND_RESULT.copy()
    warning = "Rentang dipotong ke 31 hari terakhir, 2026-09-14 sampai 2026-10-14"
    if capped:
        result.update(start_date="2026-09-14", period_limit={"max_days": 31},
                      must_tell_user=[warning, *TREND_RESULT["must_tell_user"]])
    monkeypatch.setattr(agent, "group_tools", lambda *_: ([spec], {"entity_trend": "fixture"}))
    monkeypatch.setattr(agent, "routed_caller", lambda *_: lambda *_: (json.dumps(result), False))

    def fake_chat(profile):
        assert profile.label == model

        def reply(messages, tools):
            assert tools == [spec]
            if messages[-1]["role"] == "tool":
                return {"content": "Positif dominan. Total 220 berita."}
            return {"tool_calls": [{"id": "trend", "function": {"name": "entity_trend", "arguments": "{}"}}]}

        return reply

    monkeypatch.setattr(agent, "openai_chat", fake_chat)
    path = Path(__file__).resolve().parents[1] / "apps/streamlit/app.py"
    app = app_test.from_file(str(path)).run()
    app.selectbox[0].select(model).run()
    app.session_state["tool:Social Listening"] = True
    app.chat_input[0].set_value("Bagaimana tren berita tentang Prabowo?").run()
    assert not app.exception
    visible = "\n".join(item.value for item in app.markdown)
    assert "**1.072 berita**" in visible and "**Netral**" in visible
    assert "Positif dominan" not in visible and "220 berita" not in visible
    if capped:
        assert visible.index(warning) < visible.index("**1.072 berita**")
    expected = data_answer([step("entity_trend", **result)])
    assert app.session_state["chat"]["history"][-1]["content"] == expected

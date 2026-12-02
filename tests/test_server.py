import asyncio
import io
import json
from datetime import date
from pathlib import Path

import pytest
from mcp import Client

from apps.streamlit.answers import data_answer
from slmcp.adapters.base import Adapter, QueryError, filter_posts
from slmcp.config import parse_config
from slmcp.schema import from_dict
from slmcp.server import build_server, check_keyword, main, setup_logging

ROOT = Path(__file__).parent.parent
SAMPLE = ROOT / "examples" / "posts_sample.csv"


def server_and_log(today="2026-11-10", **settings):
    source = {"adapter": "csv", "path": str(SAMPLE), "sentiment_labels": "model"}
    config = parse_config({"data_source": source, "today": today,
                           "model": {"endpoint": "http://localhost:8000/v1", "name": "m"}, **settings})
    stream = io.StringIO()
    setup_logging(stream)
    return build_server(config), stream


def call(server, name, args):
    async def go():
        async with Client(server) as client:
            result = await client.call_tool(name, args)
            return result.is_error, json.loads(result.content[0].text)
    return asyncio.run(go())


def log_lines(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_lists_the_tools_with_instructions_and_a_small_schema():
    server, _ = server_and_log()

    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools
    tools = asyncio.run(go())
    names = ["compare_keywords", "detect_spikes", "entity_trend", "news_recap", "social_recap"]
    assert sorted(t.name for t in tools) == names
    for t in tools:
        first = "keywords" if t.name == "compare_keywords" else "keyword"
        assert t.input_schema["required"] == [first]
        extra = {"source"} if t.name in ("detect_spikes", "compare_keywords", "entity_trend") else set()
        assert set(t.input_schema["properties"]) == {first, "period", "start_date", "end_date"} | extra
        assert "must_tell_user" in t.description
        assert 'pass the word (e.g. period="minggu lalu"), not dates' in t.description
        assert "data_available false" in t.description
        assert "do not answer with another period" in t.description
        assert "Today is" not in t.description and "2026-" not in t.description  # no computed dates
    size = len(json.dumps([t.model_dump(mode="json", exclude_none=True) for t in tools], ensure_ascii=False))
    # chars / 4 as a token estimate: 672 for the two recap tools, 986 with detect_spikes (S1-1),
    # 1,305 with compare_keywords (S1-2), 1,621 with entity_trend (S1-3), 1,653 with clearer tool choice
    # wording after the S1-5 Qwen run
    assert size // 4 < 1700  # the whole tool list stays small (chars / 4 as a token estimate)


def test_must_tell_user_comes_first_and_repeats_the_warnings_as_sentences():
    server, _ = server_and_log()
    _, result = call(server, "news_recap", {"keyword": "jalur sepeda", "start_date": "2026-11-01",
                                            "end_date": "2026-11-09"})
    assert list(result)[:2] == ["must_tell_user", "data_available"] and result["data_available"] is True
    assert len(result["must_tell_user"]) == len(result["data_warnings"]) > 0
    for line, warning in zip(result["must_tell_user"], result["data_warnings"], strict=True):
        assert line[0].isupper() and line.endswith(".") and line[1:-1] == warning[1:]


def test_period_word_through_mcp_is_resolved_in_code_and_logged():
    server, stream = server_and_log(today="2026-11-10")  # Tuesday; data covers 1-9 Nov
    _, result = call(server, "news_recap", {"keyword": "banjir", "period": "kemarin"})
    assert result["data_available"] and result["period"] == "kemarin"
    assert (result["start_date"], result["end_date"]) == ("2026-11-09", "2026-11-09")
    _, result = call(server, "news_recap", {"keyword": "banjir", "period": "last week"})
    assert (result["start_date"], result["end_date"]) == ("2026-11-02", "2026-11-08")
    lines = log_lines(stream)
    assert lines[0]["args"] == {"keyword": "banjir", "period": "kemarin", "start_date": None,
                                "end_date": None}


def test_out_of_range_through_mcp_is_no_data_and_logged():
    server, stream = server_and_log(today="2026-11-10")
    # hari ini = 10 Nov: no data
    is_error, result = call(server, "news_recap", {"keyword": "banjir", "period": "hari ini"})
    assert not is_error and result["data_available"] is False and "total" not in result
    assert result["must_tell_user"] == [
        "There is no data for 10 Nov 2026. The data covers 1–9 Nov 2026 only."]
    [line] = log_lines(stream)
    assert line["error"] == "no_data" and line["result_count"] is None


def test_news_recap_through_mcp_and_one_log_line_without_post_text():
    server, stream = server_and_log()
    is_error, result = call(server, "news_recap", {"keyword": "jalur sepeda", "start_date": "2026-11-01",
                                                   "end_date": "2026-11-09"})
    assert not is_error and result["total"] > 0 and result["today"] == "2026-11-10"
    assert round(sum(result["sentiment_total"]["pct"].values()), 1) == 100.0
    assert any("rough model output" in w for w in result["data_warnings"])
    [line] = log_lines(stream)
    assert line["tool"] == "news_recap" and line["result_count"] == result["total"] and line["error"] is None
    assert set(line) == {"time", "tool", "args", "duration_ms", "result_count", "error"}
    assert "Jalur sepeda" not in stream.getvalue()  # no post text in the log


def test_social_recap_through_mcp_has_top_posts():
    server, _ = server_and_log()
    _, result = call(server, "social_recap", {"keyword": "banjir", "start_date": "2026-11-01",
                                              "end_date": "2026-11-09"})
    assert result["total"] > 0 and "news" not in [p["name"] for p in result["top_platforms"]]
    assert result["top_posts"]


@pytest.mark.parametrize("args, error, error_class", [
    ({"keyword": "", "start_date": "2026-11-01", "end_date": "2026-11-09"}, "keyword: empty", "bad_keyword"),
    ({"keyword": "bagaimana sentimen berita banjir minggu lalu", "start_date": "2026-11-01",
      "end_date": "2026-11-09"}, "too long", "bad_keyword"),
    ({"keyword": "banjir", "start_date": "minggu kemarin", "end_date": "2026-11-09"}, "YYYY-MM-DD",
     "bad_request"),
    ({"keyword": "banjir", "period": "lusa"}, "not known", "bad_request"),
    ({"keyword": "banjir"}, "give a period word", "bad_request"),
    ({"keyword": "banjir", "start_date": "2026-11-09", "end_date": "2026-11-01"}, "after end", "bad_request"),
])
def test_bad_calls_return_a_clear_error_and_are_logged(args, error, error_class):
    server, stream = server_and_log()
    _, result = call(server, "news_recap", args)
    assert error in result["error"]
    assert "relative_dates" not in result  # no list of other dates to pick from
    [line] = log_lines(stream)
    assert line["error"] == error_class and line["result_count"] is None


@pytest.fixture
def recording_adapter(monkeypatch):
    class RecordingAdapter(Adapter):
        def __init__(self):
            self.windows = []
            self.rows = [from_dict({"date": day + "T10:00:00+07:00", "text": "banjir dan gempa",
                                    "source": "Sample", "platform": platform, "url": "https://example.com/1"})
                         for day in ("2026-09-14", "2026-09-15", "2026-10-15")
                         for platform in ("news", "facebook")]

        def _search(self, keyword, start, end):
            self.windows.append((start, end))
            return filter_posts(self.rows, keyword, start, end)

    adapter = RecordingAdapter()
    monkeypatch.setattr("slmcp.server.build_adapter", lambda _config: adapter)
    return adapter


@pytest.mark.parametrize(("tool", "expected_windows"), [
    ("news_recap", [("2026-09-15", "2026-10-15")]),
    ("social_recap", [("2026-09-15", "2026-10-15")]),
    ("compare_keywords", [("2026-09-15", "2026-10-15")] * 2),
    ("detect_spikes", [("2026-09-08", "2026-10-15")]),
    ("entity_trend", [("2026-09-15", "2026-10-15"), ("2026-08-15", "2026-09-14")]),
])
def test_analysis_limit_shows_applied_range_and_keeps_lookback(recording_adapter, tool, expected_windows):
    server, stream = server_and_log(today="2026-10-15", max_analysis_days=31)
    query = {"keywords": ["banjir", "gempa"]} if tool == "compare_keywords" else {"keyword": "banjir"}
    args = {**query, "start_date": "2026-09-01", "end_date": "2026-10-15"}
    is_error, result = call(server, tool, args)
    assert not is_error and result["data_available"]
    assert list(result)[0] == "must_tell_user"
    assert result["period_limit"] == {
        "max_days": 31, "requested": {"start": "2026-09-01", "end": "2026-10-15"},
        "applied": {"start": "2026-09-15", "end": "2026-10-15"},
    }
    assert (result["start_date"], result["end_date"]) == ("2026-09-15", "2026-10-15")
    assert recording_adapter.windows == [(date.fromisoformat(a), date.fromisoformat(b))
                                         for a, b in expected_windows]
    if tool == "compare_keywords":
        assert [entry["total"] for entry in result["per_keyword"]] == [2, 2]
    else:
        assert result["total"] == 2
    if tool == "entity_trend":
        assert result["change"]["previous_total"] == 1
    warning = "Rentang 2026-09-01 sampai 2026-10-15 dipotong ke 31 hari terakhir"
    assert result["must_tell_user"][0].startswith(warning)
    assert data_answer([{"name": tool, "result": result}]).startswith(warning)
    assert log_lines(stream)[0]["args"]["start_date"] == "2026-09-01"


def test_analysis_limit_preserves_exact_limit_and_unconfigured_results(recording_adapter):
    args = {"keyword": "banjir", "start_date": "2026-09-15", "end_date": "2026-10-15"}
    limited, _ = server_and_log(today="2026-10-15", max_analysis_days=31)
    baseline, _ = server_and_log(today="2026-10-15")
    assert call(limited, "news_recap", args) == call(baseline, "news_recap", args)
    _, broader = call(baseline, "news_recap", {**args, "start_date": "2026-09-01"})
    assert broader["total"] == 3 and "period_limit" not in broader


def test_analysis_limit_resolves_relative_dates_against_source_today(recording_adapter):
    server, _ = server_and_log(today="2026-10-15", max_analysis_days=3)
    _, result = call(server, "news_recap", {"keyword": "banjir", "period": "bulan lalu"})
    assert result["period_limit"]["requested"] == {"start": "2026-09-01", "end": "2026-09-30"}
    assert (result["start_date"], result["end_date"]) == ("2026-09-28", "2026-09-30")


def test_analysis_limit_keeps_future_ranges_invalid(recording_adapter):
    server, _ = server_and_log(today="2026-10-15", max_analysis_days=31)
    _, result = call(server, "news_recap", {"keyword": "banjir", "start_date": "2026-09-01",
                                           "end_date": "2026-10-16"})
    assert "in the future" in result["error"] and not recording_adapter.windows
    assert "period_limit" not in result


def test_analysis_limit_still_warns_if_the_limited_query_fails(recording_adapter, monkeypatch):
    def over_row_limit(*_):
        raise QueryError("The result exceeds the row cap. Use a shorter period.")

    monkeypatch.setattr(recording_adapter, "_search", over_row_limit)
    server, _ = server_and_log(today="2026-10-15", max_analysis_days=31)
    _, result = call(server, "news_recap", {"keyword": "banjir", "start_date": "2026-09-01",
                                           "end_date": "2026-10-15"})
    assert "exceeds the row cap" in result["error"] and "total" not in result
    answer = data_answer([{"name": "news_recap", "result": result}])
    assert "dipotong ke 31 hari" in answer and "Use a shorter period" in answer and "belum tersedia" in answer
    _, exact = call(server, "news_recap", {"keyword": "banjir", "start_date": "2026-10-01",
                                          "end_date": "2026-10-15"})
    assert "period_limit" not in exact and "total" not in exact
    assert "Use a shorter period" in data_answer([{"name": "news_recap", "result": exact}])


def test_check_keyword():
    assert check_keyword("banjir") is None and check_keyword("harga beras") is None
    assert "empty" in check_keyword("   ")


def test_entry_point_needs_a_config():
    with pytest.raises(SystemExit):
        main([])

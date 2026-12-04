"""The adapter declares what a news post's text holds; the news warning follows that declaration."""
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

import slmcp.report as report
from slmcp.adapters.base import NEWS_TEXT_NOTES, news_text_note, news_text_of
from slmcp.adapters.memory import MemoryAdapter
from slmcp.compare import compare_keywords
from slmcp.config import load_config
from slmcp.recap import news_recap, social_recap
from slmcp.report import FrozenNews, freeze_report_inputs
from slmcp.scheduler import ScheduledFile
from slmcp.schema import from_dict
from slmcp.spikes import detect_spikes
from slmcp.trend import entity_trend

TODAY = date(2026, 10, 21)
HEADLINE = "source is news headlines only (no article text, no social media)"
FULL = "source is full news article text (no social media)"


def posts():
    rows = []
    for i in range(20):
        day = date(2026, 10, 1) + timedelta(days=i)
        for n in range(1 + (i == 18) * 9):
            rows.append(from_dict({"date": f"{day}T09:{n:02d}:00+07:00", "text": f"Banjir dan gempa hari {i}",
                                   "source": "Media A", "platform": "news", "url": f"https://example.com/{i}/{n}",
                                   "sentiment": "negative"}))
    rows.append(from_dict({"date": "2026-10-05T09:00:00+07:00", "text": "Banjir lagi", "source": "@akun",
                           "platform": "twitter", "url": "https://example.com/s", "sentiment": None}))
    return rows


class FullText(MemoryAdapter):
    news_text = "full"


def news_warnings(adapter):
    """The data warnings of every news tool for the same adapter."""
    args = {"start_date": "2026-10-10", "end_date": "2026-10-20", "today": TODAY}
    results = [
        news_recap(adapter, "banjir", **args),
        compare_keywords(adapter, ["banjir", "gempa"], **args),
        detect_spikes(adapter, "banjir", **args),
        entity_trend(adapter, "banjir", **args),
    ]
    assert all(r.get("data_available") for r in results), results
    return [r["data_warnings"] for r in results]


def test_adapters_declare_headline_by_default_so_existing_output_is_unchanged():
    adapter = MemoryAdapter(posts())
    assert adapter.news_text == "headline" and news_text_of(adapter) == "headline"
    for warnings in news_warnings(adapter):
        assert HEADLINE in warnings and FULL not in warnings


def test_full_text_adapter_gets_the_full_text_note_in_every_news_tool():
    for warnings in news_warnings(FullText(posts())):
        assert FULL in warnings
        assert not any("headlines only" in w for w in warnings)


def test_social_results_carry_no_news_text_note():
    for adapter in (MemoryAdapter(posts()), FullText(posts())):
        warnings = social_recap(adapter, "banjir", "2026-10-01", "2026-10-20", today=TODAY)["data_warnings"]
        assert HEADLINE not in warnings and FULL not in warnings


def test_adapters_without_the_attribute_count_as_headline():
    class Old:
        pass
    assert news_text_of(Old()) == "headline"


def test_unknown_news_text_is_refused():
    assert news_text_note() == HEADLINE and news_text_note("full") == FULL
    assert sorted(NEWS_TEXT_NOTES) == ["full", "headline"]
    for bad in ("article", None, ["full"]):
        with pytest.raises(ValueError, match="news_text must be one of"):
            news_text_note(bad)
    adapter = MemoryAdapter(posts())
    adapter.news_text = "article"
    with pytest.raises(ValueError):
        news_recap(adapter, "banjir", "2026-10-10", "2026-10-20", today=TODAY)


def test_wrappers_keep_the_declared_kind():
    assert ScheduledFile(FullText(posts())).news_text == "full"
    assert ScheduledFile(MemoryAdapter(posts())).news_text == "headline"
    assert FrozenNews([], None).news_text == "headline"
    assert FrozenNews([], None, "full").news_text == "full"


def test_report_inputs_are_frozen_with_the_source_news_text(monkeypatch):
    seen = []
    monkeypatch.setattr(report, "build_report_inputs", lambda adapter, *a, **k: seen.append(adapter) or {})
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    config = replace(load_config(example), today="2026-10-21")
    for adapter, expected in ((FullText(posts()), "full"), (MemoryAdapter(posts()), "headline")):
        freeze_report_inputs(adapter, config, "banjir", "2026-10-11", "2026-10-20", snapshot="Example data")
        assert seen[-1].news_text == expected

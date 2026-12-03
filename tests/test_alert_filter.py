from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from slmcp.alert_filter import AlertFilterStore, AlertPolicy, load_alert_policy, measure_peak, reconcile
from slmcp.config import ConfigError
from slmcp.schema import Post

MONDAY = date(2026, 9, 7)


def candidate(topic, day, *, kind="volume", count=20, score=6.0, **stats):
    return {
        "job_id": f"{topic}-{day}",
        "topic": topic,
        "data_kind": "news",
        "coverage": "complete",
        "candidate": {
            "kind": kind,
            "date": day.isoformat(),
            "count": count,
            "z": score,
            "spread": 2.0,
            "ratio_to_median": count / 5,
            "baseline_median": 5,
            "filter_evidence": {
                "observed_count": count,
                "relevant_count": count,
                "distinct_sources": 3,
                "negative_share": 0.65,
                **stats,
            },
        },
    }


def verdicts(rows):
    return {row["topic"]: (row["state"], row["layers"]) for row in rows}


def test_uses_whole_words_and_excludes_configured_context():
    now = datetime(2026, 9, 7, tzinfo=UTC)
    posts = [
        Post(now, text, name, "news", f"https://example.org/{name}", sentiment="negative")
        for text, name in (
            ("OTT oleh KPK", "a"),
            ("Elkan Baggott bermain", "b"),
            ("Tottenham dan istilah OTT", "c"),
        )
    ]
    stats = measure_peak(posts, "ott", ["tottenham"])
    assert (
        stats["volume"]
        == stats["negative"]
        == {
            "observed_count": 2,
            "relevant_count": 1,
            "distinct_sources": 1,
            "negative_share": 1.0,
            "excluded_context": ["tottenham"],
        }
    )
    assert "https://" not in repr(stats)


def test_explains_relevance_and_materiality_holds():
    policy = AlertPolicy(min_distinct_sources=2, excluded_context={"ott": ["tottenham"]})
    missing_evidence = candidate("unavailable", MONDAY)
    del missing_evidence["candidate"]["filter_evidence"]
    rows = verdicts(
        reconcile(
            [
                candidate("ott", MONDAY, relevant_count=0, excluded_context=["tottenham"]),
                candidate("smaller", MONDAY, count=5, distinct_sources=1),
                candidate("reduced", MONDAY, relevant_count=10, score=12),
                candidate("negative", MONDAY, kind="negative", negative_share=0.05),
                candidate("eligible", MONDAY),
                missing_evidence,
            ],
            [],
            {},
            MONDAY,
            policy,
        )
    )
    assert rows["ott"][1]["relevance"]["reason"] == "insufficient_relevant_context"
    assert rows["ott"][1]["economy"]["state"] == "not_run"
    assert rows["unavailable"][1]["relevance"]["reason"] == "peak_evidence_missing_or_changed"
    smaller = rows["smaller"][1]["materiality"]
    assert smaller["reason"] == "below_materiality_threshold"
    assert {name for name, metric in smaller["checks"].items() if not metric["passed"]} == {
        "distinct_sources",
        "ratio_to_median",
    }
    reduced = rows["reduced"][1]["materiality"]
    assert not reduced["urgent"] and reduced["checks"]["robust_z"]["value"] == 2.5
    assert rows["negative"][1]["materiality"]["checks"]["negative_share"]["passed"] is False
    assert all(layer["state"] == "pass" for layer in rows["eligible"][1].values())


def test_economic_rank_caps_and_episode_merging():
    policy = AlertPolicy(max_per_day=1, max_per_topic_week=1)
    before = reconcile(
        [
            candidate("b", MONDAY, score=4),
            candidate("a", MONDAY, score=7),
            candidate("a", MONDAY, kind="negative", count=12, score=6),
        ],
        [],
        {},
        MONDAY,
        policy,
    )
    reasons = {row["candidate"]["kind"] + row["topic"]: row["layers"]["economy"] for row in before}
    assert reasons["volumea"]["reason"] == "within_budget"
    assert reasons["negativea"]["reason"] == "merged_into_event"
    assert reasons["negativea"]["event_id"] == before[0]["event_id"]
    assert reasons["volumeb"]["reason"] == "daily_budget"

    thursday = MONDAY + timedelta(days=3)
    weekly = reconcile([candidate("a", thursday)], before, {}, thursday, policy)
    assert weekly[0]["layers"]["economy"]["reason"] == "weekly_topic_budget"
    urgent = reconcile(
        [candidate("a", thursday, score=12), candidate("b", thursday, score=11)], before, {}, thursday, policy
    )
    assert [row["layers"]["economy"]["reason"] for row in urgent] == ["urgent_budget_override"] * 2
    next_monday = MONDAY + timedelta(days=7)
    reset = reconcile([candidate("a", next_monday)], before, {}, next_monday, policy)
    assert reset[0]["state"] == "pass"


def test_confirmed_gap_merges_across_topics_and_unknown_waits():
    alert = {"kind": "data_missing", "date": MONDAY.isoformat()}
    rows = reconcile(
        [
            {**candidate("a", MONDAY), "coverage": "missing", "candidate": alert},
            {**candidate("b", MONDAY), "coverage": "missing", "candidate": alert},
            {**candidate("c", MONDAY), "coverage": "unknown", "candidate": alert},
        ],
        [],
        {},
        MONDAY,
        AlertPolicy(),
    )
    by_topic = verdicts(rows)
    assert by_topic["a"][1]["materiality"]["reason"] == "confirmed_coverage_gap"
    assert by_topic["b"][1]["economy"]["reason"] == "merged_into_event"
    assert by_topic["c"][1]["relevance"]["reason"] == "coverage_unconfirmed"


def test_persisted_batch_and_confirmed_delivery_cooldown(tmp_path):
    initial = [candidate("a", MONDAY)]
    policy = AlertPolicy(merge_gap_days=0)
    store = AlertFilterStore(tmp_path)
    first = store.decide("source-a", "pilot", MONDAY, initial, policy)
    event = first[0]["event_id"]
    assert store.decide("source-a", "pilot", MONDAY, initial, policy) == first
    with pytest.raises(ValueError, match="requires an accepted event"):
        store.record_delivery("source-b", "pilot", event, MONDAY)
    store.record_delivery("source-a", "pilot", event, MONDAY)
    store.record_delivery("source-a", "pilot", event, MONDAY)
    tomorrow = MONDAY + timedelta(days=1)
    restart = AlertFilterStore(tmp_path)
    held = restart.decide("source-a", "pilot", tomorrow, [candidate("a", tomorrow, score=12)], policy)
    assert held[0]["layers"]["economy"]["reason"] == "delivery_cooldown"
    assert (
        restart.decide("source-b", "pilot", tomorrow, [candidate("a", tomorrow)], policy)[0]["state"]
        == "pass"
    )
    with pytest.raises(ConfigError, match="inputs changed"):
        restart.decide("source-a", "pilot", MONDAY, initial, replace(policy, min_z=7))
    assert len(list(restart.traces.glob("*.json"))) == 3


@pytest.mark.parametrize(
    "invalid",
    [{"min_negative_share": 2}, {"cooldown_days": True}, {"excluded_context": {"unwatched": ["example"]}}],
)
def test_rejects_invalid_policy(invalid):
    with pytest.raises(ConfigError, match="profile.alert_filter"):
        load_alert_policy(invalid, ["ott"])

"""Filter scheduled alert candidates and persist the reasons for each decision."""

import hashlib
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass, field, fields
from datetime import date, timedelta

from slmcp.config import ConfigError
from slmcp.orchestrator import write_json
from slmcp.spikes import whole_word


@dataclass(frozen=True)
class AlertPolicy:
    min_relevant_share: float = 0.5
    min_count: int = 3
    min_zero_baseline_count: int = 10
    min_z: float = 3.0
    min_ratio: float = 2.0
    min_distinct_sources: int = 1
    min_negative_share: float = 0.25
    max_per_day: int = 2
    max_per_topic_week: int = 2
    merge_gap_days: int = 1
    cooldown_days: int = 3
    urgent_z: float = 8.0
    excluded_context: dict = field(default_factory=dict)


def load_alert_policy(raw, topics):
    if raw is None:
        return None
    names = {entry.name for entry in fields(AlertPolicy)}
    if not isinstance(raw, dict) or not raw.keys() <= names:
        raise ConfigError("profile.alert_filter: use valid alert filter settings")
    policy = AlertPolicy(**raw)
    defaults = AlertPolicy()
    for name, value in asdict(policy).items():
        if name == "excluded_context":
            continue
        default = getattr(defaults, name)
        if isinstance(default, int):
            valid = type(value) is int and value >= (0 if name.endswith("_days") else 1)
        else:
            valid = type(value) in (int, float) and value >= 0
            if isinstance(value, float):
                valid = valid and math.isfinite(value)
            if name.endswith("_share"):
                valid = valid and value <= 1
        if not valid:
            raise ConfigError(f"profile.alert_filter.{name}: invalid threshold")
    if policy.min_zero_baseline_count < policy.min_count or policy.urgent_z < policy.min_z:
        raise ConfigError("profile.alert_filter: zero-baseline and urgent thresholds must meet the minimum")
    terms = policy.excluded_context
    if not isinstance(terms, dict) or not terms.keys() <= set(topics):
        raise ConfigError("profile.alert_filter.excluded_context: use watchlist topics")
    for phrases in terms.values():
        if not isinstance(phrases, list) or not all(isinstance(p, str) and p.strip() for p in phrases):
            raise ConfigError("profile.alert_filter.excluded_context: use lists of whole words or phrases")
    return policy


def measure_peak(posts, topic, excluded):
    """Compute counts and shares from matching peak rows without recording account identities."""
    match = whole_word(topic)
    exclusions = tuple(whole_word(phrase) for phrase in excluded)
    observed, relevant = [], []
    for post in posts:
        text = " ".join(post.text.lower().split())
        if match.search(text):
            observed.append(post)
            if not any(pattern.search(text) for pattern in exclusions):
                relevant.append(post)
    negative = sum(post.sentiment == "negative" for post in relevant)
    share = round(negative / len(relevant), 6) if relevant else None
    return {
        kind: {
            "observed_count": len(raw),
            "relevant_count": len(qualified),
            "distinct_sources": len({post.source for post in qualified}),
            "negative_share": share,
            "excluded_context": list(excluded),
        }
        for kind, raw, qualified in (
            ("volume", observed, relevant),
            (
                "negative",
                [p for p in observed if p.sentiment == "negative"],
                [p for p in relevant if p.sentiment == "negative"],
            ),
        )
    }


def stable_id(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def layer(passed, reason, **evidence):
    return {"state": "pass" if passed else "held", "reason": reason, **evidence}


def relevance(item, policy):
    alert = item["candidate"]
    if alert["kind"] == "data_missing":
        confirmed = item["coverage"] in ("missing", "no_recent_coverage")
        return layer(
            confirmed,
            "coverage_checked" if confirmed else "coverage_unconfirmed",
            coverage=item["coverage"],
        )
    stats = alert.get("filter_evidence")
    if (
        not stats
        or stats["observed_count"] != alert["count"]
        or not stats["observed_count"]
        or stats.get("excluded_context", []) != policy.excluded_context.get(item["topic"], [])
    ):
        return layer(False, "peak_evidence_missing_or_changed")
    share = stats["relevant_count"] / stats["observed_count"]
    passed = stats["relevant_count"] > 0 and share >= policy.min_relevant_share
    return layer(
        passed,
        "whole_word_context_matched" if passed else "insufficient_relevant_context",
        matched=stats["relevant_count"],
        observed=stats["observed_count"],
        required_share=policy.min_relevant_share,
    )


def materiality(alert, policy):
    if alert["kind"] == "data_missing":
        return layer(True, "confirmed_coverage_gap", urgent=False)
    stats = alert["filter_evidence"]
    baseline = alert["baseline_median"]
    count = policy.min_count if baseline else policy.min_zero_baseline_count
    relevant = stats["relevant_count"]
    score, ratio = alert["z"], alert["ratio_to_median"]
    if relevant != alert["count"]:
        spread = alert.get("spread")
        score = round(min(score, (relevant - baseline) / spread), 2) if spread else None
        ratio = round(relevant / baseline, 2) if baseline else None
    thresholds = {
        "relevant_count": (relevant, count),
        "robust_z": (score, policy.min_z),
        "distinct_sources": (stats["distinct_sources"], policy.min_distinct_sources),
    }
    if baseline:
        thresholds["ratio_to_median"] = (ratio, policy.min_ratio)
    if alert["kind"] == "negative":
        thresholds["negative_share"] = (stats["negative_share"], policy.min_negative_share)
    checks = {
        name: {"value": value, "minimum": limit, "passed": value is not None and value >= limit}
        for name, (value, limit) in thresholds.items()
    }
    passed = all(check["passed"] for check in checks.values())
    return layer(
        passed,
        "thresholds_met" if passed else "below_materiality_threshold",
        checks=checks,
        urgent=passed and score >= policy.urgent_z,
    )


def reconcile(candidates, prior, deliveries, day, policy):
    """Rank candidates, apply each layer in order, and keep held candidates in the audit."""
    week = day - timedelta(days=day.weekday())
    by_topic = Counter(
        row["topic"] for row in prior if row["state"] == "pass" and date.fromisoformat(row["date"]) >= week
    )
    episodes = {row["group"]: row for row in prior if row["event_id"]}
    decisions = []
    for item in candidates:
        alert = item["candidate"]
        topic, kind = item["topic"], alert["kind"]
        group = stable_id([item["data_kind"], "coverage" if kind == "data_missing" else ["spike", topic]])
        first = relevance(item, policy)
        skipped = {"state": "not_run", "reason": "held_by_previous_layer"}
        second = materiality(alert, policy) if first["state"] == "pass" else skipped
        decisions.append(
            {
                **item,
                "id": stable_id([item["job_id"], kind, alert["date"]]),
                "date": day.isoformat(),
                "group": group,
                "event_id": None,
                "state": "held",
                "layers": {"relevance": first, "materiality": second, "economy": skipped},
            }
        )

    def rank(row):
        metrics = row["layers"]["materiality"]
        checks = metrics.get("checks", {})
        score = checks.get("robust_z", {}).get("value") or 0
        count = checks.get("relevant_count", {}).get("value") or 0
        return not metrics.get("urgent", False), -score, -count, row["topic"], row["id"]

    ranked = sorted(decisions, key=rank)
    used = 0
    for row in ranked:
        if row["layers"]["materiality"]["state"] != "pass":
            continue
        group, topic = row["group"], row["topic"]
        latest = episodes.get(group)
        delivered = deliveries.get(group)
        urgent = row["layers"]["materiality"]["urgent"]
        if delivered and (day - delivered).days < policy.cooldown_days:
            economy = layer(
                False,
                "delivery_cooldown",
                delivered_on=delivered.isoformat(),
                cooldown_days=policy.cooldown_days,
            )
        elif latest and (day - date.fromisoformat(latest["date"])).days <= policy.merge_gap_days:
            row["event_id"] = latest["event_id"]
            episodes[group] = row
            economy = layer(False, "merged_into_event", event_id=row["event_id"])
        elif not urgent and used >= policy.max_per_day:
            economy = layer(False, "daily_budget", used=used, limit=policy.max_per_day)
        elif not urgent and by_topic[topic] >= policy.max_per_topic_week:
            economy = layer(
                False, "weekly_topic_budget", used=by_topic[topic], limit=policy.max_per_topic_week
            )
        else:
            reason = (
                "urgent_budget_override"
                if urgent and (used >= policy.max_per_day or by_topic[topic] >= policy.max_per_topic_week)
                else "within_budget"
            )
            economy = layer(
                True,
                reason,
                daily_used=used,
                daily_limit=policy.max_per_day,
                weekly_used=by_topic[topic],
                weekly_limit=policy.max_per_topic_week,
            )
            row.update(state="pass", event_id=row["id"])
            episodes[group] = row
            used += 1
            by_topic[topic] += 1
        row["layers"]["economy"] = economy
    return ranked


class AlertFilterStore:
    """Serialize whole profile/day batches so retries share one budget and one trace."""

    def __init__(self, root):
        self.path = root / "alert-filter.sqlite3"
        self.traces = root / "alert-traces"
        self.traces.mkdir(mode=0o700, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS batches (
                    source TEXT, profile TEXT, day TEXT, fingerprint TEXT, decisions TEXT,
                    PRIMARY KEY (source, profile, day)
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    event_id TEXT PRIMARY KEY, source TEXT, profile TEXT, group_id TEXT, delivered TEXT
                );
            """)

    def decide(self, source, profile, day, candidates, policy):
        scope = (source, profile, day.isoformat())
        candidates = sorted(candidates, key=lambda row: (row["job_id"], row["candidate"]["kind"]))
        fingerprint = stable_id([candidates, asdict(policy)])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute(
                "SELECT fingerprint, decisions FROM batches WHERE source=? AND profile=? AND day=?", scope
            ).fetchone()
            if saved:
                if saved[0] != fingerprint:
                    raise ConfigError("Alert batch inputs changed. Use a fresh replay directory.")
                decisions = json.loads(saved[1])
            else:
                (latest,) = db.execute(
                    "SELECT MAX(day) FROM batches WHERE source=? AND profile=?", scope[:2]
                ).fetchone()
                if latest and latest > scope[2]:
                    raise ConfigError("Alert batches must run in date order. Use a fresh replay directory.")
                earliest = (day - timedelta(days=max(6, policy.merge_gap_days))).isoformat()
                rows = db.execute(
                    "SELECT decisions FROM batches WHERE source=? AND profile=? AND day>=? ORDER BY day",
                    (*scope[:2], earliest),
                ).fetchall()
                prior = [row for (body,) in rows for row in json.loads(body)]
                delivered = db.execute(
                    "SELECT group_id, MAX(delivered) FROM deliveries "
                    "WHERE source=? AND profile=? AND delivered<=? GROUP BY group_id",
                    scope,
                )
                dates = {group: date.fromisoformat(stamp) for group, stamp in delivered}
                decisions = reconcile(candidates, prior, dates, day, policy)
                db.execute(
                    "INSERT INTO batches VALUES (?, ?, ?, ?, ?)",
                    (*scope, fingerprint, json.dumps(decisions, ensure_ascii=False)),
                )
        # Commit first. A retry after interruption can write the trace from the committed decision.
        write_json(
            self.traces / f"{stable_id(scope)}.json",
            {
                "source": source,
                "profile": profile,
                "date": scope[2],
                "timezone": "Asia/Jakarta",
                "policy": asdict(policy),
                "decisions": decisions,
            },
        )
        return decisions

    def record_delivery(self, source, profile, event_id, day):
        """Record an event's confirmed delivery date for later cooldown checks."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT decisions FROM batches WHERE source=? AND profile=?", (source, profile))
            for (body,) in rows:
                for row in json.loads(body):
                    if row["id"] != event_id or row["state"] != "pass":
                        continue
                    if day < date.fromisoformat(row["date"]):
                        raise ValueError("Delivery precedes the alert")
                    db.execute(
                        "INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?, ?, ?)",
                        (event_id, source, profile, row["group"], day.isoformat()),
                    )
                    return
            raise ValueError("Delivery requires an accepted event in this profile")

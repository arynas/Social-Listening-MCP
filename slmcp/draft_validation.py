"""Compare scheduled drafts to frozen tool evidence before human approval."""

import json
from datetime import date

from slmcp.spikes import whole_word

REASONS = {
    "source_mismatch": "Source, topic, or draft type differs from the scheduled job.",
    "period_mismatch": "Dates or timezone differ from the verified WIB period.",
    "number_mismatch": "Figures differ from the verified tool output.",
    "unverified_link": "The draft changes links from the verified tool output.",
    "warning_mismatch": "Required warnings differ from the verified tool output.",
    "stale_data": "Source evidence ends before the requested period closes.",
    "outside_snapshot": "The scheduled period is outside the frozen source window.",
    "coverage_unverified": "The source or comparison baseline does not verify the claim.",
    "content_mismatch": "The draft contains unsupported or missing fields.",
    "report_checks_failed": "The rendered exports did not pass the report checker.",
    "artifact_integrity_mismatch": "The staged files differ from the checked report version.",
}


def decision(*findings):
    issues = [{"code": code, "field": field, "reason": REASONS[code]} for code, field in findings]
    return {
        "stage": "validation",
        "event": "decision",
        "status": "held" if issues else "pass",
        "issues": issues,
    }


def source_check(scope, coverage, data_through, *, health=False):
    if health:
        return (
            []
            if coverage in {"missing", "no_recent_coverage"}
            else [
                ("coverage_unverified", "coverage"),
            ]
        )
    try:
        through = date.fromisoformat(data_through)
    except (TypeError, ValueError):
        return [("coverage_unverified", "data_through")]
    if through < date.fromisoformat(scope["end"]):
        return [("stale_data", "data_through")]
    return [] if coverage == "complete" else [("coverage_unverified", "coverage")]


def same(left, right):
    # JSON keeps booleans distinct from numbers, unlike Python equality.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def compare(actual, expected, rules):
    return [(code, field) for field, code in rules if not same(actual.get(field), expected.get(field))]


def alert_evidence(scope, result, candidate):
    signal = candidate["candidate"]
    kind = signal["kind"]
    claims = {
        "scope": {**scope, "timezone": "Asia/Jakarta"},
        "kind": kind,
        "figures": {},
        "links": [],
        "warnings": result.get("warnings", []),
    }
    if kind == "data_missing":
        claims["warnings"] = ["Cakupan data untuk periode ini belum lengkap."]
    else:
        claims["figures"] = {
            key: check["value"] for key, check in candidate["layers"]["materiality"]["checks"].items()
        }
        exclusions = [whole_word(text) for text in signal["filter_evidence"]["excluded_context"]]
        claims["links"] = list(
            dict.fromkeys(
                sample["url"]
                for sample in signal["samples"]
                if not any(p.search(sample["text"].lower()) for p in exclusions)
            )
        )
    return claims


def validate_alert(draft, expected, result):
    scope = expected["scope"]
    findings = source_check(
        scope, result["coverage"], result.get("data_through"), health=expected["kind"] == "data_missing"
    )
    if not isinstance(draft, dict) or not isinstance(draft.get("scope"), dict):
        return decision(*findings, ("content_mismatch", "draft"))
    actual_scope = draft["scope"]
    dates = ("start", "end", "timezone")
    findings.extend(compare(actual_scope, scope, ((field, "period_mismatch") for field in dates)))
    if (
        not same(
            {k: v for k, v in actual_scope.items() if k not in dates},
            {k: v for k, v in scope.items() if k not in dates},
        )
        or draft.get("kind") != expected["kind"]
    ):
        findings.append(("source_mismatch", "scope"))
    findings.extend(
        compare(
            draft,
            expected,
            (("figures", "number_mismatch"), ("links", "unverified_link"), ("warnings", "warning_mismatch")),
        )
    )
    if draft.keys() != expected.keys():
        findings.append(("content_mismatch", "draft"))
    return decision(*findings)


def report_values(report):
    facts = report["facts"]
    stories = facts.get("top_stories", [])
    daily = facts.get("daily_trend", [])
    peak, change = facts.get("peak") or {}, facts.get("change") or {}
    dates = [
        [row["date"] for row in daily],
        peak.get("at"),
        change.get("previous_start"),
        change.get("previous_end"),
        [story["date"] for story in stories],
    ]
    numbers = {name: facts.get(name) for name in ("total", "sentiment", "platforms")}
    numbers.update(
        daily=[row["count"] for row in daily],
        peak=peak.get("count"),
        change=[change.get(name) for name in ("previous_total", "total_diff", "pct_change")],
    )
    numbers["stories"] = [[story["sources"], story["headlines"]] for story in stories]
    urls = [story["url"] for story in stories]
    if credit := report.get("source_credit"):
        urls.append(credit["url"])
    return dates, numbers, urls


def validate_report(draft, expected, scope, coverage, data_through):
    findings = source_check(scope, coverage, data_through)
    verified_query = {
        "keyword": scope["topic"],
        "start_date": scope["start"],
        "end_date": scope["end"],
        "timezone": "Asia/Jakarta",
        "snapshot": scope["source"],
    }
    try:
        query = draft["query"]
        dates, figures, urls = report_values(draft)
        trusted_dates, trusted_figures, trusted_urls = report_values(expected)
        findings.extend(
            compare(
                query,
                verified_query,
                (
                    ("start_date", "period_mismatch"),
                    ("end_date", "period_mismatch"),
                    ("timezone", "period_mismatch"),
                    ("snapshot", "source_mismatch"),
                    ("keyword", "source_mismatch"),
                ),
            )
        )
        if query.get("source", "news") != scope["kind"]:
            findings.append(("source_mismatch", "query.source"))
    except (AttributeError, KeyError, TypeError):
        return decision(*findings, ("content_mismatch", "report-inputs"))
    if dates != trusted_dates:
        findings.append(("period_mismatch", "facts.dates"))
    if not same(figures, trusted_figures):
        findings.append(("number_mismatch", "facts"))
    if urls != trusted_urls:
        findings.append(("unverified_link", "facts.links"))
    if not same(draft.get("warnings"), expected["warnings"]):
        findings.append(("warning_mismatch", "warnings"))
    if not findings and not same(draft, expected):
        findings.append(("content_mismatch", "report-inputs"))
    return decision(*findings)

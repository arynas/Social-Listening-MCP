"""Aggregate a frozen social report without retaining account names, excerpts or URLs."""

from collections import Counter, defaultdict
from datetime import timedelta

from slmcp.recap import sentiment_total

SOCIAL_OUTLINE = (
    ("Cakupan media sosial", ("query", "warnings")),
    ("Volume postingan dan tren harian", ("facts.total", "facts.daily_trend", "facts.peak", "facts.change")),
    ("Sentimen dan engagement per platform", ("facts.sentiment", "facts.platforms")),
    ("Batasan data", ("warnings",)),
)
SOCIAL_NOTES = [
    "Volume mengukur postingan yang tercatat selama periode laporan.",
    "Sentimen merangkum label pada postingan yang tercatat.",
    "Engagement memakai metrik masing-masing platform.",
]


def social_report_inputs(rows, recorded, keyword, start, end, previous, snapshot):
    days = [(start + timedelta(days=offset)) for offset in range((end - start).days + 1)]
    report = {
        "query": {"keyword": keyword, "start_date": start.isoformat(), "end_date": end.isoformat(),
                  "timezone": "Asia/Jakarta", "snapshot": snapshot, "source": "social"},
        "data_available": False,
        "facts": {},
        "fact_sources": {},
        "warnings": [],
        "outline": [{"title": title, "uses": list(keys)} for title, keys in SOCIAL_OUTLINE[:1]],
    }
    if recorded is None:
        report["warnings"] = ["Cakupan postingan untuk periode ini belum dapat diverifikasi."]
        return report
    missing = [day.isoformat() for day in days if day not in recorded]
    if missing:
        if len(missing) == len(days):
            report["warnings"] = ["Cakupan postingan belum tersedia untuk periode ini."]
        else:
            preview = ", ".join(missing[:3]) + (" dan hari lain" if len(missing) > 3 else "")
            report["warnings"] = [f"Cakupan postingan belum lengkap. Hari yang hilang: {preview}."]
        return report

    counts = Counter()
    platforms = defaultdict(list)
    current = []
    for row in rows:
        day = row.date_wib.date()
        if start <= day <= end:
            current.append(row)
            counts[day] += 1
            platforms[row.platform].append(row.engagement)
    series = [{"date": day.isoformat(), "count": counts[day]} for day in days]
    peak = max(series, key=lambda point: point["count"])
    total = len(current)
    warnings = SOCIAL_NOTES.copy()
    if not total:
        warnings.append("Tidak ada postingan yang cocok dalam periode ini.")
    change = None
    if all(previous + timedelta(days=offset) in recorded for offset in range(len(days))):
        previous_total = sum(previous <= post.date_wib.date() < start for post in rows)
        difference = total - previous_total
        change = {
            "previous_start": previous.isoformat(), "previous_end": (start - timedelta(days=1)).isoformat(),
            "previous_total": previous_total, "total_diff": difference,
            "pct_change": round(difference * 100 / previous_total, 1) if previous_total else None,
        }
    else:
        warnings.append("Cakupan periode pembanding belum lengkap.")
    by_platform = []
    for name, values in sorted(platforms.items()):
        measured = [value for value in values if value is not None]
        by_platform.append({"platform": name, "posts": len(values), "engagement_posts": len(measured),
                            "engagement": sum(measured) if measured else None})
    if any(row["engagement_posts"] < row["posts"] for row in by_platform):
        warnings.append("Sebagian postingan belum memiliki data engagement.")

    return {
        **report,
        "data_available": True,
        "facts": {"total": total, "daily_trend": series,
                  "peak": {"at": peak["date"], "count": peak["count"]} if total else None,
                  "change": change, "sentiment": sentiment_total(current), "platforms": by_platform},
        "fact_sources": {
            "total": "Post", "daily_trend": "Post.date_wib", "peak": "Post.date_wib",
            "change": "Post.date_wib", "sentiment": "Post.sentiment",
            "platforms": "Post.platform, Post.engagement",
        },
        "warnings": warnings,
        "outline": [{"title": title, "uses": list(keys)} for title, keys in SOCIAL_OUTLINE],
    }


def social_summary(inputs):
    facts = inputs["facts"]
    return {"source": "social", "slides": len(inputs["outline"]), "data_available": inputs["data_available"],
            "total": facts.get("total"), "peak": facts.get("peak"),
            "daily_chart_points": len(facts.get("daily_trend", [])),
            "sentiment": facts.get("sentiment"), "platforms": facts.get("platforms", []), "post_links": 0}

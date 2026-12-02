"""Render Social Listening answers from the data returned by MCP."""

import re

SENTIMENT = {"positive": "Positif", "negative": "Negatif", "neutral": "Netral", "unlabelled": "Tanpa label"}
UNIT = {"day": "Hari", "week": "Pekan", "hour": "Jam"}


def literal(value):
    """Keep user keywords and tool text from being interpreted as Markdown."""
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>])", r"\\\1", str(value)).replace("\n", " ")


def number(value):
    return f"{value:,}".translate(str.maketrans(",.", ".,"))


def period(start, end):
    return f"{literal(start)} sampai {literal(end)}"


def sentiment(result):
    sentiment_total = result.get("sentiment_total") or {}
    counts = sentiment_total.get("counts") or {}
    shares = sentiment_total.get("pct") or {}
    if not any(counts.values()):
        return []
    summary = ", ".join(
        f"{label} {number(counts[key])}" + (f" ({number(shares[key])}%)" if key in shares else "")
        for key, label in SENTIMENT.items() if key in counts and (key != "unlabelled" or counts[key])
    )
    labelled = {key: value for key, value in counts.items() if key in SENTIMENT and key != "unlabelled"}
    largest = max(labelled.values(), default=0)
    if not largest:
        return [summary]
    leaders = ", ".join(SENTIMENT[key] for key, value in labelled.items() if value == largest)
    return [f"Sentimen terbanyak di antara data berlabel — **{leaders}**.", summary + "."]


def series_peak(labels, counts):
    peak = max(counts, default=0)
    if not peak or len(labels) != len(counts):
        return None
    dates = ", ".join(literal(label) for label, value in zip(labels, counts, strict=True) if value == peak)
    return f"Puncak volume **{number(peak)}** pada {dates}."


def recap(result, noun):
    lines = [f"Total **{number(result['total'])} {noun}**.", *sentiment(result)]
    trend = result.get("trend") or {}
    points = trend.get("points") or []
    labels = [line["start"] if line["start"] == line["end"] else f"{line['start']} sampai {line['end']}"
              for line in points]
    peak = series_peak(labels, [line["total"] for line in points])
    if peak:
        lines.append(peak)
    for key, label in (("top_sources", "Sumber teratas"), ("top_platforms", "Platform teratas")):
        if entries := result.get(key):
            lines.append(f"**{label}** — " + ", ".join(
                f"{literal(entry['name'])} ({number(entry['count'])})" for entry in entries
            ) + ".")
    return lines


def comparison(result, noun):
    lines = []
    trend = result.get("trend") or {}
    labels = trend.get("labels") or []
    counts = trend.get("counts") or {}
    for entry in result["per_keyword"]:
        keyword = entry["keyword"]
        lines.extend([f"**{literal(keyword)}** — {number(entry['total'])} {noun}.", *sentiment(entry)])
        if peak := series_peak(labels, counts.get(keyword, [])):
            lines.append(peak)
    for pair in result.get("pairs", []):
        a, b = literal(pair["a"]), literal(pair["b"])
        lines.append(f"Selisih **{a} − {b}** sebesar {number(pair['total_diff'])} {noun}.")
        unit = trend.get("unit")
        buckets = [pair.get(f"{unit}s_{key}") for key in ("a_higher", "b_higher", "tied")]
        if unit in UNIT and all(value is not None for value in buckets):
            higher_a, higher_b, tied = map(number, buckets)
            lines.append(
                f"{UNIT[unit]} dengan volume lebih tinggi — {a} {higher_a}, {b} {higher_b}, seri {tied}."
            )
    return lines


def entity(result, noun):
    lines = [f"Total **{number(result['total'])} {noun}**.", *sentiment(result)]
    if peak := result.get("peak"):
        lines.append(f"Puncak volume **{number(peak['count'])}** pada {literal(peak['at'])}.")
    if change := result.get("change"):
        previous = period(change["previous_start"], change["previous_end"])
        lines.append(f"Periode sebelumnya ({previous}) mencatat {number(change['previous_total'])} {noun}.")
        if change["pct_change"] is not None:
            lines.append(f"Perubahan volume **{number(change['pct_change'])}%**.")
    return lines


def spikes(result, noun):
    lines = []
    for key, label in (("spike", "Lonjakan volume"), ("negative_spike", "Lonjakan volume berita negatif")):
        if (count := result.get(f"{key}_count")) is None:
            continue
        if noun == "postingan":
            label = label.replace("berita", noun)
        lines.append(f"**{label}** — {number(count)}.")
        entries = result.get(f"{key}s", [])
        lines.extend(
            f"- {period(item['start'], item['end'])}, "
            f"puncak {number(item['count'])} pada {literal(item['peak'])}."
            for item in entries
        )
        if count > len(entries):
            lines.append("Tool menyertakan sebagian rincian lonjakan.")
    return lines


RENDER = {
    "news_recap": recap, "social_recap": recap, "compare_keywords": comparison,
    "entity_trend": entity, "detect_spikes": spikes,
}


def data_answer(steps):
    """Build the answer for turns with data tools. Report and review details stay in their cards."""
    answers = []
    for step in steps:
        name = step["name"]
        if name not in RENDER:
            continue
        result = step.get("result")
        notices = result.get("must_tell_user", []) if isinstance(result, dict) else []
        warnings = [literal(line) for line in notices]
        if step.get("error") or not isinstance(result, dict) or "error" in result:
            message = f"Data dari **{literal(name)}** belum tersedia. Lihat pesan tool di panel."
            answers.append("\n\n".join([*warnings, message]))
            continue
        if result.get("data_available") is False:
            asked, coverage = result.get("asked_period") or {}, result.get("data_covers") or {}
            lines = [f"Ringkasan data tidak tersedia untuk {period(asked['start'], asked['end'])}."
                     if asked else "Ringkasan data tidak tersedia untuk periode tersebut."]
            if coverage:
                lines.append(f"Cakupan data {period(coverage['start'], coverage['end'])}.")
            lines.append("Coba tanggal dalam cakupan data.")
        elif result.get("data_available") is True:
            noun = "postingan" if name == "social_recap" or result.get("source") == "social" else "berita"
            scope = f"**{literal(result['keyword'])}** · " if result.get("keyword") else ""
            if result.get("start_date") and result.get("end_date"):
                scope += period(result["start_date"], result["end_date"]) + " (WIB)"
            lines = [scope, *RENDER[name](result, noun)]
        else:
            lines = ["Tool tidak memberikan status ketersediaan data. Lihat hasil di panel."]
        if result.get("period_limit") and warnings:
            lines.insert(0, warnings.pop(0))
        lines.extend(warnings)
        answers.append("\n\n".join(filter(None, lines)))
    if answers and any(step["name"] not in RENDER for step in steps):
        answers.append("Hasil tool lain dalam giliran ini tersedia di panel.")
    return "\n\n".join(answers)

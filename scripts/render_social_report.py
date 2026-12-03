"""Export a checked aggregate social report using the report kit's layout and audit primitives."""

import json

import fitz
from llm_report_kit.cli import export_pdf
from llm_report_kit.deck import Deck, day_label, n
from llm_report_kit.layout import inspect_layout
from llm_report_kit.report import STYLE, linked_text, new_slide, query_period
from llm_report_kit.verify import check_page, check_pptx
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE

from slmcp.social_report import social_summary

CHART_TITLE = "Postingan per hari (WIB)"
PLATFORM_NAMES = {
    "twitter": "X", "instagram": "Instagram", "facebook": "Facebook",
    "youtube": "YouTube", "tiktok": "TikTok", "other": "Lainnya",
}


def platform_line(row):
    name = PLATFORM_NAMES[row["platform"]]
    total, measured = n(row["posts"]), n(row["engagement_posts"])
    value = row["engagement"]
    result = (
        f"{n(value)} engagement ({measured} postingan terukur)" if value is not None else "engagement kosong"
    )
    return f"{name} | {total} postingan | {result}"


def displayed_facts(facts):
    volume = [f"Total postingan: {n(facts['total'])}"]
    if peak := facts["peak"]:
        volume.append(f"Puncak: {n(peak['count'])} pada {day_label(peak['at'])}")
    if change := facts["change"]:
        comparison = f"Periode sebelumnya: {n(change['previous_total'])} postingan"
        if change["pct_change"] is not None:
            difference = change["pct_change"]
            sign = "+" if difference > 0 else ""
            comparison += f" | Perubahan: {sign}{difference:.1f}%".replace(".", ",")
        volume.append(comparison)
    counts = facts["sentiment"]["counts"]
    sentiment = (f"Positif {n(counts['positive'])} | Netral {n(counts['neutral'])} | "
                 f"Negatif {n(counts['negative'])} | Tanpa label {n(counts['unlabelled'])}")
    return volume, [sentiment, *[platform_line(row) for row in facts["platforms"]]]


def text(deck, slide, x, y, width, height, value, size, bold=False):
    return deck.text(slide, deck.x(x), deck.y(y), deck.x(width), deck.y(height), value, size, bold)


def build_social_deck(inputs, path, source_name, source_url):
    query, facts = inputs["query"], inputs["facts"]
    titles = [page["title"] for page in inputs["outline"]]
    headline = [query["keyword"], query_period(query), "Dataset " + query["snapshot"]]
    deck = Deck(STYLE)
    slide = new_slide(deck, titles[0], "light")
    text(deck, slide, .068, .24, .86, .16, headline[0], 34, True)
    text(deck, slide, .068, .45, .86, .085, headline[1], 22)
    text(deck, slide, .068, .60, .86, .06, headline[2], 15)
    linked_text(deck, slide, .068, .856, .65, .065, "Data dari " + source_name, source_url, 14)
    expected = [([titles[0], *headline], [], {source_url})]
    if inputs["data_available"]:
        total = facts["total"]
        if (sum(row["count"] for row in facts["daily_trend"]) != total
                or sum(facts["sentiment"]["counts"].values()) != total
                or sum(row["posts"] for row in facts["platforms"]) != total):
            raise ValueError("Social daily, sentiment and platform counts must reconcile")
        volume, platforms = displayed_facts(facts)
        slide = new_slide(deck, titles[1])
        text(deck, slide, .068, .22, .86, .18, volume, 17)
        chart_data = CategoryChartData()
        chart_data.categories = [day_label(row["date"]) for row in facts["daily_trend"]]
        chart_data.add_series("Postingan", [row["count"] for row in facts["daily_trend"]])
        chart = slide.shapes.add_chart(
            XL_CHART_TYPE.COLUMN_CLUSTERED, deck.x(.067), deck.y(.43), deck.x(.866), deck.y(.48), chart_data,
        ).chart
        chart.has_title = True
        chart.chart_title.text_frame.text = CHART_TITLE
        chart.value_axis.minimum_scale = 0
        peak_count = facts["peak"]["count"] if facts["peak"] else 0
        chart.value_axis.major_unit = max(1, (peak_count + 4) // 5)
        expected.append(([titles[1]], volume, set()))
        slide = new_slide(deck, titles[2])
        for index, line in enumerate(platforms):
            text(deck, slide, .068, .244 + index * .088, .86, .07, line, 17, index == 0)
        expected.append(([titles[2]], platforms, set()))
        slide = new_slide(deck, titles[3], "light")
        text(deck, slide, .068, .254, .86, .52, inputs["warnings"], 18)
        expected.append(([titles[3], *inputs["warnings"]], [], set()))
    else:
        text(deck, slide, .068, .68, .86, .12, inputs["warnings"], 16)
        expected[0][0].extend(inputs["warnings"])
    deck.prs.save(path)
    return expected


def audit_social(inputs, pptx, pdf, expected):
    issues = []

    def add(kind, artifact, page, message):
        issues.append({"kind": kind, "artifact": artifact, "page": page, "message": message})

    check_pptx(pptx, inputs, expected, add)
    with fitz.open(pdf) as doc:
        if len(doc) != len(expected):
            add("layout", "pdf", None, f"Expected {len(expected)} pages, found {len(doc)}")
        for number, (page, want) in enumerate(zip(doc, expected, strict=False), 1):
            links = {link.get("uri") or link.get("file") for link in page.get_links()}
            links.discard(None)
            text = page.get_text()
            check_page("pdf", number, text, links, want, add)
            if number == 2 and CHART_TITLE not in " ".join(text.split()):
                add("figures", "pdf", number, "Missing social daily chart title")
    layout = inspect_layout(pdf)
    for page in layout:
        for item in page["issues"]:
            add("layout", "pdf", page["page"], item)
    return {"status": "fail" if issues else "pass", "expected": social_summary(inputs),
            "issues": issues, "layout": layout}


def render_checked_social_report(inputs, folder, work, source_name, source_url):
    pptx = folder / "report.pptx"
    expected = build_social_deck(inputs, pptx, source_name, source_url)
    pdf = export_pdf(pptx, folder, work)
    receipt = audit_social(inputs, pptx, pdf, expected)
    if receipt["issues"]:
        raise ValueError(f"Social report failed export checks: {receipt['issues']}")
    (folder / "check_report.json").write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")

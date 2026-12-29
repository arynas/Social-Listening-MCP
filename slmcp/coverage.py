"""How complete is a news.db of slmcp.collector? Compare its two sources, RSS and GDELT, per outlet.

  python -m slmcp.coverage --db news.db --days 7 --out coverage.csv

Two lists that overlap allow an estimate of what both missed (Chapman's capture-recapture estimate).
It assumes that the two sources are independent. They are not fully: a widely read story is more likely to
be in both, so the estimate is usually too low. Read it as "at least about this many".

Reads the database, never writes to it. The output has counts only: no titles and no addresses.
"""
import argparse
import csv
import math
import re
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from slmcp.collector import iso

MIN_BOTH = 7       # fewer shared articles than this: no estimate
MIN_FILES = 0.95   # share of the GDELT files needed before the GDELT side is trusted
COLUMNS = ("outlet", "rss", "gdelt", "both", "rss_only", "gdelt_only", "seen",
           "gdelt_found_pct", "rss_found_pct", "estimate", "low", "high", "note")


def match_key(url):
    """One article can have a page number or an AMP address. Count it once."""
    p = urlsplit(url)
    path = re.sub(r"/amp$", "", p.path.rstrip("/")) or "/"
    # At the site root a number can identify a different document, so page numbers count there.
    query = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                   if k.lower() != "amp" and not (path != "/" and k.lower() == "page"
                                                  and re.fullmatch(r"[1-9][0-9]*|all", v.lower())))
    host = re.sub(r"^(www|m|amp)\.", "", (p.hostname or "").lower())
    return host + path + ("?" + urlencode(query) if query else "")


def estimate(rss, gdelt, both):
    """Chapman's estimate of all articles with a 95% log-normal range (Chao 1987): (estimate, low, high), or
    None when too few are shared. The low end is never below the number of articles really seen."""
    if both < MIN_BOTH:
        return None
    seen = rss + gdelt - both
    total = (rss + 1) * (gdelt + 1) / (both + 1) - 1
    unseen = total - seen
    if unseen <= 0:
        return seen, seen, seen
    var = (rss + 1) * (gdelt + 1) * (rss - both) * (gdelt - both) / ((both + 1) ** 2 * (both + 2))
    spread = math.exp(1.96 * math.sqrt(math.log(1 + var / unseen ** 2)))
    return round(total), round(seen + unseen / spread), round(seen + unseen * spread)


def count(db, start, end):
    """{outlet: (rss, gdelt, both)} for articles published from start until end. An article without a
    published time counts at the time it was first seen."""
    found = defaultdict(lambda: defaultdict(set))
    for outlet, url, sources in db.execute("""
            SELECT i.outlet, i.url, GROUP_CONCAT(s.source) FROM item i JOIN sighting s ON s.item_id = i.id
            JOIN item_time t ON t.id = i.id WHERE t.best_time >= ? AND t.best_time < ? GROUP BY i.id""",
                                           (iso(start), iso(end))):
        found[outlet][match_key(url)].update(sources.split(","))
    return {outlet: (sum("rss" in s for s in articles.values()), sum("gdelt" in s for s in articles.values()),
                     sum({"rss", "gdelt"} <= s for s in articles.values()))
            for outlet, articles in found.items()}


def gdelt_share(db, start, end):
    """Share of the period's GDELT files that were read (two files every 15 minutes)."""
    slots = int((end - start).total_seconds() // 900)
    names = [t.astimezone(UTC).strftime("%Y%m%d%H%M%S") for t in (start, end)]
    done = db.execute("SELECT COUNT(*) FROM gdelt_done WHERE file >= ? AND file < ?", names).fetchone()[0]
    return done / (2 * slots) if slots else 0.0


def rows(counts, outlets, gdelt_ok):
    for outlet in sorted(set(outlets) | set(counts), key=lambda o: (-sum(counts.get(o, (0,))[:2]), o)):
        rss, gdelt, both = counts.get(outlet, (0, 0, 0))
        guess = estimate(rss, gdelt, both) if gdelt_ok else None
        if guess:
            note = ""
        elif not rss and not gdelt:
            note = "nothing found by either"
        elif not rss or not gdelt:
            note = "only one source, no estimate"
        elif not gdelt_ok:
            note = "GDELT files missing, no estimate"
        else:
            note = f"fewer than {MIN_BOTH} shared, no estimate"
        yield dict(zip(COLUMNS, (
            outlet, rss, gdelt, both, rss - both, gdelt - both, rss + gdelt - both,
            round(100 * both / rss) if rss else "", round(100 * both / gdelt) if gdelt else "",
            *(guess or ("", "", "")), note), strict=True))


def main(argv=None, now=None):
    p = argparse.ArgumentParser(prog="python -m slmcp.coverage", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", required=True)
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--lag-hours", type=int, default=24, help="stop this long ago, for slow sources")
    p.add_argument("--out", default="coverage.csv")
    a = p.parse_args(argv)
    if a.days < 1 or a.lag_hours < 0:
        p.error("--days must be 1 or more and --lag-hours 0 or more")
    if not Path(a.db).is_file():
        p.error(f"no database at {a.db}")
    end = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0) - timedelta(hours=a.lag_hours)
    start = end - timedelta(days=a.days)
    with closing(sqlite3.connect(Path(a.db).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)) as db:
        share = gdelt_share(db, start, end)
        outlets = [name for name, in db.execute("SELECT name FROM outlet")]
        table = list(rows(count(db, start, end), outlets, share >= MIN_FILES))
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, COLUMNS)
        w.writeheader()
        w.writerows(table)
    print(f"Published from {iso(start)} until {iso(end)}. GDELT files read: {share:.0%}.\n")
    show = ("outlet", "rss", "gdelt", "both", "estimate", "low", "high", "note")
    print("| " + " | ".join(show) + " |\n|" + "---|" * len(show))
    for r in table:
        print("| " + " | ".join(str(r[c]) for c in show) + " |")
    return 0


if __name__ == "__main__":
    sys.exit(main())

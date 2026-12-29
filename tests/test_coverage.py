"""The completeness count over a collector database. Made-up data only."""
import csv
from datetime import UTC, datetime, timedelta

import pytest

from slmcp import collector as c
from slmcp import coverage as v

END = datetime(2026, 12, 28, tzinfo=UTC)


@pytest.mark.parametrize("a,b,same", [
    ("https://www.contoh.example/a/1/amp", "https://contoh.example/a/1", True),
    ("https://contoh.example/a/1?page=2", "https://m.contoh.example/a/1?page=all", True),
    ("https://contoh.example/?page=2", "https://contoh.example/?page=3", False),
    ("https://contoh.example/a?id=1", "https://contoh.example/a?id=2", False),
])
def test_match_key(a, b, same):
    assert (v.match_key(a) == v.match_key(b)) is same


def test_estimate_by_hand():
    # (60+1)(50+1)/(30+1)-1 = 99.35, seen 80
    total, low, high = v.estimate(60, 50, 30)
    assert total == 99 and 80 <= low < 99 < high
    assert v.estimate(60, 50, 6) is None                 # too few shared
    assert v.estimate(20, 10, 10) == (20, 20, 20)        # one list inside the other


def fill(path, gdelt_files=True):
    db = c.open_db(path)
    db.executemany("INSERT INTO outlet VALUES(?)", [("Satu",), ("Dua",), ("Kosong",)])
    when = c.iso(END - timedelta(hours=5))
    for i in range(20):
        for source, used in (("rss", i < 15), ("gdelt", i >= 5)):
            if used:
                c.save(db, source, "Satu", f"https://satu.example/a/{i}", f"Judul {i}", when, when)
    c.save(db, "rss", "Dua", "https://dua.example/a", "Judul", None, when)       # first seen stands in
    c.save(db, "rss", "Dua", "https://dua.example/old", "Judul", c.iso(END - timedelta(days=9)), when)
    if gdelt_files:
        db.executemany("INSERT INTO gdelt_done VALUES(?)", [
            ((END - timedelta(minutes=15 * n)).strftime("%Y%m%d%H%M%S") + kind,)
            for n in range(1, 97) for kind in (".gkg.csv.zip", ".translation.gkg.csv.zip")])
    db.commit()
    db.close()


def run(tmp_path):
    out = tmp_path / "coverage.csv"
    v.main(["--db", str(tmp_path / "n.db"), "--days", "1", "--out", str(out)],
           now=END + timedelta(hours=24))
    with open(out, encoding="utf-8", newline="") as f:
        return {r["outlet"]: r for r in csv.DictReader(f)}, out.read_text(encoding="utf-8")


def test_counts_per_outlet_without_titles_or_addresses(tmp_path, capsys):
    fill(tmp_path / "n.db")
    rows, text = run(tmp_path)
    one = rows["Satu"]
    assert [one[k] for k in ("rss", "gdelt", "both", "seen")] == ["15", "15", "10", "20"]
    assert one["gdelt_found_pct"] == "67"
    assert int(one["low"]) >= 20 and one["note"] == ""
    assert rows["Dua"]["rss"] == "1" and rows["Dua"]["note"] == "only one source, no estimate"
    assert rows["Kosong"]["note"] == "nothing found by either"
    assert "Judul" not in text and "http" not in text
    assert "GDELT files read: 100%" in capsys.readouterr().out


def test_no_estimate_when_gdelt_files_are_missing(tmp_path):
    fill(tmp_path / "n.db", gdelt_files=False)
    rows, _ = run(tmp_path)
    assert rows["Satu"]["estimate"] == "" and rows["Satu"]["note"] == "GDELT files missing, no estimate"

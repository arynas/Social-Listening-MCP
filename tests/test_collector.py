"""The open news collector. Made-up data only, no network."""
import csv
import io
import sqlite3
import urllib.error
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from slmcp import collector as c

FEED = "https://contoh.example/rss"
RSS = b"""<?xml version="1.0"?><rss><channel><title>x</title>
<item><title>Banjir &amp;amp; longsor</title><link>http://www.contoh.example/a/1/?utm_source=rss</link>
<description>SECRET BODY</description><author>SECRET NAME</author>
<pubDate>Wed, 23 Dec 2026 10:00:00 +0700</pubDate></item>
<item><title>Tanggal rusak</title><link>https://contoh.example/a/2</link><pubDate>23 Des 2026</pubDate></item>
</channel></rss>"""
HEADER = ",".join(c.COLUMNS) + "\n"
GOOD = f"Contoh,contoh.example,{FEED},yes,allowed,https://contoh.example/terms,2026-12-01\n"


@pytest.fixture
def db(tmp_path):
    db = c.open_db(tmp_path / "news.db")
    yield db
    db.close()


@pytest.fixture
def slept(monkeypatch):
    naps = []
    monkeypatch.setattr(c.time, "sleep", naps.append)
    return naps


def outlets(tmp_path, text=GOOD):
    path = tmp_path / "outlets.csv"
    path.write_text(HEADER + text, encoding="utf-8")
    return c.load_outlets(path)


def client(answer, robots=b""):
    """A client whose network is answer(url, headers). It notes every address that was asked."""
    made = c.Client("https://me.example/contact")
    made.asked = []

    def open_url(url, headers):
        made.asked.append(url)
        if url.endswith("/robots.txt"):
            if isinstance(robots, Exception):
                raise robots
            return robots, {}
        return answer(url, headers)
    made.open_url = open_url
    return made


def http_error(code, **headers):
    return urllib.error.HTTPError("https://contoh.example/", code, "x", headers, None)


def always(error):
    def answer(url, headers):
        raise error
    return answer


def last(db):
    return db.execute("SELECT status, items, new FROM fetch_log ORDER BY rowid DESC").fetchone()


def poll(db, rows, answer=lambda url, headers: (RSS, {}), robots=b""):
    made = client(answer, robots)
    return made, c.run_rss(made, db, rows)


# What is stored

def test_feed_keeps_title_link_and_time_only(db, tmp_path, slept):
    _, total = poll(db, outlets(tmp_path))
    assert total == (2, 2, 0)
    assert db.execute("SELECT url, title, published_at FROM item ORDER BY url").fetchall() == [
        ("https://contoh.example/a/1", "Banjir & longsor", "2026-12-23T03:00:00Z"),
        ("https://contoh.example/a/2", "Tanggal rusak", None)]   # no time zone: unknown, never "now"
    assert "SECRET" not in "\n".join(db.iterdump())


def test_atom_and_indonesian_months():
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Judul</title>
    <author><name>SECRET</name></author><summary>SECRET</summary><published>2026-12-23T02:00:00Z</published>
    <link rel="self" href="https://contoh.example/self"/><link href="https://contoh.example/j"/></entry></feed>"""
    assert list(c.parse_feed(atom)) == [("https://contoh.example/j", "Judul", "2026-12-23T02:00:00Z")]
    assert c.parse_time("Sen, 28 Des 2026 10:00:00 +0700") == "2026-12-28T03:00:00Z"


def test_feed_with_doctype_is_refused_and_logged(db, tmp_path, slept):
    _, total = poll(db, outlets(tmp_path), lambda url, headers: (b"<!DOCTYPE x><rss/>", {}))
    assert total == (0, 0, 1) and last(db)[0] == "parse_error"


def test_same_article_from_two_sources_is_one_item(db):
    assert c.save(db, "rss", "Contoh", "http://www.contoh.example/a/1/", "J", None, "t1")
    assert c.save(db, "gdelt", "Contoh", "https://contoh.example/a/1", "J", "t0", "t2")
    assert not c.save(db, "rss", "Contoh", "https://contoh.example/a/1", "J", None, "t3")
    assert db.execute("SELECT COUNT(*), MAX(published_at) FROM item").fetchone() == (1, "t0")


def test_longest_domain_wins():
    names = {"contoh.example": "Contoh", "kota.contoh.example": "Contoh Kota"}
    assert c.outlet_for("kota.contoh.example", names) == "Contoh Kota"
    assert c.outlet_for("lain.contoh.example", names) == "Contoh"
    assert c.outlet_for("bukancontoh.example", names) is None


# Politeness

def test_user_agent_names_the_contact():
    assert "contact: https://me.example/contact" in c.Client("https://me.example/contact").agent
    for bad in (None, "", "me", "https://me.example/a b", "x\r\nHost: y"):
        with pytest.raises(ValueError):
            c.Client(bad)


@pytest.mark.parametrize("use", ["unclear", "forbidden"])
def test_feed_without_clear_permission_is_never_contacted(db, tmp_path, use, slept):
    made, total = poll(db, outlets(tmp_path, GOOD.replace("allowed", use)))
    assert made.asked == [] and total == (0, 0, 1) and last(db)[0] == "terms_block"


@pytest.mark.parametrize("line", [
    GOOD.replace("allowed", "yes"), GOOD.replace(",yes,", ",maybe,"), GOOD.replace("2026-12-01", ""),
    GOOD.replace("https://contoh.example/terms", ""), GOOD.replace(FEED, ""),
    GOOD + GOOD.replace("Contoh", "Lain", 1),
    "",
])
def test_broken_outlets_file_is_an_error(tmp_path, line):
    with pytest.raises(ValueError):
        outlets(tmp_path, line)


def test_example_outlets_file_is_valid():
    rows = c.load_outlets(Path(__file__).parents[1] / "outlets.example.csv")
    assert {r["feed_use"] for r in rows} == set(c.FEED_USE)
    assert all(r["domain"].endswith((".example.com", ".example.org", ".example.net")) for r in rows)


@pytest.mark.parametrize("robots,status", [
    (b"User-agent: *\nDisallow: /rss", "robots_block"),
    (b"User-agent: social-listening-mcp-collector\nDisallow: /", "robots_block"),
    (http_error(503), "robots_unknown"), (OSError("down"), "robots_unknown"),
    (b"User-agent: *\nDisallow: /admin", "ok"), (http_error(404), "ok"),
])
def test_robots_txt_is_read_first_and_a_failure_is_not_a_yes(db, tmp_path, slept, robots, status):
    made, _ = poll(db, outlets(tmp_path), robots=robots)
    assert last(db)[0] == status and made.asked[0].endswith("/robots.txt")
    assert (FEED in made.asked) is (status == "ok")


@pytest.mark.parametrize("rules,path,allowed", [
    ("Disallow: /a\nAllow: /a/b", "/a/b/c", True), ("Disallow: /*.xml$", "/x/rss.xml", False),
    ("Disallow: /*.xml$", "/x/rss.xml?a=1", True), ("Disallow: /%7Ex", "/~x/1", False),
    ("Disallow:", "/a", True),
])
def test_robots_rules(rules, path, allowed):
    groups = c.parse_robots("User-agent: *\n" + rules)
    assert c.rules_allow(groups, "https://contoh.example" + path) is allowed


def test_redirect_to_another_site_is_not_followed(db, tmp_path, slept):
    made, _ = poll(db, outlets(tmp_path), always(http_error(302, Location="https://lain.example/rss")))
    assert last(db)[0] == "redirect_block" and not any("lain.example" in url for url in made.asked)


def test_redirect_inside_the_site_is_checked_and_followed(db, tmp_path, slept):
    def answer(url, headers):
        if url == FEED:
            raise http_error(301, Location="https://www.contoh.example/feed")
        return RSS, {}
    made, _ = poll(db, outlets(tmp_path), answer)
    assert last(db)[0] == "ok" and "https://www.contoh.example/robots.txt" in made.asked


def test_opener_does_not_follow_redirects_itself():
    assert c.NoRedirect().redirect_request(None, None, 302, "x", {}, "https://lain.example") is None


def test_one_host_is_asked_at_most_every_five_seconds(slept):
    made = client(lambda url, headers: (b"", {}))
    for url in (FEED, FEED, "https://lain.example/rss"):
        made.request(url)
    assert len(slept) == 1 and 4 < slept[0] <= c.HOST_DELAY


def test_backoff_and_a_long_retry_after_means_stop(slept):
    made = client(always(http_error(503)))
    with pytest.raises(c.FetchError, match="http_5xx"):
        made.request(FEED)
    assert len(made.asked) == 1 + c.RETRIES and {10, 20} <= set(slept)
    made = client(always(http_error(429, **{"Retry-After": "3600"})))
    with pytest.raises(c.FetchError, match="http_4xx"):
        made.request(FEED)
    assert len(made.asked) == 1


def test_unchanged_feed_is_asked_with_its_etag(db, tmp_path, slept):
    rows, sent = outlets(tmp_path), []

    def answer(url, headers):
        sent.append(headers)
        if headers:
            raise http_error(304)
        return RSS, {"ETag": "abc"}
    poll(db, rows, answer)
    _, total = poll(db, rows, answer)
    assert sent == [{}, {"If-None-Match": "abc"}] and total == (0, 0, 0) and last(db)[0] == "not_modified"


def test_a_failed_feed_does_not_stop_the_others(db, tmp_path, slept):
    second = "Dua,dua.example,https://dua.example/rss,yes,allowed,https://dua.example/terms,2026-12-01\n"

    def answer(url, headers):
        if "dua" not in url:
            raise TimeoutError
        return RSS, {}
    _, total = poll(db, outlets(tmp_path, GOOD + second), answer)
    assert total == (2, 2, 1)
    assert {s for s, in db.execute("SELECT status FROM fetch_log")} == {"timeout", "ok"}


# GDELT

def gkg(url, extras):
    cols = [""] * 27
    cols[4], cols[26] = url, extras
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("x.csv", "\t".join(cols) + "\n")
    return data.getvalue()


def test_gdelt_keeps_listed_outlets_and_reads_each_file_once(db, tmp_path, slept):
    data = gkg("https://contoh.example/a/1", "<PAGE_AUTHORS>SECRET</PAGE_AUTHORS>"
               "<PAGE_TITLE>Judul</PAGE_TITLE>"
               "<PAGE_PRECISEPUBTIMESTAMP>20261223030000</PAGE_PRECISEPUBTIMESTAMP>")
    other = gkg("https://lain.example/x", "")
    rows, made = outlets(tmp_path), client(lambda url, headers: (data if "translation" in url else other, {}))
    assert c.run_gdelt(made, db, rows, 0) == (1, 1, 0) and len(made.asked) == 2
    assert c.run_gdelt(made, db, rows, 0) == (0, 0, 0) and len(made.asked) == 2
    assert db.execute("SELECT outlet, title, published_at FROM item").fetchall() == [
        ("Contoh", "Judul", "2026-12-23T03:00:00Z")]
    assert "SECRET" not in "\n".join(db.iterdump())
    assert db.execute("SELECT name FROM outlet").fetchall() == [("Contoh",)]


def test_a_new_gdelt_file_may_be_late_but_an_old_one_is_an_error(db, tmp_path, slept):
    made = client(always(http_error(404)))
    _, _, errors = c.run_gdelt(made, db, outlets(tmp_path), 2)
    got = dict(db.execute("SELECT status, COUNT(*) FROM fetch_log GROUP BY status"))
    assert got["pending"] >= 6 and got["http_4xx"] == errors > 0


def test_broken_zip_is_logged(db, tmp_path, slept):
    made = client(lambda url, headers: (b"no zip", {}))
    assert c.run_gdelt(made, db, outlets(tmp_path), 0)[2] == 2 and last(db)[0] == "parse_error"


# Retention and removal

def old(days):
    return c.iso(datetime.now(UTC) - timedelta(days=days))


def test_purge_deletes_old_titles_for_good(tmp_path, capsys):
    path = tmp_path / "news.db"
    db = c.open_db(path)
    c.save(db, "rss", "Contoh", "https://contoh.example/a", "TITLE-THAT-MUST-GO", None, old(91))
    c.save(db, "rss", "Contoh", "https://contoh.example/b", "Baru", None, old(1))
    db.commit()
    assert c.run_purge(db, 90) == 1
    c.save(db, "gdelt", "Contoh", "https://contoh.example/a", "TITLE-THAT-MUST-GO", None, old(0))
    db.commit()
    assert db.execute("SELECT title FROM item ORDER BY url").fetchall() == [(None,), ("Baru",)]
    db.close()
    assert not any(b"TITLE-THAT-MUST-GO" in p.read_bytes() for p in tmp_path.iterdir())


def test_removed_article_is_gone_and_stays_away(tmp_path):
    path = tmp_path / "news.db"
    db = c.open_db(path)
    url = "https://contoh.example/warga"
    c.save(db, "rss", "Contoh", url, "Judul", None, old(0))
    db.commit()
    assert c.run_remove(db, url) == {"item": 1, "sighting": 1, "title_purged": 0}
    assert db.execute("SELECT COUNT(*) FROM item").fetchone() == (1,)      # only counted
    c.run_remove(db, "http://www.contoh.example/warga/?utm_source=x", yes=True)
    assert not c.save(db, "gdelt", "Contoh", url, "Judul", None, old(0))
    db.commit()
    assert db.execute("SELECT (SELECT COUNT(*) FROM item), (SELECT COUNT(*) FROM sighting),"
                      " (SELECT COUNT(*) FROM removed)").fetchone() == (0, 0, 1)
    db.close()
    assert not any(b"contoh.example/warga" in p.read_bytes() for p in tmp_path.iterdir())


def test_export_has_no_titles(db):
    c.save(db, "rss", "Contoh", "https://contoh.example/a", "RAHASIA", None, "2026-12-01T00:00:00Z")
    out = io.StringIO()
    assert c.run_export(db, out) == 1
    assert "RAHASIA" not in out.getvalue()
    assert next(csv.reader(io.StringIO(out.getvalue()))) == list(c.EXPORT)


# Command line

def test_command_line_needs_contact_and_outlets(tmp_path, capsys):
    path = tmp_path / "outlets.csv"
    path.write_text(HEADER + GOOD, encoding="utf-8")
    base = ["rss", "--db", str(tmp_path / "n.db"), "--outlets", str(path)]
    for args in (base, [*base[:-1], str(tmp_path / "none.csv"), "--contact", "me@mail.example"]):
        with pytest.raises(SystemExit):
            c.main(args)
    assert not (tmp_path / "n.db").exists()


def test_command_line_run_report_and_remove(tmp_path, capsys, monkeypatch, slept):
    path, base = tmp_path / "outlets.csv", ["--db", str(tmp_path / "n.db")]
    path.write_text(HEADER + GOOD, encoding="utf-8")
    monkeypatch.setattr(c.Client, "open_url",
                        lambda self, url, headers: (b"" if url.endswith("robots.txt") else RSS, {}))
    assert c.main(["rss", *base, "--outlets", str(path), "--contact", "me@mail.example"]) == 0
    assert "items=2 new=2 errors=0" in capsys.readouterr().out
    c.main(["report", *base])
    assert "| Contoh | 2 | 0 | 0 | 2 | 1 |" in capsys.readouterr().out
    c.main(["remove", *base, "--item-url", "https://contoh.example/a/1"])
    assert "nothing changed" in capsys.readouterr().out
    c.main(["remove", *base, "--item-url", "https://contoh.example/a/1", "--yes"])
    with sqlite3.connect(tmp_path / "n.db") as check:
        assert check.execute("SELECT COUNT(*) FROM item").fetchone() == (1,)

"""Collect open news metadata into one SQLite file: address, title and time only.

Two sources: RSS/Atom feeds listed in an outlets file, and the public GDELT 2.0 GKG files.
Never stored: article text, summaries, bylines. Article pages are never requested. Standard library only.

  python -m slmcp.collector rss --contact URL        poll each active feed once
  python -m slmcp.collector gdelt --contact URL      read the last hour of GDELT files (--hours N for more)
  python -m slmcp.collector report                   count items per outlet and source
  python -m slmcp.collector remove --item-url URL    show what a removal deletes; --yes deletes and blocks it
  python -m slmcp.collector export                   CSV for sharing: no titles

Polite by default: a feed is polled only when the outlets file says its terms allow it, robots.txt is read
first, requests to one host are spaced, 429 and 5xx back off, and titles expire (see docs/open-news.md).
"""
import argparse
import csv
import hashlib
import html
import http.client
import io
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

from slmcp import __version__
from slmcp.adapters.rss import FeedError, _parse

AGENT = "social-listening-mcp-collector"
# Google Cloud Storage serves GDELT's own bucket over HTTPS.
GDELT = "https://storage.googleapis.com/data.gdeltproject.org/gdeltv2/"
MAX_BYTES = 80_000_000
HOST_DELAY = 5            # seconds between two requests to the same host
NO_DELAY = {"storage.googleapis.com"}   # bulk file storage, not a news site
RETRIES = 2               # extra tries after 429 or 5xx
MAX_WAIT = 60             # a longer Retry-After means: stop, try again next run
MAX_REDIRECTS = 3
KEEP_DAYS = 90            # titles older than this are deleted after every run
GDELT_LATE = 60           # minutes in which a missing GDELT file is normal
FEED_USE = ("allowed", "unclear", "forbidden")
COLUMNS = ("outlet", "domain", "feed_url", "active", "feed_use", "terms_url", "checked_on")
TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|ref$|source$|_ga$)", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS removed(item_id TEXT PRIMARY KEY, removed_at TEXT NOT NULL);  -- block list
CREATE TABLE IF NOT EXISTS item(
  id TEXT PRIMARY KEY, url TEXT NOT NULL, outlet TEXT NOT NULL, title TEXT,
  published_at TEXT);               -- NULL when the source gives no usable time
CREATE TABLE IF NOT EXISTS sighting(
  item_id TEXT NOT NULL, source TEXT NOT NULL, seen_at TEXT NOT NULL,
  PRIMARY KEY(item_id, source));
CREATE TABLE IF NOT EXISTS fetch_log(
  at TEXT, source TEXT, url TEXT, status TEXT, items INTEGER, new INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS feed_state(   -- for ETag / If-Modified-Since
  url TEXT PRIMARY KEY, etag TEXT, last_modified TEXT);
CREATE TABLE IF NOT EXISTS outlet(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS gdelt_done(file TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS title_purged(item_id TEXT PRIMARY KEY);   -- the title must not come back
-- For questions about days. A missing time stays NULL in item; first_seen stands in and time_from says so.
CREATE VIEW IF NOT EXISTS item_time AS
  SELECT i.id, i.outlet, i.published_at, MIN(s.seen_at) AS first_seen,
         COALESCE(i.published_at, MIN(s.seen_at)) AS best_time,
         CASE WHEN i.published_at IS NULL THEN 'first_seen' ELSE 'published' END AS time_from
  FROM item i JOIN sighting s ON s.item_id = i.id GROUP BY i.id;
"""


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now():
    return datetime.now(UTC)


def open_db(path):
    db = sqlite3.connect(path, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA secure_delete=ON")   # overwrite deleted text in the file
    db.executescript(SCHEMA)
    db.commit()
    return db


class FetchError(Exception):
    """status is one of: not_modified, terms_block, robots_block, robots_unknown, redirect_block, http_4xx,
    http_5xx, timeout, network_error, too_large. With ok, pending, parse_error and empty_feed these are all
    the values of fetch_log.status."""

    def __init__(self, status, detail="", code=None, location=None):
        super().__init__(f"{status} {detail}".strip())
        self.status, self.detail, self.code, self.location = status, detail, code, location


def canonical(url):
    """Same article, same URL: drop tracking parameters, fragment, www and http."""
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower().removeprefix("www.")
    query = urlencode([(k, v) for k, v in parse_qsl(p.query) if not TRACKING.match(k)])
    return urlunsplit(("https", host, p.path.rstrip("/") or "/", query, ""))


def load_outlets(path):
    """Rows of the outlets file. A missing column or an unknown value is an error, never a yes."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(COLUMNS) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"outlets file: missing column(s) {', '.join(sorted(missing))}")
        rows = [{k: (r[k] or "").strip() for k in COLUMNS} for r in reader]
    names = {}
    for n, r in enumerate(rows, start=2):
        r["domain"] = r["domain"].lower().removeprefix("www.")
        if not r["outlet"] or not r["domain"]:
            raise ValueError(f"outlets file line {n}: outlet and domain are required")
        if names.setdefault(r["domain"], r["outlet"]) != r["outlet"]:
            raise ValueError(f"outlets file line {n}: {r['domain']} belongs to two outlets")
        if r["active"] not in ("yes", "no") or r["feed_use"] not in FEED_USE:
            raise ValueError(f"outlets file line {n}: active is yes or no, feed_use is one of "
                             + ", ".join(FEED_USE))
        if r["active"] == "yes" and not r["feed_url"].startswith(("https://", "http://")):
            raise ValueError(f"outlets file line {n}: an active row needs an http(s) feed_url")
        dated = re.fullmatch(r"\d{4}-\d\d-\d\d", r["checked_on"])
        if r["feed_use"] == "allowed" and not (r["terms_url"] and dated):
            raise ValueError(f"outlets file line {n}: 'allowed' needs terms_url and checked_on (YYYY-MM-DD)")
    if not rows:
        raise ValueError("outlets file: no rows")
    return rows


def domains(rows):
    return {r["domain"]: r["outlet"] for r in rows}


def outlet_for(host, outlets):
    """Longest matching domain, so city.news.example wins over news.example."""
    parts = host.lower().split(".")
    for i in range(len(parts) - 1):
        name = outlets.get(".".join(parts[i:]))
        if name:
            return name
    return None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect becomes an HTTPError, so that we can check the new address before we contact it."""
    def redirect_request(self, *args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Client:
    """All network access. `contact` (an address or e-mail) goes into the user agent, so that a site can reach
    whoever runs the collector."""

    def __init__(self, contact):
        if not re.fullmatch(r"https?://[^\s()]+|[^\s()@]+@[^\s()@]+", contact or ""):
            raise ValueError("contact must be a web address or an e-mail address")
        self.agent = f"{AGENT}/{__version__} (title, link and time only; contact: {contact})"
        self._last, self._robots = {}, {}

    def open_url(self, url, headers):
        """The only place that touches the network. Returns (body, response headers)."""
        if urlsplit(url).scheme not in ("http", "https"):
            raise FetchError("network_error", "only http(s) addresses")
        req = urllib.request.Request(url, headers={"User-Agent": self.agent, **headers})
        with OPENER.open(req, timeout=40) as r:
            data = r.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise FetchError("too_large", f"more than {MAX_BYTES} bytes")
            return data, r.headers

    def wait_turn(self, host):
        if host in self._last and host not in NO_DELAY:
            pause = self._last[host] + HOST_DELAY - time.monotonic()
            if pause > 0:
                time.sleep(pause)
        self._last[host] = time.monotonic()

    def request(self, url, headers=None):
        """One polite request: per-host delay, and backoff on 429 and 5xx. A redirect is not followed:
        it is a FetchError with the new address in `location`, and the caller decides."""
        host = urlsplit(url).hostname or ""
        for attempt in range(RETRIES + 1):
            self.wait_turn(host)
            try:
                return self.open_url(url, headers or {})
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    raise FetchError("not_modified", code=304) from None
                if e.code in (301, 302, 303, 307, 308):
                    to = urljoin(url, (e.headers.get("Location") if e.headers else None) or "")
                    good = to != url and urlsplit(to).scheme in ("http", "https")
                    where = urlsplit(to).hostname if good else "nowhere"
                    raise FetchError("redirect_block", f"HTTP {e.code} to {where}",
                                     e.code, to if good else None) from None
                pause = retry_wait(e.headers, attempt) if e.code == 429 or e.code >= 500 else None
                if pause is None or attempt == RETRIES:
                    status = "http_5xx" if e.code >= 500 else "http_4xx"
                    raise FetchError(status, f"HTTP {e.code}", e.code) from None
                time.sleep(pause)
            except (OSError, http.client.HTTPException) as e:
                slow = isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
                status = "timeout" if slow else "network_error"
                raise FetchError(status, f"{type(e).__name__}: {e}"[:200]) from None

    def read_robots(self, url):
        """The text of robots.txt. A redirect is followed only to a robots.txt of the same host, with or
        without www: a subdomain can have its own terms, and any other page would look like "no rules"."""
        for _ in range(MAX_REDIRECTS + 1):
            try:
                return self.request(url)[0].decode("utf-8", "replace")
            except FetchError as e:
                if e.code in (404, 410):
                    return ""
                if not e.location or not robots_address(url, e.location):
                    raise FetchError("robots_unknown", f"robots.txt: {e}") from None
                url = e.location
        raise FetchError("robots_unknown", "robots.txt: too many redirects")

    def robots_allows(self, url):
        """404/410 means no rules. Any other failure means we do not know, so we skip."""
        p = urlsplit(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            self._robots[base] = parse_robots(self.read_robots(base + "/robots.txt"))
        return rules_allow(self._robots[base], url)


def retry_wait(headers, attempt):
    """Seconds to wait before the next try, or None when the site asks for too long."""
    value = ((headers.get("Retry-After") if headers else None) or "").strip()
    if not value:
        return 10 * 2 ** attempt
    if value.isdigit():
        wait = int(value)
    else:
        try:
            wait = (parsedate_to_datetime(value) - now()).total_seconds()
        except (TypeError, ValueError, IndexError):
            return 10 * 2 ** attempt
    return max(wait, HOST_DELAY) if wait <= MAX_WAIT else None


def same_site(a, b):
    """True for one host, with or without www, and for a host and its own subdomain."""
    a, b = ((urlsplit(u).hostname or "").lower().removeprefix("www.") for u in (a, b))
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def robots_path(text):
    """One way of writing for paths and rules, so that %7E and ~ are equal but %2F and / are not."""
    text = quote(text, safe="%/:?#[]@!$&'()*+,;=~")
    def one(m):
        char = chr(int(m[1], 16))
        return char if char.isascii() and (char.isalnum() or char in "-._~") else m[0].upper()
    return re.sub(r"%([0-9A-Fa-f]{2})", one, text)


def parse_robots(text):
    """[(names, rules)]: each group of user agents with its [(allow, path)]. RFC 9309."""
    groups, open_group = [], False
    for line in text.lstrip("\ufeff").splitlines():
        key, colon, value = line.split("#", 1)[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if not colon:
            continue
        if key == "user-agent":
            if not open_group:
                groups.append((set(), []))
            groups[-1][0].add(value.split("/")[0].strip().lower())
            open_group = True
        elif key in ("allow", "disallow"):
            open_group = False
            if groups and value:     # an empty Disallow forbids nothing
                value = value if value[0] in "/*" else "/" + value
                groups[-1][1].append((key == "allow", robots_path(value)))
    return groups


def rule_matches(rule, path):
    """`*` is any text and a last `$` is the end of the address. Otherwise a rule is a beginning."""
    end = rule.endswith("$")
    first, *rest = rule.removesuffix("$").split("*")
    if not path.startswith(first):
        return False
    at = len(first)
    if end and not rest:
        return at == len(path)
    for i, part in enumerate(rest):
        if end and i == len(rest) - 1:
            return len(path) - len(part) >= at and path.endswith(part)
        at = path.find(part, at)
        if at < 0:
            return False
        at += len(part)
    return True


def rules_allow(groups, url):
    """Rules for our own name, or else those for `*`. The longest rule wins, and Allow wins a tie."""
    name, p = AGENT, urlsplit(url)
    path = robots_path((p.path or "/") + ("?" + p.query if p.query else ""))
    mine = [rules for names, rules in groups if name in names] \
        or [rules for names, rules in groups if "*" in names]
    fits = [(len(rule), allow) for rules in mine for allow, rule in rules if rule_matches(rule, path)]
    return max(fits)[1] if fits else True


def robots_address(url, target):
    a, b = ((urlsplit(u).hostname or "").lower().removeprefix("www.") for u in (url, target))
    return bool(a) and a == b and urlsplit(target).path.endswith("/robots.txt")


def check_feed_address(client, row, address, rows):
    """Terms and robots.txt for one address, before it is contacted. Also used for every redirect."""
    if row["feed_use"] != "allowed":
        raise FetchError("terms_block", f"feed_use is {row['feed_use']}")
    host = urlsplit(address).hostname or ""
    if not (same_site(address, row["feed_url"]) or outlet_for(host, domains(rows)) == row["outlet"]):
        raise FetchError("redirect_block", f"redirect to another site: {host}")
    if not client.robots_allows(address):
        raise FetchError("robots_block")


def fetch_feed(client, db, url, check):
    """Ask only for changes since last time. Returns (body, etag, last_modified).
    check(address) raises FetchError when we may not contact that address."""
    old = db.execute("SELECT etag, last_modified FROM feed_state WHERE url=?", (url,)).fetchone()
    headers = {}
    if old and old[0]:
        headers["If-None-Match"] = old[0]
    if old and old[1]:
        headers["If-Modified-Since"] = old[1]
    address = url
    for _ in range(MAX_REDIRECTS + 1):
        check(address)
        try:
            data, got = client.request(address, headers)
            return data, got.get("ETag"), got.get("Last-Modified")
        except FetchError as e:
            if not e.location:
                raise
            address = e.location
    raise FetchError("redirect_block", "too many redirects")


MONTHS_ID = {"januari": "Jan", "februari": "Feb", "maret": "Mar", "mei": "May", "juni": "Jun", "juli": "Jul",
             "agu": "Aug", "ags": "Aug", "agt": "Aug", "agustus": "Aug", "okt": "Oct", "oktober": "Oct",
             "des": "Dec", "desember": "Dec"}
MONTH_ID = re.compile(r"(\b\d{1,2}[ -])(" + "|".join(sorted(MONTHS_ID, key=len, reverse=True)) + r")\b", re.I)


def parse_time(text):
    """Return ISO UTC, or None. A missing or odd time is never replaced by 'now'."""
    if not text:
        return None
    # Some feeds write "28 Des 2026": give the parser the English month. Nothing else in the text changes.
    text = MONTH_ID.sub(lambda m: m[1] + MONTHS_ID[m[2].lower()], text.strip())
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return iso(dt) if dt.tzinfo else None


def parse_feed(data):
    """Yield (url, title, time) from RSS 2.0 or Atom. Nothing else is read. A DOCTYPE is refused."""
    for node in _parse(data.lstrip()).iter():
        if node.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        got = {}
        for c in node:
            tag = c.tag.rsplit("}", 1)[-1]
            if tag == "link" and "link" not in got:
                if c.get("rel", "alternate") == "alternate":
                    got["link"] = (c.text or "").strip() or c.get("href", "")
            elif tag in ("title", "pubDate", "published", "updated"):
                got.setdefault(tag, (c.text or "").strip())
        if got.get("link", "").startswith("http"):
            when = got.get("pubDate") or got.get("published") or got.get("updated")
            yield got["link"], html.unescape(got.get("title", "")), parse_time(when)


def parse_gkg(lines, outlets):
    """Yield (outlet, url, title, published) for the listed outlets in a GKG file."""
    for line in lines:
        c = line.rstrip("\n").split("\t")
        if len(c) < 27 or not c[4].startswith("http"):
            continue
        outlet = outlet_for(urlsplit(c[4]).hostname or "", outlets)
        if not outlet:
            continue
        title = re.search(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", c[26])
        stamp = re.search(r"<PAGE_PRECISEPUBTIMESTAMP>(\d{14})<", c[26])
        when = None
        if stamp:
            try:
                when = iso(datetime.strptime(stamp[1], "%Y%m%d%H%M%S").replace(tzinfo=UTC))
            except ValueError:
                pass
        yield outlet, c[4], html.unescape(title[1]).strip() if title else "", when


def item_id(url):
    return hashlib.sha256(canonical(url).encode()).hexdigest()


def is_removed(db, key):
    """Check the block list with the write lock held, so that a removal cannot come in between
    this check and the storing. The caller commits."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    return db.execute("SELECT 1 FROM removed WHERE item_id=?", (key,)).fetchone() is not None


def save(db, source, outlet, url, title, published, seen):
    """Store one item, unless it was removed on request. True when it is new for this source."""
    url = canonical(url)
    key = item_id(url)
    if is_removed(db, key):
        return False
    if db.execute("SELECT 1 FROM title_purged WHERE item_id=?", (key,)).fetchone():
        title = None
    db.execute("INSERT INTO item VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
               "title=COALESCE(item.title, excluded.title), "
               "published_at=COALESCE(item.published_at, excluded.published_at)",
               (key, url, outlet, title or None, published))
    return db.execute("INSERT OR IGNORE INTO sighting VALUES(?,?,?)",
                      (key, source, seen)).rowcount == 1


def log(db, source, url, status, items=0, new=0, detail=None):
    db.execute("INSERT INTO fetch_log(at, source, url, status, items, new, detail) VALUES(?,?,?,?,?,?,?)",
               (iso(now()), source, url, status, items, new, detail or None))
    db.commit()
    print(f"{source:5} {status:14} items={items:<5} new={new:<5} {url} {detail or ''}".rstrip())


def remember_outlets(db, rows):
    """Store the names, so that reports can name an outlet without any item. Returns {domain: outlet}."""
    db.executemany("INSERT OR IGNORE INTO outlet VALUES(?)", {(r["outlet"],) for r in rows})
    db.commit()
    return domains(rows)


def run_rss(client, db, rows):
    """Poll every active feed once. Returns (items, new, errors)."""
    total = [0, 0, 0]
    names = remember_outlets(db, rows)
    for row in rows:
        if row["active"] != "yes":
            continue
        url = row["feed_url"]
        try:
            data, etag, modified = fetch_feed(
                client, db, url, lambda address, row=row: check_feed_address(client, row, address, rows))
        except FetchError as e:  # one bad feed must not stop the others
            log(db, "rss", url, e.status, detail=e.detail)
            total[2] += e.status != "not_modified"
            continue
        try:
            found = list(parse_feed(data))
        except (FeedError, ValueError) as e:
            log(db, "rss", url, "parse_error", detail=f"{type(e).__name__}: {e}"[:200])
            total[2] += 1
            continue
        seen, new = iso(now()), 0
        for link, title, when in found:
            outlet = outlet_for(urlsplit(link).hostname or "", names) or row["outlet"]
            new += save(db, "rss", outlet, link, title, when, seen)
        if found:  # remember only a good answer, so a broken one is asked for again
            db.execute("INSERT OR REPLACE INTO feed_state VALUES(?,?,?)", (url, etag, modified))
        log(db, "rss", url, "ok" if found else "empty_feed", len(found), new)
        total = [total[0] + len(found), total[1] + new, total[2] + (not found)]
    return tuple(total)


def run_gdelt(client, db, rows, hours):
    """Read the GKG files of the last hours that were not read before. Returns (items, new, errors)."""
    total = [0, 0, 0]
    names = remember_outlets(db, rows)
    end = now().replace(second=0, microsecond=0)
    end -= timedelta(minutes=end.minute % 15)
    for i in range(int(hours * 4), -1, -1):
        slot = end - timedelta(minutes=15 * i)
        # Pages in other languages are in the "translation" file, English pages in the other.
        for kind in (".translation.gkg.csv.zip", ".gkg.csv.zip"):
            name = slot.strftime("%Y%m%d%H%M%S") + kind
            if db.execute("SELECT 1 FROM gdelt_done WHERE file=?", (name,)).fetchone():
                continue
            try:
                data = client.request(GDELT + name)[0]
            except FetchError as e:
                # A new file often comes late. The next run asks for it again.
                pending = e.code == 404 and now() - slot < timedelta(minutes=GDELT_LATE)
                log(db, "gdelt", name, "pending" if pending else e.status,
                    detail="not published yet" if pending else e.detail)
                total[2] += not pending
                continue
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z, z.open(z.namelist()[0]) as f:
                    found = list(parse_gkg(io.TextIOWrapper(f, "utf-8", "replace"), names))
            except (zipfile.BadZipFile, IndexError, EOFError, OSError) as e:
                log(db, "gdelt", name, "parse_error", detail=f"{type(e).__name__}: {e}"[:200])
                total[2] += 1
                continue
            new = sum(save(db, "gdelt", o, u, t, w, iso(slot)) for o, u, t, w in found)
            db.execute("INSERT INTO gdelt_done VALUES(?)", (name,))
            log(db, "gdelt", name, "ok", len(found), new)     # also saves the news
            total = [total[0] + len(found), total[1] + new, total[2]]
    return tuple(total)


def run_report(db, hours):
    since = iso(now() - timedelta(hours=hours))
    got = {r[0]: r[1:] for r in db.execute("""
      SELECT outlet, SUM(r), SUM(g), SUM(r AND g), COUNT(*), SUM(published_at IS NULL)
      FROM (SELECT i.outlet, i.published_at, MAX(s.source='rss') r, MAX(s.source='gdelt') g
            FROM item i JOIN sighting s ON s.item_id=i.id
            WHERE s.seen_at>=? GROUP BY i.id) GROUP BY outlet""", (since,))}
    known = {name for name, in db.execute("SELECT name FROM outlet")} | set(got)
    print(f"Items seen since {since}\n")
    print("| Outlet | RSS | GDELT | Both | Total | No time |\n|---|---|---|---|---|---|")
    for name in sorted(known, key=lambda n: (-got.get(n, [0] * 5)[3], n)):
        print("| " + " | ".join([name, *map(str, got.get(name, [0] * 5))]) + " |")
    bad = db.execute("SELECT url, status, COUNT(*) FROM fetch_log WHERE at>=? AND status NOT IN"
                     " ('ok','not_modified','pending') GROUP BY url, status ORDER BY 3 DESC",
                     (since,)).fetchall()
    print(f"\nProblems: {len(bad)}")
    for url, status, n in bad:
        print(f"- {url}: {status} ({n}x)")


def empty_wal(db):
    """Old text can stay in the write-ahead log until it is emptied."""
    if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        print("warning: write-ahead log not emptied, another program is reading; run this again later",
              file=sys.stderr)


def run_purge(db, days):
    """Delete titles for good: also from later sightings and from the files on disk."""
    cut = iso(now() - timedelta(days=days))
    db.execute("INSERT OR IGNORE INTO title_purged SELECT item_id FROM sighting"
               " GROUP BY item_id HAVING MIN(seen_at)<?", (cut,))
    n = db.execute("UPDATE item SET title=NULL WHERE title IS NOT NULL"
                   " AND id IN (SELECT item_id FROM title_purged)").rowcount
    db.commit()
    if n:
        empty_wal(db)
    print(f"titles deleted after {days} days: {n}")
    return n


def run_remove(db, url, yes=False):
    """Delete one article and block it, so that no later run stores it again. Without yes: only count."""
    key = item_id(url)
    counts = {}
    db.execute("BEGIN IMMEDIATE")
    for table, column in (("item", "id"), ("sighting", "item_id"), ("title_purged", "item_id")):
        counts[table] = db.execute(f"SELECT COUNT(*) FROM {table} WHERE {column}=?", (key,)).fetchone()[0]
        if yes:
            db.execute(f"DELETE FROM {table} WHERE {column}=?", (key,))
    if yes:
        db.execute("INSERT OR IGNORE INTO removed VALUES(?,?)", (key, iso(now())))
    db.commit()
    if yes:
        empty_wal(db)
    return counts


EXPORT = ("id", "url", "outlet", "published_at", "first_seen", "sources")


def run_export(db, out):
    """CSV for sharing. The columns are fixed here, so a new column can never leak a title."""
    w = csv.writer(out)
    w.writerow(EXPORT)
    n = 0
    for row in db.execute("SELECT i.id, i.url, i.outlet, i.published_at, MIN(s.seen_at),"
                          " (SELECT group_concat(source, '+') FROM (SELECT source FROM sighting"
                          "  WHERE item_id=i.id ORDER BY source))"
                          " FROM item i JOIN sighting s ON s.item_id=i.id GROUP BY i.id ORDER BY 5, i.id"):
        w.writerow(row)
        n += 1
    return n


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m slmcp.collector", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["rss", "gdelt", "report", "purge", "remove", "export"])
    p.add_argument("--db", default="news.db")
    p.add_argument("--outlets", default="outlets.csv", help="rss and gdelt: see outlets.example.csv")
    p.add_argument("--contact", help="rss and gdelt: your web or e-mail address, sent with every request")
    p.add_argument("--hours", type=float, help="gdelt: how far back (default 1); report: period (default 24)")
    p.add_argument("--keep-days", type=int, default=KEEP_DAYS, help="delete older titles (default 90)")
    p.add_argument("--item-url", help="remove: the address of the article")
    p.add_argument("--yes", action="store_true", help="remove: really delete")
    a = p.parse_args(argv)
    if a.keep_days < 1:
        p.error("--keep-days must be 1 or more")
    if a.command == "remove" and not re.match(r"https?://[^/\s]+\.[^/\s]+/\S", a.item_url or ""):
        p.error("remove needs --item-url with the full address of the article")
    rows = client = None
    if a.command in ("rss", "gdelt"):
        try:
            rows, client = load_outlets(a.outlets), Client(a.contact)
        except (OSError, ValueError) as e:
            p.error(str(e))
    elif not Path(a.db).is_file():
        p.error(f"no database at {a.db}")
    db = open_db(a.db)
    try:
        if a.command == "rss":
            result = run_rss(client, db, rows)
        elif a.command == "gdelt":
            result = run_gdelt(client, db, rows, a.hours or 1)
        elif a.command == "report":
            run_report(db, a.hours or 24)
        elif a.command == "export":
            run_export(db, sys.stdout)
        elif a.command == "remove":
            print(json.dumps(run_remove(db, a.item_url, a.yes)))
            print("deleted and blocked" if a.yes else "nothing changed; add --yes to delete and block it")
        if a.command in ("rss", "gdelt", "purge"):
            run_purge(db, a.keep_days)
        if a.command in ("rss", "gdelt"):
            print("items={} new={} errors={}".format(*result))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

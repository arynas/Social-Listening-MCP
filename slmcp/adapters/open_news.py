"""Read headlines from a database made by slmcp.collector. Read-only, no network.

config.yaml:
  data_source:
    adapter: plugin
    module: slmcp.adapters.open_news:OpenNews
    options: {path: news.db}

Many feeds give no usable time. The post then has the time the collector first saw the item, which is an
estimate: time_from(url) says "published" or "first_seen". Items whose title has expired are not returned.
"""
import sqlite3
from contextlib import closing
from pathlib import Path

from slmcp.adapters.base import Adapter, filter_posts, utc_window
from slmcp.schema import WIB, from_dict

ROWS = """SELECT t.best_time, i.title, i.outlet, i.url, t.time_from
          FROM item_time t JOIN item i ON i.id = t.id
          WHERE t.best_time >= ? AND t.best_time < ? AND TRIM(COALESCE(i.title, '')) <> ''
          ORDER BY t.best_time, i.rowid"""


class OpenNews(Adapter):
    news_text = "headline"

    def __init__(self, path):
        self.path = Path(path).resolve()
        self._marks = {}
        with closing(self._open()) as db:
            view = "SELECT 1 FROM sqlite_master WHERE type='view' AND name='item_time'"
            if not db.execute(view).fetchone():
                raise ValueError(f"{self.path.name} is not a database of slmcp.collector")

    def _open(self):
        db = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=30)
        db.execute("PRAGMA query_only=1")
        return db

    def _rows(self, start, end):
        window = [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in utc_window(start, end)]
        with closing(self._open()) as db:
            rows = db.execute(ROWS, window).fetchall()
        posts = [from_dict({"date": when, "text": title, "source": outlet, "platform": "news", "url": url})
                 for when, title, outlet, url, _ in rows]
        self._marks.update({row[3]: row[4] for row in rows})
        return posts

    def _search(self, keyword, start, end):
        return filter_posts(self._rows(start, end), keyword, start, end)

    def days_with_posts(self, start, end, source):
        if source != "news":
            return set()
        return {post.date.astimezone(WIB).date() for post in self._rows(start, end)}

    def time_from(self, url):
        """"published", "first_seen", or None for an address that no search has read."""
        return self._marks.get(url)

    def coverage(self, start, end):
        """Headlines per outlet with exact and estimated times, and the listed outlets with none."""
        seen = {}
        for post in self._rows(start, end):
            seen.setdefault(post.source, {"published": 0, "first_seen": 0})[self._marks[post.url]] += 1
        with closing(self._open()) as db:
            known = {name for name, in db.execute("SELECT name FROM outlet")}
        return {"outlets": seen, "missing": sorted(known - set(seen))}

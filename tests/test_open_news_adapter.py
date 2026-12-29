"""The adapter for databases of slmcp.collector. Made-up headlines only."""
import sqlite3
from datetime import date

import pytest
from adapter_contract import AdapterContract

from slmcp import collector as c
from slmcp.adapters.open_news import OpenNews
from slmcp.config import build_adapter, load_config
from slmcp.recap import news_recap

DAY = date(2026, 12, 28)


def fill(path, rows, outlets=()):
    db = c.open_db(path)
    for url, title, when, seen, outlet in rows:
        c.save(db, "rss", outlet, url, title, when, seen)
    db.executemany("INSERT INTO outlet VALUES(?)", [(name,) for name in outlets])
    db.commit()
    db.close()
    return path


class TestContract(AdapterContract):
    @pytest.fixture(autouse=True)
    def folder(self, tmp_path):
        self.folder, self.n = tmp_path, 0

    def make(self, posts):
        self.n += 1
        times = [c.iso(p.date) for p in posts]
        return OpenNews(fill(self.folder / f"{self.n}.db",
                             [(p.url, p.text, t, t, p.source) for p, t in zip(posts, times, strict=True)]))


ROWS = [("https://a.example/1", "Banjir di kota", "2026-12-28T01:00:00Z", "2026-12-28T02:00:00Z", "A"),
        ("https://b.example/2", "Banjir di desa", None, "2026-12-28T03:00:00Z", "B"),
        ("https://b.example/3", "", None, "2026-12-28T03:00:00Z", "B")]     # title expired or missing


def test_time_marks_and_coverage(tmp_path):
    adapter = OpenNews(fill(tmp_path / "n.db", ROWS, ["A", "Tanpa Data"]))
    hits = adapter.search("banjir", "2026-12-28", "2026-12-28", today=date(2026, 12, 29))
    assert [(p.source, adapter.time_from(p.url)) for p in hits] == [("A", "published"), ("B", "first_seen")]
    assert adapter.time_from("https://a.example/unknown") is None
    assert adapter.days_with_posts(DAY, DAY, "news") == {DAY}
    assert adapter.days_with_posts(DAY, DAY, "social") == set()
    assert adapter.coverage(DAY, DAY) == {
        "outlets": {"A": {"published": 1, "first_seen": 0}, "B": {"published": 0, "first_seen": 1}},
        "missing": ["Tanpa Data"]}


def test_database_is_only_read(tmp_path):
    path = fill(tmp_path / "n.db", ROWS)
    before = path.read_bytes()
    adapter = OpenNews(path)
    adapter.search("banjir", "2026-12-28", "2026-12-28", today=date(2026, 12, 29))
    db = adapter._open()
    with pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM item")
    db.close()
    assert path.read_bytes() == before


def test_another_database_is_refused(tmp_path):
    sqlite3.connect(tmp_path / "other.db").execute("CREATE TABLE item(id)").connection.close()
    with pytest.raises(ValueError, match="not a database of slmcp.collector"):
        OpenNews(tmp_path / "other.db")


def test_through_the_config_and_recap(tmp_path):
    path, config = fill(tmp_path / "n.db", ROWS), tmp_path / "c.yaml"
    config.write_text("data_source: {adapter: plugin, module: 'slmcp.adapters.open_news:OpenNews', "
                      f"options: {{path: '{path.as_posix()}'}}}}\n"
                      "model: {endpoint: 'http://127.0.0.1:8000/v1', name: x}\ntoday: 2026-12-29\n")
    recap = news_recap(build_adapter(load_config(config)), "banjir", "2026-12-28", "2026-12-28",
                       today="2026-12-29")
    assert recap["total"] == 2

import asyncio
import json
import sys
from datetime import date
from pathlib import Path

import pytest
from mcp import Client

from slmcp.adapters.csv_json import FileAdapter
from slmcp.adapters.rss import RssAdapter
from slmcp.config import ConfigError, build_adapter, load_config, parse_config
from slmcp.server import build_server

ROOT = Path(__file__).parent.parent
MODEL = {"endpoint": "http://localhost:8000/v1", "name": "Qwen3.6-27B"}


def write(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_example_config_loads_and_builds_the_csv_adapter():
    config = load_config(ROOT / "config.example.yaml")
    assert config.model.name == "Qwen3.6-27B" and config.model.api_key() is None
    assert config.max_analysis_days is None
    adapter = build_adapter(config)
    assert isinstance(adapter, FileAdapter) and adapter.skipped == 0 and len(adapter.posts) == 80


def test_switching_adapter_needs_only_a_config_change(tmp_path):
    feed = ROOT / "tests" / "fixtures" / "feed_rss.xml"
    jsonl = tmp_path / "posts.jsonl"
    jsonl.write_text(json.dumps({"date": "2026-11-09T08:00:00+07:00", "text": "Jalur sepeda baru",
                                 "source": "Media Contoh", "platform": "news",
                                 "url": "https://example.com/1"}) + "\n")
    rss = build_adapter(load_config(write(tmp_path, f"data_source: {{adapter: rss, path: {feed}}}\n"
                                                    "model: {endpoint: 'http://x/v1', name: m}\n")))
    js = build_adapter(load_config(write(tmp_path, "data_source: {adapter: jsonl, path: posts.jsonl}\n"
                                                   "model: {endpoint: 'http://x/v1', name: m}\n")))
    assert isinstance(rss, RssAdapter) and isinstance(js, FileAdapter)
    today = date(2026, 11, 10)
    assert len(rss.search("jalur sepeda", "2026-11-09", "2026-11-09", today=today)) == 1
    assert len(js.search("jalur sepeda", "2026-11-09", "2026-11-09", today=today)) == 1


def test_columns_defaults_and_assume_tz_reach_the_adapter(tmp_path):
    (tmp_path / "other.csv").write_text("created_at,content,link\n2026-11-09 08:00,Banjir,https://example.com/1\n")
    config = load_config(write(tmp_path, """
data_source:
  adapter: csv
  path: other.csv
  columns: {created_at: date, content: text, link: url}
  defaults: {platform: news, source: Media Contoh}
  assume_tz: Asia/Jakarta
model: {endpoint: 'http://x/v1', name: m}
"""))
    [post] = build_adapter(config).posts
    assert post.date_wib.hour == 8 and post.source == "Media Contoh"


@pytest.mark.parametrize("model", [
    {**MODEL, "api_key": "sk-123"}, {**MODEL, "token": "abc"}, {**MODEL, "headers": {"x_secret": "s"}},
])
def test_key_like_fields_with_a_value_are_refused(tmp_path, model):
    with pytest.raises(ConfigError, match="don't put keys"):
        parse_config({"data_source": {"adapter": "csv", "path": str(ROOT / "config.example.yaml")},
                      "model": model})


def test_api_key_comes_from_the_named_environment_variable(monkeypatch):
    raw = {"data_source": {"adapter": "csv", "path": str(ROOT / "examples" / "posts_sample.csv")},
           "model": {**MODEL, "api_key_env": "SLMCP_TEST_KEY", "api_key": ""}}
    config = parse_config(raw)
    monkeypatch.delenv("SLMCP_TEST_KEY", raising=False)
    with pytest.raises(ConfigError, match="not set"):
        config.model.api_key()
    monkeypatch.setenv("SLMCP_TEST_KEY", "value-from-env")
    assert config.model.api_key() == "value-from-env"


@pytest.mark.parametrize("raw, match", [
    ([], "mapping"),
    ({"model": MODEL}, "data_source: missing"),
    ({"data_source": {"adapter": "excel", "path": "x"}, "model": MODEL}, "adapter"),
    ({"data_source": {"adapter": "csv"}, "model": MODEL}, "at least one file path"),
    ({"data_source": {"adapter": "csv", "path": "nope.csv"}, "model": MODEL}, "does not exist"),
    ({"data_source": {"adapter": "rss"}, "model": MODEL}, "rss source needs"),
    ({"data_source": {"adapter": "rss", "url": "https://example.com/rss"},
      "model": {"name": "m"}}, "endpoint"),
    ({"data_source": {"adapter": "rss", "url": "https://example.com/rss"},
      "model": {"endpoint": "http://x/v1"}}, "model.name"),
    ({"data_source": {"adapter": "rss", "url": "https://example.com/rss"}, "model": MODEL,
      "timezone": "Mars/Base"}, "time zone"),
    ({"data_source": {"adapter": "rss", "url": "https://example.com/rss", "columns": "x"}, "model": MODEL},
     "columns"),
])
def test_bad_configs_are_refused_with_the_field_name(raw, match):
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


def test_invalid_yaml_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(write(tmp_path, "data_source: [unclosed\n"))


@pytest.mark.parametrize("invalid", [0, -1, True, "31", 3.5])
def test_analysis_limit_requires_a_positive_integer(invalid):
    raw = {"data_source": {"adapter": "csv", "path": str(ROOT / "examples" / "posts_sample.csv")},
           "model": MODEL, "max_analysis_days": invalid}
    with pytest.raises(ConfigError, match="max_analysis_days: give a positive integer"):
        parse_config(raw)


def test_plugin_loaded_from_yaml_serves_synthetic_posts_through_mcp(tmp_path, monkeypatch):
    (tmp_path / "test_example_adapter.py").write_text("""
import os
from slmcp.adapters.memory import MemoryAdapter
from slmcp.schema import from_dict

class ExampleAdapter(MemoryAdapter):
    def __init__(self, *, text, api_key_env):
        if not os.getenv(api_key_env):
            raise RuntimeError("Example adapter environment is missing")
        super().__init__([from_dict({
            "date": "2026-11-09T08:00:00+07:00", "text": text, "source": "Example",
            "platform": "news", "url": "https://example.test/post",
        })])
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("SLMCP_EXAMPLE_KEY", "synthetic-test-value")
    config = load_config(write(tmp_path, """
data_source:
  adapter: plugin
  module: test_example_adapter:ExampleAdapter
  options:
    text: Jalur sepeda baru
    api_key_env: SLMCP_EXAMPLE_KEY
model: {endpoint: 'http://x/v1', name: m}
today: 2026-11-10
"""))
    assert "test_example_adapter" not in sys.modules
    assert config.data_source.options["api_key_env"] == "SLMCP_EXAMPLE_KEY"

    async def recap():
        async with Client(build_server(config)) as client:
            result = await client.call_tool("news_recap", {"keyword": "jalur sepeda", "period": "kemarin"})
            assert not result.is_error
            return json.loads(result.content[0].text)

    result = asyncio.run(recap())
    assert result["total"] == 1 and result["start_date"] == "2026-11-09"
    assert result["samples"][0]["url"] == "https://example.test/post"


@pytest.mark.parametrize(("fields", "message"), [
    ({}, "package.module:AdapterClass"),
    ({"module": "./adapter.py:Example"}, "package.module:AdapterClass"),
    ({"module": "package:Example:Extra"}, "package.module:AdapterClass"),
    ({"module": "package:Example", "options": []}, "mapping of constructor argument names"),
    ({"module": "package:Example", "options": {1: "x"}}, "mapping of constructor argument names"),
    ({"module": "package:Example", "path": "posts.csv"}, "use options"),
    ({"module": "package:Example", "options": {"password": "private-value"}}, "don't put keys"),
    ({"module": "package:Example", "options": {"nested": [{"password_env": "not-a-variable"}]}},
     r"password_env: name an environment variable"),
])
def test_invalid_plugin_config_does_not_disclose_values(fields, message):
    with pytest.raises(ConfigError, match=message) as exc:
        parse_config({"data_source": {"adapter": "plugin", **fields}, "model": MODEL})
    assert "private-value" not in str(exc.value) and "not-a-variable" not in str(exc.value)


@pytest.mark.parametrize(("module", "options", "message"), [
    ("missing_example_plugin:Example", {}, "could not load the module"),
    ("slmcp.adapters.memory:Missing", {}, "named class was not found"),
    ("pathlib:Path", {}, "must implement the Adapter interface"),
    ("slmcp.adapters.base:Adapter", {}, "must implement the Adapter interface"),
    ("slmcp.adapters.memory:MemoryAdapter", {"unknown": True}, "could not initialize the adapter"),
])
def test_invalid_adapter_targets_and_options_fail_at_build(module, options, message):
    config = parse_config({"data_source": {"adapter": "plugin", "module": module, "options": options},
                           "model": MODEL})
    with pytest.raises(ConfigError, match=message):
        build_adapter(config)


def test_constructor_exception_hides_its_details(tmp_path, monkeypatch):
    (tmp_path / "test_failing_adapter.py").write_text("""
from slmcp.adapters.memory import MemoryAdapter

class ExampleAdapter(MemoryAdapter):
    def __init__(self):
        raise ValueError("private-value")
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    config = parse_config({
        "data_source": {"adapter": "plugin", "module": "test_failing_adapter:ExampleAdapter"},
        "model": MODEL,
    })
    with pytest.raises(ConfigError, match="could not initialize the adapter") as exc:
        build_adapter(config)
    assert "private-value" not in str(exc.value) and exc.value.__suppress_context__

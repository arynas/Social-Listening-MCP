"""Operator-configured data sources and chat-scoped access checks."""

import hmac
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from slmcp.schema import WIB


class SourceConfigError(ValueError):
    """The operator's data source configuration could not be used."""


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    mcp_url: str
    today: str | None = None
    access_code_env: str | None = None
    report_access_env: str | None = None

    def reference_date(self):
        return self.today or datetime.now(WIB).date().isoformat()


def _source(key, raw, default_url):
    if not isinstance(raw, dict):
        raise SourceConfigError("Set each data source to a mapping.")
    allowed = {"label", "today"} if key == "default" else {
        "label", "today", "mcp_url", "access_code_env", "report_access_env",
    }
    if set(raw) - allowed:
        raise SourceConfigError("The data source contains unsupported fields.")
    label = raw.get("label")
    if not isinstance(label, str) or not label.strip():
        raise SourceConfigError("Set a nonempty label for each data source.")
    today = raw.get("today")
    if today is not None:
        try:
            today = date.fromisoformat(str(today)).isoformat()
        except ValueError:
            raise SourceConfigError("Set today to YYYY-MM-DD or leave it empty for the WIB date.") from None
    if key == "default":
        return Source(key, label.strip(), default_url, today)
    env_name = raw.get("access_code_env")
    if not isinstance(env_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        raise SourceConfigError("Set access_code_env to the name of an environment variable.")
    url = raw.get("mcp_url")
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        if (parts is None or parts.scheme not in {"http", "https"} or not parts.hostname
                or not parts.path or "@" in parts.netloc or parts.query or parts.fragment):
            raise ValueError
        _ = parts.port
    except ValueError:
        raise SourceConfigError("Set a plain HTTP(S) MCP URL in mcp_url.") from None
    report_env = raw.get("report_access_env")
    if report_env is not None:
        if (not isinstance(report_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", report_env)
                or report_env == env_name or parts.hostname not in {"127.0.0.1", "localhost", "::1"}):
            raise SourceConfigError("Protected reports require a separate variable and a loopback MCP URL.")
    return Source(key, label.strip(), url, today, env_name, report_env)


def load_sources(default_url, path=None):
    """Load one public source and optional locked sources. A config may only name an access-code variable."""
    if not path:
        return (Source("default", "Sumber utama", default_url),)
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        raise SourceConfigError("Could not read the data source config.") from None
    if not isinstance(raw, dict) or not raw or "default" not in raw:
        raise SourceConfigError("The data source config needs a default entry.")
    extras = [key for key in raw if key != "default"]
    if any(not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", key) for key in extras):
        raise SourceConfigError("Use lowercase identifiers for additional data sources.")
    sources = tuple(_source(key, raw[key], default_url) for key in ("default", *extras))
    if len({source.label for source in sources}) != len(sources):
        raise SourceConfigError("Use a distinct label for each data source.")
    if any(source.mcp_url == default_url for source in sources[1:]):
        raise SourceConfigError("Give additional data sources separate MCP URLs.")
    return sources


def unlock_sources(sources, code):
    matches = []
    if code:
        for source in sources:
            expected = os.getenv(source.access_code_env, "") if source.access_code_env else ""
            if expected and hmac.compare_digest(expected.encode("utf-8"), code.encode("utf-8")):
                matches.append(source.key)
    return matches


def visible_sources(sources, grants):
    return {
        source.key: source for source in sources
        if source.access_code_env is None or (source.key in grants and os.getenv(source.access_code_env))
    }

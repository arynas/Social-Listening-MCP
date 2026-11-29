"""Optional look for the Streamlit demo, loaded from a folder named by SLMCP_THEME_DIR.

The folder may hold:
  theme.json  texts and options (all optional):
              {"page_title", "title", "title_accent", "subtitle", "greeting", "intro",
               "logo": "logo.png", "header_logo": "wordmark.png",
               "sidebar": "auto" | "expanded" | "collapsed"}
  style.css   extra CSS for the page
  the image files named in theme.json (PNG, SVG or JPEG): "logo" for the empty-chat greeting and the
  browser tab, "header_logo" shown above the title

Without a folder the page uses the neutral defaults below. Brand assets stay outside the repository.
"""

import base64
import json
from html import escape
from pathlib import Path

DEFAULTS = {
    "page_title": "Social Listening MCP demo",
    "title": "Social Listening MCP",
    "title_accent": "",
    "subtitle": "",
    "greeting": "",
    "intro": "",
    "logo": "",
    "header_logo": "",
    "sidebar": "auto",
}
LOGO_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


class ThemeError(ValueError):
    """The theme folder exists but cannot be used."""


def load_theme(folder):
    """Theme settings, CSS text and logo data URI. folder may be None or empty for the defaults."""
    theme = dict(DEFAULTS, css="", logo_uri="", header_logo_uri="")
    if not folder:
        return theme
    root = Path(folder).expanduser()
    if not root.is_dir():
        raise ThemeError(f"Theme folder not found: {root}")
    config = root / "theme.json"
    if config.is_file():
        try:
            values = json.loads(config.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise ThemeError(f"theme.json is not valid JSON: {error.msg}") from error
        unknown = set(values) - set(DEFAULTS)
        if unknown:
            raise ThemeError(f"Unknown theme.json keys: {', '.join(sorted(unknown))}")
        theme.update({key: str(value) for key, value in values.items()})
    if theme["sidebar"] not in ("auto", "expanded", "collapsed"):
        raise ThemeError("sidebar must be auto, expanded or collapsed")
    css = root / "style.css"
    if css.is_file():
        theme["css"] = css.read_text(encoding="utf-8")
    for key in ("logo", "header_logo"):
        if theme[key]:
            theme[f"{key}_uri"] = image_uri(root, theme[key], key)
    return theme


def image_uri(root, name, key):
    """A data URI for an image file inside the theme folder."""
    image = (root / name).resolve()
    if root.resolve() not in image.parents or image.suffix.lower() not in LOGO_TYPES or not image.is_file():
        raise ThemeError(f"{key} must be a PNG, SVG or JPEG file inside the theme folder")
    data = base64.b64encode(image.read_bytes()).decode()
    return f"data:{LOGO_TYPES[image.suffix.lower()]};base64,{data}"


def header_html(theme):
    """Title (with an optional accent word) and subtitle as HTML, with all texts escaped."""
    title, accent = escape(theme["title"]), escape(theme["title_accent"])
    if accent and accent in title:
        title = title.replace(accent, f'<span class="app-accent">{accent}</span>', 1)
    subtitle = f'<p class="app-subtitle">{escape(theme["subtitle"])}</p>' if theme["subtitle"] else ""
    brand = (f'<img class="app-brand" src="{theme["header_logo_uri"]}" alt="">'
             if theme["header_logo_uri"] else "")
    return f'<div class="app-header">{brand}<h1 class="app-title">{title}</h1>{subtitle}</div>'


def welcome_html(theme):
    """Empty-chat greeting with the optional logo; empty when the theme sets no greeting."""
    if not theme["greeting"]:
        return ""
    logo = f'<div class="app-logo"><img src="{theme["logo_uri"]}" alt=""></div>' if theme["logo_uri"] else ""
    intro = f'<p class="app-intro">{escape(theme["intro"])}</p>' if theme["intro"] else ""
    return f'<div class="app-welcome">{logo}<h2>{escape(theme["greeting"])}</h2>{intro}</div>'

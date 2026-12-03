"""Server-side access and session-local downloads for protected reports."""

import base64
import re
from urllib.parse import urlsplit

from httpx2 import Client, HTTPError

from slmcp.report_jobs import FORMATS, REPORT_OWNER, REPORT_TOKEN


def report_headers(key, owner):
    return {REPORT_TOKEN: key, REPORT_OWNER: owner}


def report_request(mcp_url, report_id, headers, *, approve=False, retry=False, filename=None,
                   final_review=False, decision=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", report_id or ""):
        raise ValueError("Invalid report identifier.")
    if filename is not None and filename not in FORMATS:
        raise ValueError("Invalid report format.")
    parts = urlsplit(mcp_url)
    resource = "final-review" if final_review else filename or "approval"
    url = f"{parts.scheme}://{parts.netloc}/reports/{report_id}/{resource}"
    with Client(headers=headers, timeout=20, trust_env=False, follow_redirects=False) as http:
        response = http.request("POST" if approve or decision is not None else "GET", url,
                                params={"retry": "1"} if retry else None, json=decision)
        response.raise_for_status()
        return response.content if filename else response.json()


def attachment_html(filename, data):
    """Keep bytes in the authorized WebSocket; avoid Streamlit's shared media URL for these files."""
    mime = FORMATS[filename]
    encoded = base64.b64encode(data).decode("ascii")
    ext = filename.rsplit(".", 1)[1].upper()
    return (f'<a download="{filename}" href="data:{mime};base64,{encoded}" '
            f'style="font:16px sans-serif">Simpan {ext}</a>')


ACCESS_ERRORS = (HTTPError, ValueError)

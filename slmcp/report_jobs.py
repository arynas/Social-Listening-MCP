"""Approval, background execution and checked report downloads for Streamable HTTP."""

import hmac
import json
import logging
import re
import secrets
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

log = logging.getLogger(__name__)
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
PAGE_HEADERS = {
    **HEADERS,
    # Browsers send Origin: null on form POSTs from a no-referrer page.
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'",
}
FORMATS = {
    "report.pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "report.pdf": "application/pdf",
}
REPORT_TOKEN = "x-slmcp-report-token"
REPORT_OWNER = "x-slmcp-report-owner"


@dataclass(frozen=True)
class ReportRenderer:
    script: Path
    python: str
    source_name: str
    source_url: str

    def __post_init__(self):
        parts = urlsplit(self.source_url)
        if parts.scheme in {"http", "https"} and parts.netloc and not parts.path:
            # The PDF exporter writes an explicit slash for links to the origin root.
            object.__setattr__(self, "source_url", parts._replace(path="/").geturl())

    def __call__(self, inputs, directory):
        source = directory / "report-inputs.json"
        source.write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
        credit = inputs.get("source_credit", {"name": self.source_name, "url": self.source_url})
        subprocess.run(
            [
                self.python,
                str(self.script),
                "build-report",
                "--report-inputs",
                str(source),
                "--name",
                "report",
                "--output-dir",
                str(directory),
                "--source-name",
                credit["name"],
                "--source-url",
                credit["url"],
            ],
            cwd=self.script.parent,
            capture_output=True,
            timeout=180,
            check=True,
        )


class ReportJobs:
    """One renderer per service. Status and completed files survive a process restart."""

    def __init__(self, root, base_url, render, *, access_key=None):
        self.root = Path(root).resolve()
        parsed = urlsplit(base_url)
        loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path.rstrip("/")
            or parsed.query
            or parsed.fragment
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
        ):
            raise ValueError("report base URL must be an HTTPS origin, or an HTTP loopback origin")
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.render = render
        if access_key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{32,}", access_key):
            raise ValueError("protected reports require a URL-safe service key of at least 32 characters")
        self.access_key = access_key
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "reports.sqlite3"
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, approval TEXT UNIQUE NOT NULL, "
                "inputs TEXT NOT NULL, state TEXT NOT NULL, owner TEXT)"
            )
            if "owner" not in {row["name"] for row in db.execute("PRAGMA table_info(reports)")}:
                db.execute("ALTER TABLE reports ADD COLUMN owner TEXT")
            db.execute("UPDATE reports SET state = 'failed' WHERE state IN ('queued', 'rendering')")
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="report-render")

    def connect(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        return db

    @property
    def protected(self):
        return self.access_key is not None

    def owner_for(self, headers):
        if not self.protected or not headers:
            return None
        provided = headers.get(REPORT_TOKEN, "").encode()
        owner = headers.get(REPORT_OWNER, "")
        if hmac.compare_digest(provided, self.access_key.encode()) and re.fullmatch(r"[0-9a-f]{64}", owner):
            return owner
        return None

    def create(self, inputs, *, owner=None):
        if self.protected and owner is None:
            raise ValueError("Protected reports require an owner.")
        if self.protected and isinstance(self.render, ReportRenderer):
            credit = {"name": self.render.source_name, "url": self.render.source_url}
            inputs = {**inputs, "source_credit": credit}
        report_id, approval = (secrets.token_urlsafe(24) for _ in range(2))
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO reports (id, approval, inputs, state, owner) "
                "VALUES (?, ?, ?, 'awaiting_approval', ?)",
                (report_id, approval, json.dumps(inputs, ensure_ascii=False), owner),
            )
        result = self.preview(report_id, "awaiting_approval", inputs)
        if not self.protected:
            result["approval_url"] = f"{self.origin}/reports/approve/{approval}"
        return result

    @staticmethod
    def preview(report_id, state, inputs):
        result = {
            "report_id": report_id,
            "status": state,
            "query": inputs["query"],
            "pages": len(inputs["outline"]),
            "outline": [s["title"] for s in inputs["outline"]],
            "warnings": inputs["warnings"],
        }
        if inputs["data_available"]:
            result["summary"] = {"total": inputs["facts"]["total"], "peak": inputs["facts"]["peak"]}
        return result

    def find(self, *, report_id=None, approval=None, owner=None):
        if self.protected and owner is None:
            return None
        with closing(self.connect()) as db:
            return db.execute(
                "SELECT * FROM reports WHERE (id = ? OR approval = ?) AND owner IS ?",
                (report_id, approval, owner),
            ).fetchone()

    def status(self, report_id, *, owner=None):
        job = self.find(report_id=report_id, owner=owner)
        if job is None:
            return {"error": "Report not found"}
        result = {"report_id": report_id, "status": job["state"]}
        if job["state"] == "ready":
            if self.protected:
                result["formats"] = ["pptx", "pdf"]
            else:
                result["downloads"] = {
                    ext: f"{self.origin}/reports/{report_id}/report.{ext}" for ext in ("pptx", "pdf")
                }
        if job["state"] == "failed":
            result["message"] = "Rendering or verification failed. Use the original approval page to retry."
        return result

    def approve(self, job, *, retry=False):
        expected = "failed" if retry else "awaiting_approval"
        with closing(self.connect()) as db, db:
            queued = db.execute(
                "UPDATE reports SET state = 'queued' WHERE id = ? AND state = ?",
                (job["id"], expected),
            ).rowcount
        if queued:
            try:
                self.executor.submit(self.run, job["id"], json.loads(job["inputs"]))
            except RuntimeError:
                self.set_state(job["id"], "failed")
                return False
        return bool(queued)

    def set_state(self, report_id, state):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE reports SET state = ? WHERE id = ?", (state, report_id))

    def run(self, report_id, inputs):
        try:
            self.set_state(report_id, "rendering")
            with TemporaryDirectory(prefix="work-", dir=self.root) as staging:
                directory = Path(staging)
                self.render(inputs, directory)
                receipt = json.loads((directory / "check_report.json").read_text(encoding="utf-8"))
                if receipt.get("status") != "pass" or any(
                    (directory / name).stat().st_size == 0 for name in FORMATS
                ):
                    raise ValueError("report exports did not pass checks")
                destination = self.root / report_id
                destination.mkdir(exist_ok=True)
                for name in (*FORMATS, "check_report.json"):
                    (directory / name).replace(destination / name)
            self.set_state(report_id, "ready")
        except Exception:
            log.exception("Report rendering failed")
            self.set_state(report_id, "failed")


def approval_page(job, jobs, *, queued=False):
    inputs = json.loads(job["inputs"])
    query = inputs["query"]
    state = job["state"]
    title = escape(query["keyword"])
    dates = f"{escape(query['start_date'])} to {escape(query['end_date'])} (WIB)"
    outline = "".join(f"<li>{escape(s['title'])}</li>" for s in inputs["outline"])
    notes = "".join(f"<li>{escape(line)}</li>" for line in inputs["warnings"])
    summary = ""
    if inputs["data_available"]:
        facts = inputs["facts"]
        summary = f"<p>{facts['total']:,} headlines.</p>"
        if facts["peak"]:
            peak = facts["peak"]
            summary += f"<p>Peak: {peak['count']:,} headlines on {escape(peak['at'])}.</p>"
    if queued or state in {"queued", "rendering"}:
        action = '<p>Sedang diproses. <a href="?">Check status</a>.</p>'
    elif state == "ready":
        links = jobs.status(job["id"])["downloads"]
        action = "".join(
            f'<p><a href="{escape(url)}">Download {ext.upper()}</a></p>' for ext, url in links.items()
        )
    else:
        label = "Retry rendering" if state == "failed" else "Approve outline and render"
        form_action = "?retry=1" if state == "failed" else "?"
        action = f'<form method="post" action="{form_action}"><button type="submit">{label}</button></form>'
        if state == "failed":
            action = "<p>Rendering or verification failed.</p>" + action
    return HTMLResponse(
        f'<!doctype html><html lang="en"><meta charset="utf-8"><title>Report approval</title>'
        f"<main><h1>{title}</h1><p>{dates}</p>{summary}<h2>Report outline</h2><ol>{outline}</ol>"
        f"<h2>Data notes</h2><ul>{notes}</ul>{action}</main></html>",
        status_code=202 if queued else 200,
        headers=PAGE_HEADERS,
    )


def add_report_routes(server, jobs):
    @server.custom_route("/reports/{report_id}/approval", methods=["GET", "POST"], include_in_schema=False)
    async def private_approval(request):
        if not jobs.protected:
            return PlainTextResponse("Report not found", status_code=404, headers=HEADERS)
        owner = jobs.owner_for(request.headers)
        if owner is None:
            return PlainTextResponse("Report access denied", status_code=403, headers=HEADERS)
        report_id = request.path_params["report_id"]
        job = jobs.find(report_id=report_id, owner=owner)
        if job is None:
            return PlainTextResponse("Report not found", status_code=404, headers=HEADERS)
        retry = request.query_params.get("retry") == "1"
        queued = request.method == "POST" and jobs.approve(job, retry=retry)
        status = jobs.status(report_id, owner=owner)
        view = jobs.preview(report_id, status["status"], json.loads(job["inputs"]))
        return JSONResponse({**view, **status}, status_code=202 if queued else 200, headers=HEADERS)

    @server.custom_route("/reports/approve/{approval}", methods=["GET", "POST"], include_in_schema=False)
    async def approve(request):
        if jobs.protected:
            return PlainTextResponse("Report access denied", status_code=403, headers=HEADERS)
        if request.method == "POST" and request.headers.get("origin") != jobs.origin:
            return PlainTextResponse("Wrong approval origin", status_code=403, headers=HEADERS)
        job = jobs.find(approval=request.path_params["approval"])
        if job is None:
            return PlainTextResponse("Report not found", status_code=404, headers=HEADERS)
        retry = request.query_params.get("retry") == "1"
        queued = request.method == "POST" and jobs.approve(job, retry=retry)
        return approval_page(jobs.find(report_id=job["id"]), jobs, queued=queued)

    @server.custom_route("/reports/{report_id}/{filename}", methods=["GET"], include_in_schema=False)
    async def download(request):
        filename = request.path_params["filename"]
        owner = jobs.owner_for(request.headers)
        if jobs.protected and owner is None:
            return PlainTextResponse("Report access denied", status_code=403, headers=HEADERS)
        job = jobs.find(report_id=request.path_params["report_id"], owner=owner)
        if filename not in FORMATS or job is None or job["state"] != "ready":
            return PlainTextResponse("Report file not found", status_code=404, headers=HEADERS)
        path = jobs.root / job["id"] / filename
        if not path.is_file():
            return PlainTextResponse("Report file not found", status_code=404, headers=HEADERS)
        return FileResponse(path, media_type=FORMATS[filename], filename=filename, headers=HEADERS)

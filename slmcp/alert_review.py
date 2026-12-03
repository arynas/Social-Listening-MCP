"""Versioned alert review with a local-only simulated outbox."""

import argparse
import hmac
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from slmcp.actions import execute_checked_action, valid_digest
from slmcp.alert_filter import stable_id
from slmcp.analyst import openai_analyst, parse_model_json
from slmcp.config import load_config
from slmcp.draft_validation import validate_alert
from slmcp.orchestrator import read_json

PENDING = "awaiting_approval"
COPY = {
    "volume": ("Volume meningkat terhadap baseline.", "Cek harian mendeteksi lonjakan volume."),
    "negative": (
        "Volume berlabel negatif meningkat terhadap baseline.",
        "Cek harian mendeteksi lonjakan postingan berlabel negatif.",
    ),
    "data_missing": ("Cakupan periode ini belum lengkap.", "Cek harian menemukan celah cakupan."),
}
SENTIMENT_WARNING = "Label sentimen bersifat perkiraan dan perlu ditinjau."
CHOICE_OBJECT = re.compile(r'\{\s*"choice"\s*:\s*[01]\s*\}')


class AlertError(ValueError):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def validate_candidate(trace):
    try:
        draft, candidate = trace["approval_draft"], trace["candidate_id"]
        if (
            trace["status"] != "pass"
            or not valid_digest(candidate)
            or trace["event_id"] != candidate
            or trace["issues"]
            or trace["draft_sha256"] != stable_id(draft)
            or draft["scope"] != {**trace["scope"], "timezone": "Asia/Jakarta"}
            or draft["kind"] not in COPY
        ):
            raise AlertError("validation_required")
        coverage = trace.get("coverage", "missing" if draft["kind"] == "data_missing" else "complete")
        result = {"coverage": coverage, "data_through": trace["data_through"]}
        if validate_alert(draft, draft, result)["status"] != "pass":
            raise AlertError("validation_required")
    except (KeyError, TypeError, AttributeError) as error:
        raise AlertError("validation_required") from error
    return draft


def choose_copy(trace, *, chat=None, choice=None):
    draft = validate_candidate(trace)
    options = COPY[draft["kind"]]
    if chat is not None and choice is None:
        reply = chat(
            [
                {"role": "system", "content": 'Select a concise alert sentence. Return JSON: {"choice":0}.'},
                {"role": "user", "content": json.dumps(dict(enumerate(options)), ensure_ascii=False)},
            ]
        )
        try:
            parsed = parse_model_json(reply)
        except json.JSONDecodeError:
            # A provider may put its reasoning before the structured answer. Only the choice is used.
            matches = list(CHOICE_OBJECT.finditer(reply))
            if len(matches) != 1 or reply[matches[0].end():].strip() not in ("", "```"):
                raise AlertError("invalid_alert_copy") from None
            parsed = json.loads(matches[0].group())
        if not isinstance(parsed, dict) or set(parsed) != {"choice"}:
            raise AlertError("invalid_alert_copy")
        choice = parsed["choice"]
    if choice is None:
        choice = 0
    if type(choice) is not int or not 0 <= choice < len(options):
        raise AlertError("invalid_alert_copy")
    return options[choice]


def render_alert(view):
    draft = view["draft"]
    scope = draft["scope"]
    lines = [f"{scope['topic']} · {scope['start']}–{scope['end']} WIB · v{view['version']}", view["summary"]]
    lines.extend(f"{name.replace('_', ' ')}: {value}" for name, value in draft["figures"].items())
    lines.extend(draft["warnings"])
    if draft["kind"] == "negative" and SENTIMENT_WARNING not in lines:
        lines.append(SENTIMENT_WARNING)
    lines.extend(draft["links"])
    return "\n".join(lines)


SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    id TEXT, version INTEGER, digest TEXT NOT NULL, state TEXT NOT NULL, checked TEXT NOT NULL,
    summary TEXT NOT NULL, expires TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', PRIMARY KEY(id, version)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, version INTEGER NOT NULL,
    event TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY, version INTEGER NOT NULL, digest TEXT NOT NULL, receipt TEXT NOT NULL
);
"""


class AlertReviews:
    def __init__(self, path, *, clock=lambda: datetime.now(UTC)):
        self.path, self.clock = path, clock
        with self.transaction() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def event(db, case, version, event, detail):
        db.execute(
            "INSERT INTO events(id,version,event,detail) VALUES (?,?,?,?)",
            (case, version, event, json.dumps(detail, ensure_ascii=False)),
        )

    @staticmethod
    def current(db, case):
        row = db.execute(
            "SELECT * FROM versions WHERE id=? ORDER BY version DESC LIMIT 1", (case,)
        ).fetchone()
        if row is None:
            raise AlertError("alert_not_found", 404)
        return row

    def view(self, db, row, *, superseded=False):
        state = "superseded" if superseded else row["state"]
        if state == PENDING and self.clock() >= datetime.fromisoformat(row["expires"]):
            state = "expired"
        receipt = db.execute(
            "SELECT receipt FROM outbox WHERE id=? AND version=?", (row["id"], row["version"])
        ).fetchone()
        view = {key: row[key] for key in ("id", "version", "digest", "summary", "note")} | {
            "state": state,
            "draft": json.loads(row["checked"])["approval_draft"],
            "receipt": json.loads(receipt[0]) if receipt else None,
        }
        return {**view, "text": render_alert(view)}

    def publish(self, trace, summary, *, initial_only=False):
        draft = validate_candidate(trace)
        if summary not in COPY[draft["kind"]]:
            raise AlertError("invalid_alert_copy")
        case = trace["candidate_id"]
        with self.transaction() as db:
            previous = db.execute(
                "SELECT * FROM versions WHERE id=? ORDER BY version DESC LIMIT 1", (case,)
            ).fetchone()
            if previous:
                saved = json.loads(previous["checked"])
                if saved != trace:
                    raise AlertError("alert_evidence_changed")
                if initial_only or previous["summary"] == summary:
                    return self.view(db, previous)
                if previous["state"] != "changes_requested":
                    raise AlertError("revision_not_requested")
            version = previous["version"] + 1 if previous else 1
            digest = stable_id([case, version, trace, summary])
            expires = (self.clock() + timedelta(hours=24)).isoformat()
            db.execute(
                "INSERT INTO versions(id,version,digest,state,checked,summary,expires) "
                "VALUES (?,?,?,?,?,?,?)",
                (case, version, digest, PENDING, json.dumps(trace, ensure_ascii=False), summary, expires),
            )
            self.event(db, case, version, "validated_draft", {"digest": digest})
            return self.view(db, self.current(db, case))

    def stage(self, trace, chat):
        validate_candidate(trace)
        try:
            return self.get(trace["candidate_id"])
        except AlertError as error:
            if error.code != "alert_not_found":
                raise
        return self.publish(trace, choose_copy(trace, chat=chat), initial_only=True)

    def list(self):
        with self.transaction() as db:
            rows = db.execute("SELECT id, MAX(version) FROM versions GROUP BY id ORDER BY id").fetchall()
            return [self.view(db, self.current(db, row[0])) for row in rows]

    def get(self, case, version=None):
        with self.transaction() as db:
            current = self.current(db, case)
            if version is None or version == current["version"]:
                return self.view(db, current)
            old = db.execute("SELECT * FROM versions WHERE id=? AND version=?", (case, version)).fetchone()
            if old is None:
                raise AlertError("alert_not_found", 404)
            return self.view(db, old, superseded=True)

    def decide(self, case, proposal):
        version, digest, op = (proposal.get(k) for k in ("version", "digest", "operation"))
        note = proposal.get("note", "")
        if (
            type(version) is not int
            or not valid_digest(digest)
            or op not in ("approve", "reject", "changes")
            or not isinstance(note, str)
            or len(note) > 300
            or (op == "changes" and not note.strip())
        ):
            raise AlertError("invalid_decision", 400)
        conflict = None
        with self.transaction() as db:
            row = self.current(db, case)
            view = self.view(db, row)
            if version != row["version"] or not hmac.compare_digest(digest, row["digest"]):
                conflict = "version_mismatch"
            elif view["state"] == "approved" and op == "approve":
                return view
            elif view["state"] != PENDING:
                conflict = "alert_closed"
            if conflict:
                self.event(db, case, version, "decision_held", {"code": conflict, "operation": op})
            elif op != "approve":
                state = "rejected" if op == "reject" else "changes_requested"
                db.execute(
                    "UPDATE versions SET state=?, note=? WHERE id=? AND version=?",
                    (state, note, case, version),
                )
                self.event(db, case, version, state, {})
                return self.view(db, self.current(db, case))
            else:
                trace = json.loads(row["checked"])
                try:
                    validate_candidate(trace)
                except AlertError:
                    checked = False
                else:
                    checked = stable_id([case, version, trace, row["summary"]]) == digest
                action = {
                    "kind": "simulate_alert_delivery",
                    "target": "local_alert_outbox",
                    "scope": {"alert_count": 1},
                    "version": version,
                    "digest": digest,
                }

                def simulate(_):
                    receipt = {
                        "mode": "simulation",
                        "version": version,
                        "digest": digest,
                        "at": self.clock().isoformat(),
                    }
                    db.execute(
                        "INSERT INTO outbox VALUES (?,?,?,?)", (case, version, digest, json.dumps(receipt))
                    )
                    db.execute(
                        "UPDATE versions SET state='approved', note=? WHERE id=? AND version=?",
                        (note, case, version),
                    )
                    self.event(db, case, version, "simulated_delivery", receipt)
                    return receipt

                result, receipt = execute_checked_action(
                    action,
                    checks_passed=checked,
                    approved=action,
                    current={"version": version, "digest": digest},
                    record=lambda entry: self.event(db, case, version, "action_checked", entry),
                    simulate=simulate,
                )
                if receipt is not None:
                    return self.view(db, self.current(db, case))
                conflict = result["code"]
        raise AlertError(conflict)


def create_app(store, key):
    if len(key or "") < 32:
        raise ValueError("The alert review service requires a private key of at least 32 characters")

    async def inbox(request):
        if not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), f"Bearer {key}".encode()
        ):
            return JSONResponse({"error": "review_access_denied"}, status_code=403)
        case = request.path_params.get("case")
        try:
            if request.method == "POST":
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > 4096:
                        raise AlertError("invalid_decision", 400)
                    body.extend(chunk)
                proposal = json.loads(body)
                if not isinstance(proposal, dict):
                    raise AlertError("invalid_decision", 400)
                result = await run_in_threadpool(store.decide, case, proposal)
            elif case:
                version = request.query_params.get("version")
                result = await run_in_threadpool(store.get, case, int(version) if version else None)
            else:
                result = await run_in_threadpool(store.list)
        except AlertError as error:
            return JSONResponse({"error": error.code}, status_code=error.status)
        except ValueError:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    return Starlette(
        routes=[Route("/alerts", inbox), Route("/alerts/{case}", inbox, methods=["GET", "POST"])]
    )


def alert_request(origin, key, case=None, *, version=None, decision=None):
    url = urlsplit(origin)
    if (
        url.scheme != "http"
        or url.hostname not in {"localhost", "127.0.0.1", "::1"}
        or url.username
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or (case and not valid_digest(case))
    ):
        raise AlertError("invalid_review_endpoint", 400)
    path = f"/alerts/{case}" if case else "/alerts"
    if version is not None:
        path += f"?version={int(version)}"
    data = json.dumps(decision).encode() if decision is not None else None
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        with closing(HTTPConnection(url.hostname, url.port, timeout=10)) as http:
            http.request("POST" if data is not None else "GET", path, body=data, headers=headers)
            with http.getresponse() as response:
                payload = json.load(response)
                if response.status != 200:
                    code = (
                        payload.get("error", "review_unavailable")
                        if isinstance(payload, dict)
                        else "review_unavailable"
                    )
                    raise AlertError(code, response.status)
                return payload
    except (OSError, HTTPException, json.JSONDecodeError):
        raise AlertError("review_unavailable", 503) from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, required=True)
    serve.add_argument("--key-env", default="SLMCP_ALERT_REVIEW_KEY")
    stage = commands.add_parser("stage")
    stage.add_argument("trace", type=Path)
    stage.add_argument("--model-config", type=Path)
    stage.add_argument("--choice", type=int, choices=(0, 1))
    args = parser.parse_args(argv)
    store = AlertReviews(args.db)
    if args.command == "serve":
        uvicorn.run(
            create_app(store, os.environ.get(args.key_env)),
            host="127.0.0.1",
            port=args.port,
            access_log=False,
        )
    else:
        trace = read_json(args.trace)
        chat = None
        if args.model_config:
            model = load_config(args.model_config).model
            chat = openai_analyst(model.endpoint, model.name, model.api_key())
        alert = store.publish(trace, choose_copy(trace, chat=chat, choice=args.choice))
        print(json.dumps({k: alert[k] for k in ("id", "version", "state")}))


if __name__ == "__main__":
    main()

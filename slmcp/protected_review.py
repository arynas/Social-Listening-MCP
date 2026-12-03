"""Stage a checked job for human approval in its owning chat."""

import hashlib
import json

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, PlainTextResponse

from slmcp.analyst import PilotError, public_facts
from slmcp.final_review import PENDING, FinalReviews, ReviewConflict, status
from slmcp.orchestrator import MAX_REVISIONS
from slmcp.report_jobs import FORMATS, HEADERS
from slmcp.reviewer import assess_analysis, report_summary


def checked_report(directory, inputs_json):
    """Read checked exports and prepare the same aggregate evidence for either review entry point."""
    inputs = json.loads(inputs_json)
    files = {name: (directory / name).read_bytes() for name in (*FORMATS, "check_report.json")}
    checks = json.loads(files["check_report.json"])
    if (not isinstance(checks, dict) or checks.get("status") != "pass" or checks.get("issues") != []
            or checks.get("expected") != report_summary(inputs)
            or not files["report.pptx"].startswith(b"PK") or not files["report.pdf"].startswith(b"%PDF-")):
        raise ReviewConflict("The report exports must pass the checker before final review")
    files["report-inputs.json"] = inputs_json.encode()
    if inputs["query"].get("source") == "social":
        evidence = {"source": "social", "facts": inputs["facts"]}
    else:
        evidence = {"facts": public_facts(inputs["facts"])}
        if inputs["data_available"]:
            evidence["facts"]["top_stories"] = []
    evidence.update(data_available=inputs["data_available"], warnings=inputs["warnings"])
    return files, checks, inputs, evidence


def checked_job(root, job):
    files, checks, inputs, evidence = checked_report(root / job["id"], job["inputs"])
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    # Include the job ID so an analysis result from another job cannot be submitted here.
    fingerprint = hashlib.sha256(json.dumps([job["id"], hashes], sort_keys=True).encode()).hexdigest()
    return files, checks, inputs, evidence, fingerprint


def validated_drafts(drafts, evidence):
    if not isinstance(drafts, list) or not 1 <= len(drafts) <= MAX_REVISIONS + 1:
        raise PilotError("Submit the reviewed analysis drafts")
    validated = []
    for index, draft in enumerate(drafts, 1):
        if not isinstance(draft, dict) or set(draft) != {"brief", "verdicts"}:
            raise PilotError("Invalid review draft")
        brief = draft["brief"]
        if not isinstance(brief, dict) or set(brief) != {"status", "model", "attempts", "findings"}:
            raise PilotError("Invalid analysis brief")
        model = brief["model"]
        if evidence["data_available"] and (
            not isinstance(model, str) or not model.strip() or len(model) > 120
            or type(brief["attempts"]) is not int or brief["attempts"] not in (1, 2)
        ):
            raise PilotError("Invalid analyst configuration")
        verdicts = []
        submission = json.dumps({"verdicts": draft["verdicts"]})
        findings = assess_analysis(brief, evidence, lambda _, reply=submission: reply, record=verdicts.extend)
        if bool(findings) != (index < len(drafts)) or verdicts != draft["verdicts"]:
            raise PilotError("The submitted review does not resolve all findings")
        validated.append({"brief": brief, "verdicts": verdicts, "findings": findings})
    return validated


def reviewed_artifacts(checks, drafts, evidence):
    drafts = validated_drafts(drafts, evidence)
    review = {"status": "pass", "findings": [], "analysis_reviewed": True,
              "s2_checks": checks, "drafts": drafts}
    return {name: json.dumps(data, ensure_ascii=False, sort_keys=True).encode()
            for name, data in (("analysis.json", drafts[-1]["brief"]), ("review.json", review))}


def review_job(root, store, job, decision=None):
    report = store.get(review_id=job["id"])
    operation = decision.get("operation") if decision is not None else None
    if operation in ("approve", "reject"):
        version = decision.get("version")
        if report is None or type(version) is not int or version != report["version"]:
            raise ReviewConflict("This review version is unavailable")
        if operation == "approve" and report["state"] == PENDING:
            files, _, _, _, _ = checked_job(root, job)
            if any(hashlib.sha256(data).hexdigest() != report["manifest"][f"report/{name}"]
                   for name, data in files.items()):
                raise ReviewConflict("The exports differ from the reviewed version")
        report = store.decide(report["token"], decision.get("digest"), operation, "")
    elif operation == "publish" or report is None:
        files, checks, inputs, evidence, fingerprint = checked_job(root, job)
        if decision is None:
            return {"state": "review_required", "fingerprint": fingerprint, "evidence": evidence}
        if operation != "publish":
            raise PilotError("Select a final review operation")
        if decision.get("fingerprint") != fingerprint:
            raise ReviewConflict("The checked report changed before review")
        files.update(reviewed_artifacts(checks, decision.get("drafts"), evidence))
        report = store.publish_checked_job(job["id"], inputs["query"], files)
    elif decision is not None:
        raise PilotError("Select a final review operation")

    brief = json.loads(store.artifact(report["token"], "analysis.json"))
    return {**status(report), "analysis": brief}


def add_protected_review(server, jobs):
    store = FinalReviews(jobs.root / "final-reviews.sqlite3")

    @server.custom_route(
        "/reports/{report_id}/final-review", methods=["GET", "POST"], include_in_schema=False,
    )
    async def final_review(request):
        owner = jobs.owner_for(request.headers)
        if owner is None:
            return PlainTextResponse("Report access denied", status_code=403, headers=HEADERS)
        job = await run_in_threadpool(jobs.find, report_id=request.path_params["report_id"], owner=owner)
        if job is None:
            return PlainTextResponse("Report not found", status_code=404, headers=HEADERS)
        if job["state"] != "ready":
            return PlainTextResponse("Report checks have not passed", status_code=409, headers=HEADERS)
        try:
            decision = None
            if request.method == "POST":
                payload = bytearray()
                async for chunk in request.stream():
                    if len(payload) + len(chunk) > 25000:
                        raise PilotError("The review submission is too large")
                    payload.extend(chunk)
                decision = json.loads(payload)
                if not isinstance(decision, dict):
                    raise PilotError("Submit a final review operation")
            result = await run_in_threadpool(review_job, jobs.root, store, job, decision)
            return JSONResponse(result, headers=HEADERS)
        except (ReviewConflict, OSError):
            return PlainTextResponse("The reviewed version is unavailable", status_code=409, headers=HEADERS)
        except ValueError:
            return PlainTextResponse("Invalid final review submission", status_code=400, headers=HEADERS)

"""Run scheduled checks and reports with a real WIB clock or a fixed replay range."""

import argparse
import fcntl
import hashlib
import json
import subprocess
import sys
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import shorten
from urllib.parse import urlsplit

import yaml

from slmcp.actions import execute_checked_action, local_action
from slmcp.adapters.base import Adapter, QueryError, filter_posts, news_text_of
from slmcp.adapters.csv_json import FileAdapter
from slmcp.adapters.memory import MemoryAdapter
from slmcp.alert_filter import AlertFilterStore, AlertPolicy, load_alert_policy, measure_peak, stable_id
from slmcp.alert_review import AlertReviews
from slmcp.analyst import openai_analyst
from slmcp.config import ConfigError, build_adapter, load_config
from slmcp.draft_validation import alert_evidence, decision, source_check, validate_alert, validate_report
from slmcp.final_review import FinalReviews, ReviewConflict
from slmcp.orchestrator import digests, read_json, review_frozen_brief, write_json
from slmcp.protected_review import checked_report, reviewed_artifacts
from slmcp.report import freeze_report_inputs
from slmcp.report_jobs import ReportRenderer
from slmcp.schema import WIB
from slmcp.spikes import detect_spikes
from slmcp.spikes import from_config as spike_config

DAY = timedelta(days=1)


@dataclass(frozen=True)
class Source:
    config: Path
    credit_name: str
    credit_url: str


@dataclass(frozen=True)
class Profile:
    name: str
    source: str
    topics: tuple[str, ...]
    report_topic: str
    kinds: tuple[str, ...]
    daily_at: time
    weekly_at: time
    alert_filter: AlertPolicy | None = None


@dataclass(frozen=True)
class Job:
    source: str
    profile: str
    topic: str
    kind: str
    task: str
    start: date
    end: date

    def payload(self):
        return {**asdict(self), "start": self.start.isoformat(), "end": self.end.isoformat()}

    @property
    def id(self):
        return hashlib.sha256(json.dumps(self.payload(), sort_keys=True).encode()).hexdigest()


def required_text(row, key, field):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field}.{key}: give a nonempty string")
    return value.strip()


def schedule_time(row, key):
    value = required_text(row, key, "profile")
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        raise ConfigError(f"profile.{key}: use a WIB time in HH:MM") from None


def load_schedule(path):
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise ConfigError("Invalid schedule YAML") from None
    if not isinstance(raw, dict) or set(raw) != {"sources", "profiles"}:
        raise ConfigError("Schedule must contain sources and profiles")
    if not isinstance(raw["sources"], dict) or not raw["sources"]:
        raise ConfigError("sources: give a mapping of source IDs to configurations")
    sources = {}
    for name, row in raw["sources"].items():
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(row, dict)
            or set(row) != {"config", "credit_name", "credit_url"}
        ):
            raise ConfigError("Each source needs an ID, config, credit_name and credit_url")
        where = f"sources.{name}"
        url = required_text(row, "credit_url", where)
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None:
            raise ConfigError(f"{where}.credit_url: use an HTTP(S) URL without credentials")
        sources[name] = Source(
            path.parent / required_text(row, "config", where), required_text(row, "credit_name", where), url
        )
    if not isinstance(raw["profiles"], list) or not raw["profiles"]:
        raise ConfigError("profiles: give at least one profile")
    profiles = {}
    required = {"name", "source", "topics", "report_topic", "kinds", "daily_at", "weekly_at"}
    for row in raw["profiles"]:
        if not isinstance(row, dict) or set(row) - {"alert_filter"} != required:
            raise ConfigError(
                "Each profile needs name, source, topics, report_topic, kinds, daily_at and weekly_at"
            )
        name = required_text(row, "name", "profile")
        source = required_text(row, "source", "profile")
        if source not in sources or (name, source) in profiles:
            raise ConfigError(f"profile {name}: use a known source and a unique name per source")
        topics, kinds = row["topics"], row["kinds"]
        if (
            not isinstance(topics, list)
            or not topics
            or not all(isinstance(t, str) and t.strip() for t in topics)
        ):
            raise ConfigError("profile.topics: give a list of nonempty topics")
        topics = tuple(dict.fromkeys(" ".join(t.lower().split()) for t in topics))
        report_topic = " ".join(required_text(row, "report_topic", "profile").lower().split())
        if report_topic not in topics:
            raise ConfigError("profile.report_topic must also appear in topics")
        if not isinstance(kinds, list) or not kinds or any(kind not in ("news", "social") for kind in kinds):
            raise ConfigError("profile.kinds: choose news, social, or both")
        profiles[name, source] = Profile(
            name,
            source,
            topics,
            report_topic,
            tuple(dict.fromkeys(kinds)),
            schedule_time(row, "daily_at"),
            schedule_time(row, "weekly_at"),
            load_alert_policy(row.get("alert_filter"), topics),
        )
    return sources, tuple(profiles.values())


def due_jobs(profiles, at):
    if at.utcoffset() is None:
        raise ValueError("Supply a clock time with a UTC offset")
    local = at.astimezone(WIB)
    closed = local.date() - DAY
    for profile in profiles:
        for kind in profile.kinds:
            if local.time() >= profile.daily_at:
                for topic in profile.topics:
                    yield Job(profile.source, profile.name, topic, kind, "daily", closed, closed)
            if local.weekday() == 0 and local.time() >= profile.weekly_at:
                yield Job(
                    profile.source,
                    profile.name,
                    profile.report_topic,
                    kind,
                    "weekly",
                    closed - 6 * DAY,
                    closed,
                )


def days(start, end):
    return (start + offset * DAY for offset in range((end - start).days + 1))


class ScheduledFile(Adapter):
    """Index snapshot rows by WIB day and expose coverage independent of the requested topic."""

    def __init__(self, adapter):
        self.max_days = adapter.max_days
        self.news_text = news_text_of(adapter)
        self.rows = defaultdict(list)
        self.recorded = {"news": set(), "social": set()}
        for post in adapter.posts:
            day = post.date_wib.date()
            self.rows[day].append(post)
            self.recorded["news" if post.platform == "news" else "social"].add(day)

    def _search(self, keyword, start, end):
        rows = (post for day in days(start, end) for post in self.rows.get(day, ()))
        return filter_posts(rows, keyword, start, end)

    def days_with_posts(self, start, end, source):
        return self.recorded[source].intersection(days(start, end))


def daily_check(job, config, adapter, policy=None):
    baseline = job.start - config.spikes.window_days * DAY
    recorded = adapter.days_with_posts(baseline, job.end, job.kind)
    result = {"state": "checked", "coverage": "complete", "candidates": []}
    if recorded is None:
        return {**result, "coverage": "unknown"}
    result["data_through"] = max((day.isoformat() for day in recorded), default=None)
    missing = [day.isoformat() for day in days(baseline, job.end) if day not in recorded]
    if job.end not in recorded:
        return {
            **result,
            "coverage": "missing" if recorded else "no_recent_coverage",
            "missing_days": missing,
            "candidates": [{"kind": "data_missing", "date": job.end.isoformat()}],
        }
    if missing:
        return {**result, "coverage": "baseline_incomplete", "missing_days": missing}
    data = detect_spikes(
        adapter, job.topic, job.start, job.end, source=job.kind, unit="day", **spike_config(config)
    )
    if "error" in data or not data.get("data_available") or data["unscored_points"]:
        raise QueryError("The spike check did not return a scored day")
    for field, kind in (("spikes", "volume"), ("negative_spikes", "negative")):
        for spike in data.get(field, ()):
            candidate = {name: spike[name] for name in ("count", "baseline_median", "z", "ratio_to_median")}
            if policy:
                candidate["spread"] = spike["spread"]
            result["candidates"].append(
                {
                    "kind": kind,
                    "date": spike["peak"],
                    **candidate,
                    "samples": spike.get("samples", []) if job.kind == "news" else [],
                }
            )
    if policy and result["candidates"]:
        today = date.fromisoformat(config.today) if config.today else None
        posts = adapter.search(job.topic, job.end, job.end, today=today)
        peak = measure_peak((p for p in posts if (p.platform == "news") == (job.kind == "news")),
                            job.topic, policy.excluded_context.get(job.topic, ()))
        for candidate in result["candidates"]:
            candidate["filter_evidence"] = peak[candidate["kind"]]
    return {**result, "total": data["total"], "warnings": data["must_tell_user"]}


def run_local_step(steps, kind, effect):
    result, _ = execute_checked_action(
        local_action(kind), checks_passed=False, approved=None,
        record=lambda entry: steps.append({"stage": "action", "event": "action_checked", **entry}),
        simulate=lambda _: effect(),
    )
    if result["decision"] != "allow":
        raise ValueError(result["reason"])


def weekly_report(job, config, adapter, folder, render, chat, steps):
    recorded = adapter.days_with_posts(job.start, job.end, job.kind)
    scope = job.payload()
    through = max((day.isoformat() for day in recorded or ()), default=None)
    missing = [day.isoformat() for day in days(job.start, job.end) if day not in (recorded or ())]
    if recorded is None or missing:
        coverage = "unknown" if recorded is None else "missing"
        validation = decision(*source_check(scope, coverage, through))
        return {"state": "coverage_unavailable", "coverage": coverage, "data_through": through,
                "missing_days": missing, "validation": validation}
    inputs = freeze_report_inputs(
        adapter, config, job.topic, job.start, job.end, snapshot=job.source, source=job.kind
    )
    # Keep scheduled slide excerpts within the headline box, retaining their original article links.
    for story in inputs["facts"].get("top_stories", ()):
        story["text"] = shorten(story["text"], width=54, placeholder="…")
    report = folder / "report"
    report.mkdir()
    expected = deepcopy(inputs)
    draft_path = report / "report-inputs.json"
    run_local_step(steps, "save_draft", lambda: write_json(draft_path, inputs))
    run_local_step(steps, "render_local_report", lambda: render(inputs, report))
    try:
        draft_json = draft_path.read_text(encoding="utf-8")
        draft = json.loads(draft_json)
    except (OSError, ValueError):
        draft = None
    validation = validate_report(draft, expected, scope, "complete", through)
    if validation["status"] == "held":
        return {"state": "validation_held", "coverage": "complete", "data_through": through,
                "validation": validation}
    try:
        files, checks, _, evidence = checked_report(report, draft_json)
    except (ReviewConflict, OSError, ValueError):
        return {"state": "validation_held", "coverage": "complete", "data_through": through,
                "validation": decision(("report_checks_failed", "report/check_report.json"))}
    model, respond = chat(config)
    drafts = review_frozen_brief(evidence, respond, model)
    files.update(reviewed_artifacts(checks, drafts, evidence))
    inputs_digest = hashlib.sha256(files["report-inputs.json"]).hexdigest()
    validation_receipt = {**validation, "inputs_sha256": inputs_digest}
    files["validation.json"] = json.dumps(validation_receipt, ensure_ascii=False).encode()
    for name, content in files.items():
        (report / name).write_bytes(content)
    artifacts = digests(folder, sorted(f"report/{name}" for name in files))
    return {
        "state": "awaiting_final_approval",
        "coverage": "complete",
        "data_through": through,
        "report_total": inputs["facts"]["total"],
        "artifacts": artifacts,
        "validation": validation,
        "validation_required": True,
    }


def publish_report(folder, store, job, result):
    if result["state"] != "awaiting_final_approval":
        return
    artifacts = result["artifacts"]
    try:
        unchanged = digests(folder, artifacts) == artifacts
    except FileNotFoundError:
        unchanged = False
    if not unchanged:
        trace = read_json(folder / "trace.json")
        held = decision(("artifact_integrity_mismatch", "report"))
        if trace["steps"][-1] != held:
            trace["steps"].append(held)
            write_json(folder / "trace.json", trace)
        raise ValueError("The checked report changed after staging")
    files = {Path(name).name: (folder / name).read_bytes() for name in artifacts}
    scope = {**job.payload(), "query": json.loads(files["report-inputs.json"])["query"]}
    if result.get("validation_required"):
        scope["validation_required"] = True
    review = store.publish_checked_job(job.id, scope, files)
    if review["manifest"] != artifacts:
        raise ValueError("The registered version differs from the checked report")


class Scheduler:
    def __init__(self, root, sources, profiles, renderer, chat, *, alert_draft=None, alert_reviews=None):
        root = root.resolve()
        self.root = root
        self.sources, self.profiles = sources, profiles
        self.renderer, self.chat = renderer, chat
        self.alert_draft = alert_draft
        self.alert_reviews = alert_reviews
        self.adapters = {}
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for directory in ("jobs", "locks", "failures"):
            (root / directory).mkdir(mode=0o700, exist_ok=True)
        self.review_store = FinalReviews(root / "final-reviews.sqlite3")
        self.policies = {(p.source, p.name): p.alert_filter for p in profiles if p.alert_filter is not None}
        self.alerts = AlertFilterStore(root) if self.policies else None
        if self.policies:
            (root / "alert-validation").mkdir(mode=0o700, exist_ok=True)

    def adapter_for(self, source):
        if source not in self.adapters:
            config = load_config(self.sources[source].config)
            adapter = build_adapter(config)
            if isinstance(adapter, (FileAdapter, MemoryAdapter)):
                adapter = ScheduledFile(adapter)
            self.adapters[source] = config, adapter
        return self.adapters[source]

    def stage_job(self, destination, job, at):
        config, adapter = self.adapter_for(job.source)
        today = at.astimezone(WIB).date()
        if config.today:
            today = min(today, date.fromisoformat(config.today))
        config = replace(config, today=today.isoformat())
        with TemporaryDirectory(prefix=".stage-", dir=self.root) as directory:
            folder = Path(directory) / job.id
            folder.mkdir(mode=0o700)
            steps = [{"stage": "scheduler", "event": "input", **job.payload()}]
            if job.end > today:
                result = {"state": "coverage_unavailable", "coverage": "outside_snapshot"}
                if job.task == "weekly":
                    result["validation"] = decision(("outside_snapshot", "scope.end"))
            elif job.task == "daily":
                result = daily_check(job, config, adapter, self.policies.get((job.source, job.profile)))
            else:
                render = self.renderer(self.sources[job.source])
                result = weekly_report(job, config, adapter, folder, render, self.chat, steps)
            result.update(job_id=job.id, job=job.payload())
            write_json(folder / "result.json", result)
            if "validation" in result:
                steps.append({**result["validation"], "data_through": result.get("data_through")})
            steps.append({"stage": job.task, "event": "decision", **result})
            write_json(
                folder / "trace.json",
                {
                    "schema_version": 1,
                    "job_id": job.id,
                    "timezone": "Asia/Jakarta",
                    "steps": steps,
                },
            )
            folder.rename(destination)
        return result

    def run_job(self, job, at):
        destination = self.root / "jobs" / job.id
        failure = self.root / "failures" / f"{job.id}.json"
        with (self.root / "locks" / job.id).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            existed = destination.is_dir()
            try:
                result = (
                    read_json(destination / "result.json")
                    if existed
                    else self.stage_job(destination, job, at)
                )
                if result["job"] != job.payload() or result["job_id"] != job.id:
                    raise ValueError("The stored result belongs to another job")
                publish_report(destination, self.review_store, job, result)
            except Exception as error:
                # Plugin and model exceptions can contain connection settings or response contents.
                hold = {}
                if isinstance(error, subprocess.SubprocessError):
                    hold["steps"] = [decision(("report_checks_failed", "report/exports"))]
                write_json(
                    failure,
                    {"job_id": job.id, "job": job.payload(), "error_type": type(error).__name__, **hold},
                )
                return "failed"
            retry = failure.exists()
            failure.unlink(missing_ok=True)
            return "skipped" if existed and not retry else result["state"]

    def validate_filtered_alert(self, row, result):
        scope = result["job"]
        # Version-one complete checks already verified the closing day, but did not store a watermark.
        data_through = result.get("data_through", scope["end"] if result["coverage"] == "complete" else None)
        expected = alert_evidence(scope, result, row)
        draft = self.alert_draft(deepcopy(expected)) if self.alert_draft else expected
        validation = validate_alert(draft, expected, {**result, "data_through": data_through})
        trace = {"candidate_id": row["id"], "event_id": row["event_id"], "job_id": row["job_id"],
                 "scope": scope, "data_through": data_through, "coverage": result["coverage"], **validation}
        if validation["status"] == "pass":
            trace.update(approval_draft=draft, draft_sha256=stable_id(draft))
        write_json(self.root / "alert-validation" / f"{row['id']}.json", trace)
        return trace

    def filter_day(self, jobs, counts, blocked):
        if not self.policies:
            return
        batches = defaultdict(list)
        for job, state in jobs.items():
            scope = (job.source, job.profile)
            if job.task == "daily" and scope in self.policies:
                batches[scope].append(job)
                if state in {"failed", "busy"}:
                    blocked.add(scope)
        failed_days = defaultdict(list)
        for path in (self.root / "failures").glob("*.json"):
            try:
                job = read_json(path)["job"]
            except FileNotFoundError:  # Another worker may have completed the retry.
                continue
            if job["task"] == "daily":
                failed_days[job["source"], job["profile"]].append(job["end"])
        for scope, batch in batches.items():
            day = batch[0].end
            if scope in blocked or any(stamp <= day.isoformat() for stamp in failed_days[scope]):
                continue
            candidates = []
            results = {}
            for job in batch:
                result = read_json(self.root / "jobs" / job.id / "result.json")
                results[job.id] = result
                candidates.extend({"job_id": job.id, "topic": job.topic, "data_kind": job.kind,
                                   "coverage": result["coverage"], "candidate": candidate}
                                  for candidate in result.get("candidates", ()))
            decisions = self.alerts.decide(*scope, day, candidates, self.policies[scope])
            counts.update("alerts_passed" if row["state"] == "pass" else "alerts_held" for row in decisions)
            for row in decisions:
                if row["state"] == "pass":
                    trace = self.validate_filtered_alert(row, results[row["job_id"]])
                    passed = trace["status"] == "pass"
                    counts["alert_drafts_ready" if passed else "alert_drafts_held"] += 1
                    if passed and self.alert_reviews is not None:
                        try:
                            def copy_chat(messages, source=scope[0]):
                                return self.chat(self.adapter_for(source)[0])[1](messages)

                            self.alert_reviews.stage(trace, copy_chat)
                        except Exception as error:
                            # Provider errors may contain private configuration or response contents.
                            failure = {"stage": "alert_review", "error_type": type(error).__name__}
                            write_json(self.root / "alert-validation" / f"{row['id']}.json",
                                       {**trace, "review_queue_failure": failure})
                            counts["alert_queue_failed"] += 1
                        else:
                            counts["alert_queue_ready"] += 1

    def run(self, ticks):
        counts, blocked = Counter(), set()
        for at in ticks:
            jobs = {job: self.run_job(job, at) for job in due_jobs(self.profiles, at)}
            counts.update(jobs.values())
            self.filter_day(jobs, counts, blocked)
        return counts


def configured_chat(config):
    model = config.model
    return model.name, openai_analyst(model.endpoint, model.name, model.api_key())


def replay_chat(path):
    replies = read_json(path)
    if not isinstance(replies, dict) or set(replies) != {"findings", "verdicts"}:
        raise ConfigError("Replay response file must contain findings and verdicts")

    def reply(messages):
        payload = json.loads(messages[1]["content"])
        if set(payload) == {"0", "1"}:
            return '{"choice":0}'
        kind = "verdicts" if "findings" in payload else "findings"
        return json.dumps({kind: replies[kind]}, ensure_ascii=False)

    return lambda _: ("Replay fixture", reply)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="schedule YAML")
    parser.add_argument(
        "--output", type=Path, required=True, help="private working directory for job results"
    )
    parser.add_argument(
        "--report-python", default=sys.executable, help="Python environment with llm-report-kit"
    )
    parser.add_argument("--alert-review", action="store_true", help="stage checked alerts for human review")
    parser.add_argument(
        "--report-script",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "scripts/render_frozen_report.py",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    tick = commands.add_parser("tick", help="run jobs due today in WIB")
    tick.add_argument("--at", type=datetime.fromisoformat, help="one ISO timestamp with an explicit offset")
    replay = commands.add_parser("replay", help="run once after each closed WIB day in an inclusive range")
    replay.add_argument("--start", type=date.fromisoformat, required=True)
    replay.add_argument("--end", type=date.fromisoformat, required=True)
    replay.add_argument(
        "--responses", type=Path, help="fixed analyst and reviewer replies instead of model calls"
    )
    args = parser.parse_args(argv)
    try:
        sources, profiles = load_schedule(args.config)
        chat = configured_chat
        if args.command == "tick":
            ticks = (args.at or datetime.now(UTC),)
        else:
            if args.start > args.end:
                parser.error("--start must be on or before --end")
            ticks = (datetime.combine(day + DAY, time.max, WIB) for day in days(args.start, args.end))
            if args.responses:
                chat = replay_chat(args.responses)
        script = args.report_script.resolve()
        # Preserve the venv executable path even when it is a symlink.
        python = args.report_python
        if "/" in python:
            python = str(Path(python).absolute())

        def renderer(source):
            return ReportRenderer(script, python, source.credit_name, source.credit_url)

        if args.alert_review:
            args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        alert_reviews = AlertReviews(args.output / "alerts.sqlite3") if args.alert_review else None
        scheduler = Scheduler(args.output, sources, profiles, renderer, chat, alert_reviews=alert_reviews)
        counts = scheduler.run(ticks)
    except (ConfigError, ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(dict(counts), sort_keys=True))
    return int(bool(counts["failed"] or counts["alert_queue_failed"]))


if __name__ == "__main__":
    raise SystemExit(main())

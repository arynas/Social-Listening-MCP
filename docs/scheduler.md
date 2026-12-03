# Scheduled checks and weekly reports

Run the scheduler from this repository with `python -m slmcp.scheduler`. The example [schedule](../config.schedule.example.yaml) maps a GDELT JSONL snapshot and a synthetic social CSV to two watchlists. A source points to a standard [data-source configuration](data-sources.md), including installed adapter plugins. Source IDs distinguish jobs even when profiles and topics have the same name.

The scheduler takes a clock reading in `Asia/Jakarta`. After `daily_at`, it checks the previous WIB day for every topic and data kind in the profile. After `weekly_at` on Monday, it prepares a report for the previous Monday through Sunday, using the configured `report_topic`. A daily check reports unavailable or incomplete coverage independently of a complete day with zero topic matches. Only covered days with a complete baseline receive spike scores.

Use `tick` to process the jobs due at the current time. A local timer can invoke it repeatedly. An explicit timestamp must include an offset. Use `replay` with an inclusive range of **closed** WIB days to backfill or test the schedule. Each closed day is evaluated using the following day's clock, after the configured schedule times.

```sh
python -m slmcp.scheduler --config config.schedule.example.yaml \
  --output /path/to/private-scheduler-state \
  tick --at 2026-09-14T08:00:00+07:00
```

Weekly reports use the existing renderer and require a Python environment with `llm-report-kit` and LibreOffice. Supply that interpreter with `--report-python` if it differs from the scheduler's environment. Weekly news slides use short headline excerpts linked to the originals. Live ticks use the model and credential variable named in the source config. The reports pass the existing checker and reviewer before entering the local final-review store to await human approval.

## Reproduce the public replay

Download the labelled GDELT files using the instructions in [the snapshot config](../config.snapshot-s1.example.yaml). Run the same command twice with the same output directory. The second run skips already completed jobs. `--responses` supplies fixed analyst and reviewer replies for local replay, while rendering and report checks still run normally.

```sh
python -m slmcp.scheduler --config config.schedule.example.yaml \
  --output /path/to/public-replay-state --report-python /path/to/report-venv/bin/python \
  replay --start 2026-09-08 --end 2026-10-14 --responses examples/scheduler/responses.json
```

`jobs/<job-id>/result.json` and `trace.json` record the source, profile, kind, period and result. Weekly drafts include the checked PPTX, PDF, review and file digests. `final-reviews.sqlite3` holds the pending review versions. An overlapping run skips jobs in progress. Failed jobs can be retried and use any checked drafts already staged. Their error type is recorded under `failures/`. Keep the output directory private when running with a restricted source.

## Filter candidates before validation

Set `alert_filter: {}` in a profile to use the default thresholds or override them in the schedule YAML. The example raises the news minimum to two distinct sources and excludes the whole word `tottenham` from the `ott` topic. Policy is local to a source and profile.

1. **Relevance** checks whole-word matches and the profile's context exclusions against peak rows. The default requires at least half of the observed rows to be relevant. A coverage candidate needs a confirmed gap in recorded days. A spike needs peak evidence consistent with the detector count.
2. **Materiality** checks relevant count (minimum 3, or 10 with a zero baseline), robust z (3), ratio to a positive median (2), distinct source labels (1), and negative share (25% for negative spikes). With context exclusions, materiality caps the score using the relevant count and the existing baseline. Confirmed coverage gaps stay eligible as data-health alerts.
3. **Economy** gives priority to urgent candidates (robust z of 8), then to the largest scores and counts. The defaults allow two alerts per day per source/profile and two per topic per WIB calendar week. Urgent alerts may exceed these budgets. For a topic and data kind, adjacent spike days within one day share an event, including volume and negative signals on the same day. Coverage gaps share an event across topics for the same data kind. A registered delivery starts a three-day cooldown for its group.

One trace under `alert-traces/` records each source/profile/day, its policy, the decision for every candidate, and the reason and evidence at every layer reached. Layers bypassed after a hold are recorded as `not_run`. Passing candidates enter automated validation. `AlertFilterStore.record_delivery` is the hook for a confirmed outbox receipt.

Run batches in ascending WIB date order. If a check fails, retry from the first affected day so the filter uses a complete batch for that profile. Rerunning identical inputs keeps the stored decisions and event IDs. Use a fresh directory for a replay with changed thresholds or for jobs created before peak evidence was collected.

## Validate drafts before approval

The scheduler checks the structured draft against the frozen evidence for job scope, WIB period, figures, links, warnings and coverage. When the latest recorded day falls before the end of a data-dependent period, the trace records `stale_data`. A confirmed data gap can produce a coverage alert with an explanation and no figures. Replay freshness is relative to the scheduled period and the verified source dates.

Each candidate that passes the filter gets a trace in `alert-validation/<candidate-id>.json`. Passing traces contain `approval_draft` and its SHA-256. Held traces contain reason codes and fields. The scheduler validates the weekly report's rendered input file against the frozen inputs before review and uses the report checker for both exports. Weekly results record the validation step in `jobs/<job-id>/trace.json`, and checked exports retain their digest at registration.

## Review scheduled alerts

Pass `--alert-review` before `tick` or `replay` to stage validated alerts in `alerts.sqlite3` under the scheduler output directory. The model chooses one of two approved sentences. The date, figures, warnings and links come from the checked trace. Retries reuse the existing version. A model failure leaves the trace available for retry and records the error type.

Start the authenticated loopback service with `python -m slmcp.alert_review --db /path/to/alerts.sqlite3 serve --port 8783`. Set `SLMCP_ALERT_REVIEW_KEY` in the service and its trusted UI backend. A protected source in Streamlit also needs `SLMCP_ALERT_REVIEW_URL` and a separate `SLMCP_ALERT_REVIEW_CODE`. A dedicated database should contain only alerts accessible to the reviewers of that deployment.

Approve, reject or request changes on the displayed version. To submit revised text against the same checked evidence, run `python -m slmcp.alert_review --db /path/to/alerts.sqlite3 stage /path/to/alert-validation/ID.json --choice 1` after a reviewer requests changes. A pending draft expires after 24 hours. Approval rechecks validation, version and digest before passing the proposed delivery to the action checker.

## Simulate delivery

The alert and final report services default to `--delivery outbox`. The local SQLite outbox stores the rendered alert or the checked report's artifact manifest. Each new receipt includes the delivery target, version, approved digest, content SHA-256 and timestamp. Repeating the approval returns the original receipt. The write and review decision share one transaction so a failed write leaves the draft pending. Existing receipts remain readable in their original format.

The `email`, `slack` and `whatsapp` selections are disabled. Starting a service with one of these selections fails before opening its database or connecting to a provider. Errors name any missing environment variables without exposing their values. The placeholders use `SLMCP_EMAIL_SMTP_HOST`, `SLMCP_EMAIL_SMTP_USERNAME` and `SLMCP_EMAIL_SMTP_PASSWORD` for email, `SLMCP_SLACK_BOT_TOKEN` for Slack, and `SLMCP_WHATSAPP_ACCESS_TOKEN` plus `SLMCP_WHATSAPP_PHONE_NUMBER_ID` for WhatsApp. The action checker escalates external deliveries for separate scope review. The active outbox only accepts a single local item per approved action.

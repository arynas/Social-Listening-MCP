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

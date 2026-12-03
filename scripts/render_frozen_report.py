"""Render and check stored report-job inputs with the installed llm-report-kit."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["build-report"])
    parser.add_argument("--report-inputs", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--name", choices=["report"], default="report")
    parser.add_argument("--source-name", required=True)
    parser.add_argument("--source-url", required=True)
    args = parser.parse_args()
    inputs = json.loads(args.report_inputs.read_text(encoding="utf-8"))
    if inputs["query"].get("source") == "social":
        # The renderer can have a separate environment from the engine.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from render_social_report import render_checked_social_report as renderer
    else:
        from llm_report_kit.cli import render_checked_report as renderer
    with TemporaryDirectory(prefix="office-", dir=args.output_dir) as work:
        renderer(inputs, args.output_dir, Path(work), args.source_name, args.source_url)


if __name__ == "__main__":
    main()

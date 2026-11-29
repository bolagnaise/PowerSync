#!/usr/bin/env python3
"""Summarise where full-regression time goes, from the runner's JUnit XML.

Reports the slowest test files and tests. Because the audited runner uses
``--dist=loadfile`` (each file runs on one worker), the slowest single file
is a floor on wall time however many workers are used; the report prints that
floor next to an ideal even split for comparison.

Informational only: it never affects release evidence or the exit status of
the regression job.
"""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path


def _file_of(case: ET.Element) -> str:
    file_attr = case.get("file")
    if file_attr:
        return file_attr
    classname = case.get("classname") or ""
    # pytest classname: tests.test_module[.TestClass]
    parts = classname.split(".")
    module_parts = [p for p in parts if not p[:1].isupper()]
    return "/".join(module_parts) + ".py" if module_parts else classname


def summarise(results: Path, *, top: int, workers: int) -> str:
    root = ET.parse(results).getroot()
    per_file: dict[str, float] = defaultdict(float)
    per_file_count: dict[str, int] = defaultdict(int)
    cases: list[tuple[float, str]] = []
    for case in root.iter("testcase"):
        seconds = float(case.get("time") or 0.0)
        path = _file_of(case)
        per_file[path] += seconds
        per_file_count[path] += 1
        cases.append((seconds, f"{path}::{case.get('name')}"))
    total = sum(per_file.values())
    files = sorted(per_file.items(), key=lambda item: item[1], reverse=True)
    cases.sort(reverse=True)
    longest = files[0][1] if files else 0.0
    lines = [
        "## Regression time profile",
        "",
        f"- Tests: {len(cases)} in {len(files)} files; summed test time {total / 60:.1f} min",
        f"- Ideal even split over {workers} workers: {total / workers / 60:.1f} min",
        f"- Slowest single file (loadfile floor): {longest / 60:.1f} min",
        "",
        f"### Slowest {top} files",
        "",
        "| File | Tests | Minutes | Share |",
        "|---|---:|---:|---:|",
    ]
    for path, seconds in files[:top]:
        share = seconds / total * 100 if total else 0.0
        lines.append(f"| `{path}` | {per_file_count[path]} | {seconds / 60:.2f} | {share:.1f}% |")
    lines += ["", f"### Slowest {top} tests", "", "| Test | Seconds |", "|---|---:|"]
    for seconds, name in cases[:top]:
        lines.append(f"| `{name}` | {seconds:.2f} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if not args.results.is_file():
        print(f"No results file at {args.results}; nothing to summarise.")
        return 0
    report = summarise(args.results, top=args.top, workers=args.workers)
    print(report)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Fail if the repository contains real GCP identifiers.

Checks every text file that is tracked, or untracked and not ignored (except
this script and .private-denylist), for:

* billing account IDs (XXXXXX-XXXXXX-XXXXXX in hex, any case), except the
  all-zero placeholder (all-X placeholders are not hex, so they pass);
* service account emails that embed a project number
  (123456789012-compute@developer.gserviceaccount.com,
  123456789012@cloudbuild.gserviceaccount.com, service-123456789012@...);
* project numbers in resource names (projects/123456789012);
* every line of the optional, git-ignored file ".private-denylist"
  (one literal string per line, case-insensitive, "#" starts a comment).
  Put your own project IDs, project numbers and email addresses there.

Images are not scanned: review screenshots by eye before committing them.

Usage:
    python scripts/check_private_ids.py            # scan the repository

Usually run through scripts/check.sh, which can be installed as the pre-commit hook.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DENYLIST = ROOT / ".private-denylist"
SELF = Path(__file__).resolve()

PATTERNS = {
    "billing account ID": re.compile(
        r"\b(?!0{6}-0{6}-0{6}\b)[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}\b", re.IGNORECASE
    ),
    "project-number service account": re.compile(
        r"\b(?:service-)?\d{6,}(?:-compute)?@[a-z0-9.-]+\.gserviceaccount\.com\b", re.IGNORECASE
    ),
    "project number in a resource name": re.compile(r"\bprojects/\d{6,}\b"),
}


def _files() -> list[Path]:
    output = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode()
    return [ROOT / name for name in output.split("\0") if name]


def _denylist() -> list[str]:
    if not DENYLIST.exists():
        return []
    entries = []
    for line in DENYLIST.read_text(encoding="utf-8").splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry:
            entries.append(entry.lower())
    return entries


def main() -> int:
    denylist = _denylist()
    findings = []
    for path in _files():
        if path.resolve() in (SELF, DENYLIST) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # not UTF-8 text (such as a binary file)
        for number, line in enumerate(text.splitlines(), start=1):
            for label, pattern in PATTERNS.items():
                if pattern.search(line):
                    findings.append(f"{path.relative_to(ROOT)}:{number}: {label}")
            lowered = line.lower()
            for entry in denylist:
                if entry in lowered:
                    findings.append(f"{path.relative_to(ROOT)}:{number}: entry from .private-denylist")

    if findings:
        print("Possible private identifiers found:", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        print("Replace them with placeholders such as YOUR_PROJECT_ID.", file=sys.stderr)
        return 1
    print(f"No private identifiers found ({len(denylist)} denylist entries checked).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Fail when internal identifiers leak into this public repository.

Scans every tracked text file for

* internal work-item identifiers (``PS-123``, ``TMOS-1``, ``EOT-7``, ``EST-2``,
  ``WI-9``, ``OD-5``), and
* private host names that must never be hard-coded.

Usage: ``python scripts/check-public-hygiene.py [--root DIR]``. Exit 0 = clean,
1 = findings, 2 = the scan itself could not run.

ALLOWLIST is deliberately narrow. Each entry is a repository-relative path and
the reason it may mention the patterns:

* the PR-description gate and its docs/tests validate work-item references, so
  they must name the key shapes;
* this script and its test define the patterns.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

WORK_ITEM_RE = re.compile(r"\b(?:PS|TMOS|EOT|EST|WI|OD)-\d+\b")
PRIVATE_HOST_RE = re.compile(r"\b(?:minipc|msr1|ms-r1|x1-yoga)\b", re.IGNORECASE)

ALLOWLIST = frozenset({
    ".github/scripts/check-pr-description.js",
    ".github/scripts/check-pr-description.test.js",
    "docs/pr-blocker-audit.md",
    "scripts/check-public-hygiene.py",
    "tests/test_public_hygiene_guard.py",
})

Finding = Tuple[str, int, str, str]


def scan_text(rel: str, text: str) -> List[Finding]:
    """Return ``(path, line, kind, match)`` for each finding in ``text``."""
    findings: List[Finding] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in WORK_ITEM_RE.finditer(line):
            findings.append((rel, lineno, "work-item id", m.group(0)))
        for m in PRIVATE_HOST_RE.finditer(line):
            findings.append((rel, lineno, "private host", m.group(0)))
    return findings


def tracked_files(root: Path) -> List[str]:
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"],
                         capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def scan_repo(root: Path, files: Iterable[str],
              allowlist: Sequence[str] = tuple(ALLOWLIST)) -> List[Finding]:
    findings: List[Finding] = []
    for rel in files:
        if rel in allowlist:
            continue
        path = root / rel
        if not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue  # binary
        findings.extend(scan_text(rel, data.decode("utf-8", "replace")))
    return findings


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = ap.parse_args(argv)
    root = Path(args.root)
    try:
        files = tracked_files(root)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"public-hygiene: cannot list tracked files: {exc}", file=sys.stderr)
        return 2
    findings = scan_repo(root, files)
    for rel, lineno, kind, match in findings:
        print(f"{rel}:{lineno}: {kind}: {match}")
    if findings:
        print(f"public-hygiene: {len(findings)} finding(s); remove internal identifiers.",
              file=sys.stderr)
        return 1
    print("public-hygiene: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())

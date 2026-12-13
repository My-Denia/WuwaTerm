#!/usr/bin/env python3
"""Fail on a relative Markdown link whose target does not exist.

Only the documentation the docs-only CI route covers is scanned: the root
READMEs, CHANGELOG, CONTRIBUTING, AGENTS and ``docs/**``. External URLs,
``mailto:`` targets and pure ``#anchor`` links are out of scope; a relative
path is resolved against the file that contains it, and a link with a
``#fragment`` checks the file, not the anchor, because anchor validation needs
a Markdown renderer this gate deliberately does not install.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
ROOT_FILES = ("README.md", "README.zh-CN.md", "CHANGELOG.md", "CONTRIBUTING.md", "AGENTS.md")


def markdown_files(root: Path) -> list[Path]:
    files = [root / name for name in ROOT_FILES if (root / name).is_file()]
    files.extend(sorted((root / "docs").rglob("*.md")))
    return files


def relative_links(path: Path) -> list[str]:
    targets = []
    for match in LINK.finditer(path.read_text(encoding="utf-8")):
        target = match.group(1)
        if target.startswith(("#", "mailto:", "<")) or "://" in target:
            continue
        target = target.split("#", 1)[0]
        if target:
            targets.append(target)
    return targets


def broken_links(root: Path) -> list[str]:
    errors = []
    for path in markdown_files(root):
        for target in relative_links(path):
            if not (path.parent / target).exists():
                errors.append(f"{path.relative_to(root)}: {target}")
    return errors


def main() -> int:
    errors = broken_links(ROOT)
    for error in errors:
        print(f"broken relative link: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())

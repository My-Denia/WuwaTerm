"""Move the pinned game data to a newer upstream commit (docs/data-refresh.md).

Everything is built in a throwaway copy of ``src`` and ``scripts``. The pin files
are written only after the new databases pass every verifier, so a failed run
leaves the repository as it was.

``--notify`` is the watch in .github/workflows/upstream-data-watch.yml. It needs
only the standard library and ``gh``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

import diff_terms_db  # noqa: E402
from wuwaterm.constants import TEXTMAP_REDIRECT_DIRS, SourceProfile, get_source_profile  # noqa: E402
from wuwaterm.data_source import DEFAULT_RAW_BASE_URL_PREFIX, parse_source_version  # noqa: E402

PROFILE = "arikatsu"
# The only repository files a bump rewrites, all in src/wuwaterm.
PIN_FILES = ("constants.py", "curated_aliases.json", "name_boundary.json", "cjk_span.py")
VERSION_FIELDS = ("game_version", "resource_version", "changelist")
ISSUE_LABEL = "game-data"
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "My-Denia/WuwaTerm")
MANUAL = f"https://github.com/{REPOSITORY}/blob/main/docs/data-refresh.md#move-the-pinned-game-data"
# A release adds thousands of names; public text lists only what needs review.
LISTED = 30
CORE_CATEGORIES = frozenset(("core_term", "resonator", "weapon", "echo", "sonata_effect", "location"))
FETCH = "import sys; from wuwaterm.data_source import fetch_pinned_source_http as f; f(sys.argv[1])"
REVISION = "from wuwaterm.cjk_span import compute_matcher_revision as c; print(c())"


def checked_commit(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise SystemExit(f"not a full lowercase commit SHA: {value!r}")
    return value


def latest_commit(repo_url: str) -> str:
    """Head of upstream's default branch, which moves with each game version."""
    command = ["git", "ls-remote", repo_url, "HEAD"]
    listed_refs = subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout
    return checked_commit(listed_refs.partition("\t")[0])


def upstream_version(commit: str) -> dict[str, str]:
    """The README's version fields. Anything unexpected raises; it is never 'no update'."""
    url = f"{DEFAULT_RAW_BASE_URL_PREFIX}/{commit}/README.md"
    with urllib.request.urlopen(url, timeout=60) as response, tempfile.TemporaryDirectory() as scratch:
        readme = Path(scratch) / "README.md"
        readme.write_bytes(response.read())
        version = parse_source_version(readme)
    # These reach Python source and an issue body, so only numbers pass.
    for key, value in version.items():
        if not re.fullmatch(r"\d+(\.\d+)*", value):
            raise SystemExit(f"upstream {key} is not a version number: {value!r}")
    return version


def pinned_version(profile: SourceProfile) -> dict[str, str]:
    return {key: str(getattr(profile, f"expected_{key}")) for key in VERSION_FIELDS}


def label(version: dict[str, str]) -> str:
    return (
        f"GameVer {version['game_version']} | ResVer {version['resource_version']}"
        f" | Changelist {version['changelist']}"
    )


def commit_url(profile: SourceProfile, commit: str) -> str:
    return f"{profile.repo_url.removesuffix('.git')}/commit/{commit}"


# Reminder issue ---------------------------------------------------------------


def reminder_action(issues: list[dict], commit: str, game_version: str) -> tuple[str, int | None]:
    """``skip``, ``comment`` on the open issue of this game version, or ``create``.

    A commit named in any issue, open or closed, is never raised again: closing
    the reminder is how a maintainer turns that upstream commit down.
    """
    for issue in issues:
        texts = [issue["body"], *(comment["body"] for comment in issue["comments"])]
        if any(commit in text for text in texts):
            return "skip", issue["number"]
    for issue in issues:
        if issue["state"] == "OPEN" and f"GameVer {game_version} " in issue["title"]:
            return "comment", issue["number"]
    return "create", None


def gh(*args: str, body: str | None = None) -> str:
    return subprocess.run(["gh", *args], input=body, check=True, stdout=subprocess.PIPE, text=True).stdout


def notify(profile: SourceProfile, pinned: str, *, dry_run: bool) -> int:
    commit = latest_commit(profile.repo_url)
    if commit == pinned:
        print(f"no new upstream commit: {commit} is the pinned one")
        return 0
    new = upstream_version(commit)
    old = pinned_version(profile) if pinned == profile.pinned_commit else upstream_version(pinned)
    title = f"Game data: GameVer {new['game_version']} is upstream"
    body = f"""Upstream game data has moved past the pinned commit.

- Pinned: {label(old)}
- Upstream: {label(new)}
- Commit: {commit_url(profile, commit)}

Run:

    .venv/bin/python scripts/bump_game_data.py --commit {commit}

Steps: {MANUAL}

Upstream also publishes pre-download packages: check this is the live release before merging.
"""
    fields = "number,title,state,body,comments"
    issues = json.loads(
        gh("issue", "list", "--label", ISSUE_LABEL, "--state", "all", "--limit", "200", "--json", fields)
    )
    action, number = reminder_action(issues, commit, new["game_version"])
    print(f"{action}{f' #{number}' if number else ''}: {commit}")
    if action == "skip":
        return 0
    if dry_run:
        print(f"\n{title}\n\n{body}")
    elif action == "comment":
        gh("issue", "comment", str(number), "--body-file", "-", body=body)
    else:
        gh("label", "create", ISSUE_LABEL, "--force", "--description", "Upstream game data reminders")
        # Assigned to the owner so it notifies whatever their watch settings are.
        gh(
            "issue", "create", "--title", title, "--label", ISSUE_LABEL,
            "--assignee", REPOSITORY.partition("/")[0], "--body-file", "-", body=body,
        )  # fmt: skip
    return 0


# Upgrade ----------------------------------------------------------------------


def replace_once(path: Path, old: str, new: str) -> None:
    data = path.read_bytes()
    if data.count(old.encode()) != 1:
        raise SystemExit(f"expected exactly one {old!r} in {path.name}")
    path.write_bytes(data.replace(old.encode(), new.encode()))


def run(tree: Path, *args: str, capture: bool = False) -> str:
    """Run Python against ``tree``'s sources; a new process because the pin is read at import."""
    env = {**os.environ, "PYTHONPATH": str(tree / "src"), "WUWATERM_SOURCE_PROFILE": PROFILE}
    stdout = subprocess.PIPE if capture else None
    done = subprocess.run([sys.executable, *args], cwd=tree, env=env, check=True, stdout=stdout, text=True)
    return done.stdout or ""


def build_terms(tree: Path, data: Path, db: Path) -> None:
    run(tree, "-c", FETCH, str(data))
    run(tree, "-m", "wuwaterm.cli", "build-db", "--data-dir", str(data), "--db", str(db), "--atomic")


def build(work: Path, profile: SourceProfile, commit: str, version: dict[str, str]) -> None:
    """Build ``old-terms.db`` for the diff, then the new pin files and databases."""
    from wuwaterm.cjk_span import MATCHER_REVISION

    # The old side is the committed source: code and pin agree there even after
    # the working tree gained rules or source files only the new data has.
    old = work / "old"
    old.mkdir(parents=True)
    subprocess.run(["git", "archive", "--output", str(work / "old.tar"), "HEAD", "src"], cwd=ROOT, check=True)
    shutil.unpack_archive(work / "old.tar", old)
    build_terms(old, work / "old-data", work / "old-terms.db")
    shutil.rmtree(work / "old-data", ignore_errors=True)

    new = work / "new"
    for name in ("src", "scripts"):
        shutil.copytree(ROOT / name, new / name, ignore=shutil.ignore_patterns("__pycache__"))
    package = new / "src" / "wuwaterm"
    constants = package / "constants.py"
    replace_once(constants, f'pinned_commit="{profile.pinned_commit}"', f'pinned_commit="{commit}"')
    for key, value in pinned_version(profile).items():
        replace_once(constants, f'expected_{key}="{value}"', f'expected_{key}="{version[key]}"')
    replace_once(
        package / "curated_aliases.json",
        f'"source_commit": "{profile.pinned_commit}"',
        f'"source_commit": "{commit}"',
    )

    data, terms, knowledge = work / "data", work / "terms.db", work / "knowledge.db"
    build_terms(new, data, terms)
    run(new, "scripts/build_name_boundary.py", str(terms), "--data-dir", str(data))
    revision = run(new, "-c", REVISION, capture=True).strip()
    replace_once(
        package / "cjk_span.py",
        f'MATCHER_REVISION = "{MATCHER_REVISION}"',
        f'MATCHER_REVISION = "{revision}"',
    )
    run(
        new, "-m", "wuwaterm.cli", "build-kb",
        "--data-dir", str(data), "--db", str(knowledge), "--terms-db", str(terms),
    )  # fmt: skip
    run(
        new, "scripts/verify_db.py", str(terms), "--require-free-text-exclusions",
        "--require-free-text-zh-exclusions", "--require-localized-terms",
    )  # fmt: skip
    run(new, "scripts/verify_knowledge_db.py", str(knowledge), "--terms-db", str(terms), "--require-source-commit")
    run(new, "scripts/verify_exact_hits.py", str(terms))
    run(new, "scripts/verify_seed_terms.py", str(terms))


def publish(source: Path, target: Path) -> None:
    """Replace the pin files without ever opening one for writing.

    All four are written beside their targets first, so a full disk or a kill
    at that stage leaves every target, uncommitted edits included, as it was.
    """
    staged = {name: target / f".{name}.new" for name in PIN_FILES}
    try:
        for name, temporary in staged.items():
            temporary.write_bytes((source / name).read_bytes())
            shutil.copymode(target / name, temporary)
        for name, temporary in staged.items():
            os.replace(temporary, target / name)
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


# Report -----------------------------------------------------------------------


def unregistered_redirects(data: Path) -> Counter[int]:
    """``RedirectDbIndex`` values the builders do not know and therefore skip."""
    found: Counter[int] = Counter()
    for path in sorted(data.glob("Textmaps/*/multi_text/MultiText.json")):
        for row in json.loads(path.read_bytes()):
            index = row.get("RedirectDbIndex")
            if index not in (None, 0) and index not in TEXTMAP_REDIRECT_DIRS:
                found[index] += 1
    return found


def knowledge_facts(aliases: Path, knowledge: Path) -> tuple[dict[str, int], list[str]]:
    """Table counts, and curated alias targets that no longer carry any alias."""
    wanted = {entry["entity_id"] for entry in json.loads(aliases.read_bytes())["entries"]}
    with closing(sqlite3.connect(knowledge)) as conn:
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("kb_entities", "kb_aliases", "kb_contexts", "kb_relations")
        }
        rows = conn.execute("SELECT entity_id FROM kb_aliases WHERE trust_tier = 'community_curated'")
        linked = {row[0] for row in rows}
    return counts, sorted(wanted - linked)


def listed(lines: Sequence[str]) -> list[str]:
    rest = len(lines) - LISTED
    more = [f"- {rest} more (see --report-dir)"] if rest > 0 else []
    return [f"- {line}" for line in lines[:LISTED]] + more or ["- none"]


def summarize(
    report: diff_terms_db.DiffReport,
    heading: str,
    upstream: str,
    redirects: Counter[int],
    counts: dict[str, int],
    unlinked: list[str],
) -> str:
    """Markdown safe to paste into a public pull request: counts and short lists."""
    categories = sorted(set(report.old.category_counts) | set(report.new.category_counts))
    changed = [
        f"{item.category} `{item.old.text_key}`: {item.old.zh} / {item.old.en}"
        f" -> {item.new.zh} / {item.new.en}"
        for item in report.changed
    ]
    removed = [
        f"{term.category}: {term.zh} / {term.en}"
        for term in report.removed
        if term.category in CORE_CATEGORIES
    ]
    lines = [
        f"## {heading}",
        "",
        f"Upstream commit: {upstream}",
        "All four database verifiers passed.",
        "",
        f"Terms: {len(report.old.terms)} -> {len(report.new.terms)} ({len(report.added)} added,"
        f" {len(report.removed)} removed, {len(report.changed)} changed under the same key)",
        "",
        "| Category | Before | After |",
        "|---|---:|---:|",
        *(
            f"| {name} | {report.old.category_counts.get(name, 0)}"
            f" | {report.new.category_counts.get(name, 0)} |"
            for name in categories
        ),
        "",
        "Knowledge base: " + ", ".join(f"{name} {count}" for name, count in counts.items()),
        "",
        f"### Changed under the same key ({len(changed)})",
        *listed(changed),
        "",
        f"### Removed from core categories ({len(removed)})",
        *listed(removed),
        "",
        "### Unregistered RedirectDbIndex values",
        *listed([f"`{index}` on {count} rows" for index, count in sorted(redirects.items())]),
        "",
        f"### Curated alias targets left without any alias ({len(unlinked)})",
        *listed(unlinked),
    ]
    return "\n".join(lines) + "\n"


def upgrade(profile: SourceProfile, commit: str, work: Path, report_dir: Path | None) -> str:
    version = upstream_version(commit)
    build(work, profile, commit, version)
    report = diff_terms_db.diff_databases(work / "old-terms.db", work / "terms.db")
    package = work / "new" / "src" / "wuwaterm"
    counts, unlinked = knowledge_facts(package / "curated_aliases.json", work / "knowledge.db")
    # What the committed pin was built from, also under --rebuild.
    previous = {key: report.old.metadata[f"source_{key}"] for key in VERSION_FIELDS}
    text = summarize(
        report,
        f"Game data: {label(previous)} -> {label(version)}",
        commit_url(profile, commit),
        unregistered_redirects(work / "data"),
        counts,
        unlinked,
    )
    if report_dir:
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "diff.txt").write_text(diff_terms_db.report_to_text(report), encoding="utf-8")
    publish(package, ROOT / "src" / "wuwaterm")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--commit", help="upstream commit to pin (default: head of its default branch)")
    parser.add_argument("--report-dir", type=Path, help="also write the full name diff here; keep it out of Git")
    parser.add_argument("--work-dir", type=Path, help="build in this empty directory and keep the databases")
    parser.add_argument("--rebuild", action="store_true", help="build although the commit is already pinned")
    parser.add_argument("--notify", action="store_true", help="only open or update the reminder issue")
    parser.add_argument("--dry-run", action="store_true", help="with --notify: print, do not write to GitHub")
    parser.add_argument("--pinned", help="with --notify: compare with this commit instead of the pin")
    args = parser.parse_args(argv)

    profile = get_source_profile(PROFILE)
    if args.notify:
        pinned = checked_commit(args.pinned or profile.pinned_commit)
        return notify(profile, pinned, dry_run=args.dry_run)
    commit = checked_commit(args.commit or latest_commit(profile.repo_url))
    if commit == profile.pinned_commit and not args.rebuild:
        print(f"already pinned: {label(pinned_version(profile))} ({commit})")
        return 0

    from wuwaterm.native_kernel import native_kernel_available

    if not native_kernel_available():
        raise SystemExit("install the native text kernel first (CONTRIBUTING.md, 'Native text kernel')")
    work = args.work_dir.resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="wuwaterm-bump-"))
    try:
        text = upgrade(profile, commit, work, args.report_dir)
    except subprocess.CalledProcessError as error:
        print(f"a step failed with exit {error.returncode}; no pin file was changed", file=sys.stderr)
        return 1
    finally:
        if not args.work_dir:
            shutil.rmtree(work, ignore_errors=True)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

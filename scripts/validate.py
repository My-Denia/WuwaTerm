"""Run every offline gate this repository has, in one command.

The checks existed before this script did; what did not exist was one way to
run them. CI listed them as five separate workflow steps, the README listed
four of them, and `docs/validation.md` listed eleven POSIX-flavoured command
lines. Three lists drift: a gate added to CI is invisible to a contributor
reading the README, and a contributor who runs the README's list can be green
locally and red on the pull request. So the list lives HERE, once, and both CI
and the documentation point at this file instead of repeating it.

Standard library only, deliberately: this is the script someone runs BEFORE
they have worked out which extras to install, and it must be able to tell them
that the linter or the test runner is missing rather than fail on its own
imports. Server steps are spawned with ``sys.executable``, so the interpreter
that runs this script is the interpreter they run under - on Windows as well as
on Linux, where the documented `.venv/bin/python` prefix does not exist.

The working directory does not matter; the repository root is derived from this
file's location and every step is run there.

    python scripts/validate.py            # everything, in order
    python scripts/validate.py --list     # what it would run, runs nothing
    python scripts/validate.py --quick    # everything except the test suite
    python scripts/validate.py --cov      # run tests with coverage and floor gate
    python scripts/validate.py --only ruff
    python scripts/validate.py --parallel # run the suite across processes
    python scripts/validate.py --suite fast  # skip the deployment subprocess tests
    python scripts/validate.py --suite deploy  # only the deployment subprocess tests
    python scripts/validate.py --parallel=worksteal  # hand tests out one at a time

The ``--cov`` flag measures test coverage and enforces the regression floor
during the pytest step by passing ``--cov=src --cov-report=term-missing``.
It cannot be combined with ``--quick``, which skips the test suite entirely.

The ``--parallel`` flag hands the pytest step to ``pytest-xdist``
(``-n auto --dist loadfile``): the file is the unit of distribution, so tests
that share a module's fixtures or its module-level caches stay together.
``--parallel=worksteal`` asks for the stealing scheduler instead, which hands
tests out one at a time; it is what the CI job running the deployment tests
asks for, because a single module there can be minutes long and loadfile would
leave it on one worker while the rest idle. ``--workers N`` overrides the
process count, which is `auto` (one per CPU) unless CI is running a suite whose
tests spend their time waiting on the shell tooling they start.

The ``--suite`` selection is how one command serves three jobs: ``fast`` leaves
out the ``deploy_subprocess`` marker that ``tests/conftest.py`` applies to the
modules driving the deployment tooling, ``deploy`` is that group on its own, and
the default ``all`` runs everything.

Exit status is 0 only when every selected step passed. The first failing step
stops the run and its name is printed, so the output says which gate failed
rather than leaving the reader to match a traceback to a command.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple


ROOT = Path(__file__).resolve().parents[1]


class Step(NamedTuple):
    name: str
    # What a failure means, printed when the step fails and by --list.
    meaning: str
    # Arguments after the interpreter.
    argv: list[str]
    cwd: Path


# Marker expressions for `--suite`. `all` passes none: the default
# ``addopts`` in pyproject.toml already excludes the cross-component tests that
# need a pinned external checkout. The other two write the expression out in
# full instead of relying on that default, because a command-line `-m` replaces
# it rather than adding to it. `fast` and `deploy` partition the suite, which is
# how CI gives the deployment subprocess modules a job of their own.
SUITE_SELECTION = {
    "all": None,
    "fast": "not cross_component and not deploy_subprocess",
    "deploy": "not cross_component and deploy_subprocess",
}


SERVER_STEPS: list[Step] = [
    Step(
        "hygiene",
        "generated data, a database blob or runtime state would be committed",
        ["scripts/check_repo_hygiene.py"],
        ROOT,
    ),
    Step(
        "architecture",
        "an import crosses a layer boundary the architecture forbids",
        ["scripts/check_architecture_boundaries.py"],
        ROOT,
    ),
    Step(
        "api-contract",
        "the committed docs/api/openapi.json no longer equals what the app generates",
        ["scripts/check_api_contract.py"],
        ROOT,
    ),
    Step(
        "release-manifest",
        "contracts/products.json drifted from pyproject.toml, openapi.json, client pins, or docs/products.md",
        ["scripts/check_release_manifest.py"],
        ROOT,
    ),
    Step(
        "ruff",
        "the linter reports an error under the rule set pinned in pyproject.toml",
        ["-m", "ruff", "check", "."],
        ROOT,
    ),
    Step(
        "typing",
        "the type checker reports an error under pyproject.toml",
        ["-m", "mypy", "src/wuwaterm", "src/wuwaterm_api"],
        ROOT,
    ),
    Step(
        "pytest",
        "the repository test suite is red",
        ["-m", "pytest"],
        ROOT,
    ),
]


def selected_steps(args: argparse.Namespace) -> list[Step]:
    steps = list(SERVER_STEPS)
    if args.only:
        by_name = {step.name: step for step in steps}
        if args.only not in by_name:
            raise SystemExit(
                f"validate: unknown step {args.only!r}; known steps: "
                + ", ".join(by_name)
            )
        steps = [by_name[args.only]]
    elif args.quick:
        steps = [step for step in steps if step.name not in {"pytest"}]

    suite = getattr(args, "suite", "all")
    parallel = getattr(args, "parallel", None)
    workers = getattr(args, "workers", None)
    cov = getattr(args, "cov", False)
    durations = getattr(args, "durations", None)
    steps = [
        Step(
            step.name,
            (
                "the repository test suite is red or coverage falls below the floor"
                if step.name == "pytest" and cov
                else step.meaning
            ),
            pytest_argv(
                step.argv,
                suite=suite,
                parallel=parallel,
                workers=workers,
                cov=cov,
                durations=durations,
            )
            if step.name == "pytest"
            else step.argv,
            step.cwd,
        )
        for step in steps
    ]
    return steps


def pytest_argv(
    argv: list[str],
    *,
    suite: str,
    parallel: str | None,
    workers: int | None,
    cov: bool,
    durations: int | None = None,
) -> list[str]:
    extended = list(argv)
    selection = SUITE_SELECTION[suite]
    if selection is not None:
        extended += ["-m", selection]
    if parallel:
        extended += ["-n", "auto" if workers is None else str(workers), "--dist", parallel]
    if cov:
        extended += ["--cov=src", "--cov-report=term-missing"]
    if durations is not None:
        extended += [f"--durations={durations}"]
    return extended


def describe(steps: list[Step]) -> None:
    width = max(len(step.name) for step in steps)
    for step in steps:
        where = (
            ""
            if step.cwd == ROOT
            else f"  (in {step.cwd.relative_to(ROOT).as_posix()}/)"
        )
        python = "python"
        # Quoted because a marker expression is one argument with spaces in it,
        # and the point of this output is that it can be pasted back.
        print(f"{step.name.ljust(width)}  {python} {shlex.join(step.argv)}{where}")
        print(f"{' ' * width}  fails when: {step.meaning}")


def run(steps: list[Step]) -> int:
    for position, step in enumerate(steps, start=1):
        name = step.name
        command = [sys.executable, *step.argv]
        print(f"[{position}/{len(steps)}] {name}: {' '.join(command)}", flush=True)
        started = time.monotonic()
        try:
            completed = subprocess.run(command, cwd=step.cwd, check=False)
        except OSError as exc:  # interpreter or working directory unusable
            print(f"validate: step {name!r} could not start: {exc}", file=sys.stderr)
            return 1
        elapsed = time.monotonic() - started
        if completed.returncode != 0:
            print(
                f"validate: step {name!r} FAILED with exit code "
                f"{completed.returncode} after {elapsed:.1f}s - {step.meaning}",
                file=sys.stderr,
            )
            return completed.returncode
        print(f"    ok ({elapsed:.1f}s)", flush=True)
    print(f"validate: {len(steps)} step{'' if len(steps) == 1 else 's'} passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="validate",
        description="Run the repository's offline gates in one command.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        dest="list_only",
        help="print the steps and their commands, run nothing",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="skip the test suites; the fast gates only",
    )
    parser.add_argument(
        "--cov",
        action="store_true",
        help="measure test coverage and enforce regression floor in the pytest step",
    )
    parser.add_argument(
        "--parallel",
        nargs="?",
        const="loadfile",
        default=None,
        choices=["loadfile", "worksteal"],
        metavar="SCHEDULER",
        help=(
            "run the pytest step across processes; SCHEDULER is loadfile "
            "(the default) or worksteal"
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        metavar="N",
        help=(
            "worker processes for --parallel; the default is xdist's 'auto', "
            "which is one per CPU"
        ),
    )
    parser.add_argument(
        "--suite",
        choices=sorted(SUITE_SELECTION),
        default="all",
        help=(
            "'fast' leaves out the deployment subprocess tests, 'deploy' runs only "
            "those; the default is every test"
        ),
    )
    parser.add_argument(
        "--durations",
        type=int,
        metavar="N",
        help="pass --durations=N to pytest to report the N slowest tests",
    )
    parser.add_argument(
        "--only",
        metavar="NAME",
        help="run a single step by name",
    )
    args = parser.parse_args(argv)

    if args.quick and args.cov:
        parser.error(
            "--cov cannot be combined with --quick (coverage requires running the test suite)"
        )
    if args.workers is not None and not args.parallel:
        parser.error("--workers needs --parallel (it sets how many of them to start)")
    if args.only and args.only != "pytest" and args.cov:
        parser.error(
            f"--cov cannot be combined with --only {args.only!r} (coverage applies only to the pytest step)"
        )
    if args.durations is not None:
        if args.durations < 0:
            parser.error("--durations must be non-negative")
        if args.quick:
            parser.error("--durations cannot be combined with --quick")
        if args.only and args.only != "pytest":
            parser.error(
                f"--durations cannot be combined with --only {args.only!r}"
            )

    steps = selected_steps(args)
    if args.list_only:
        describe(steps)
        return 0
    return run(steps)


if __name__ == "__main__":
    raise SystemExit(main())

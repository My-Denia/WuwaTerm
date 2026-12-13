#!/usr/bin/env python3
"""Fail a pull request when a routed CI job did not succeed.

The workflow passes GitHub's ``needs`` context as JSON. Every job the source
job's routing selected must be ``success``; a job it did not select may be
``skipped`` (or ``success``, if it ran anyway - running more is never the
failure this gate reports). The Windows pair is epoch-bound rather than
routed: on a split source the Windows contract is routed and the historical
bundled Windows recipe must be skipped, and on a legacy source the reverse
holds.

The ``validated source`` receipt is deliberately not part of this: it stays
bound to push and workflow_dispatch runs, which ``scripts/verify_ci_source.py``
checks against the full job set.
"""

from __future__ import annotations

import json
import os
import sys

# Routed jobs whose flag and result must agree one-to-one. The Windows
# contract is handled separately because it is also bound to the source epoch.
ROUTED_JOBS = {
    "native": "native-wheel",
    "test": "test",
    "lock": "lock",
    "web": "web-contract",
    "telegram": "telegram-contract",
    "package": "package",
    "deploy": "deploy-boundary",
    "docs": "docs-check",
    "metadata": "metadata-check",
}


def _result(needs: dict, job: str) -> str:
    return str((needs.get(job) or {}).get("result"))


def _check_flag(errors: list[str], outputs: dict, flag: str, job: str, result: str) -> None:
    value = outputs.get(f"route_{flag}")
    if value not in ("true", "false"):
        errors.append(f"route_{flag} is {value!r}")
    elif value == "true" and result != "success":
        errors.append(f"{job} was selected but ended {result!r}")
    elif value == "false" and result not in ("skipped", "success"):
        errors.append(f"{job} was not selected but ended {result!r}")


def check(needs: dict) -> list[str]:
    """Return one line per routed-job failure, or an empty list when green."""
    errors: list[str] = []
    source = needs.get("source") or {}
    if source.get("result") != "success":
        errors.append(f"source ended {_result(needs, 'source')!r}")
    outputs = source.get("outputs") or {}
    epoch = outputs.get("source_epoch")
    if epoch not in ("split", "legacy"):
        errors.append(f"source epoch is {epoch!r}")
    for flag, job in ROUTED_JOBS.items():
        _check_flag(errors, outputs, flag, job, _result(needs, job))
    windows = _result(needs, "windows-contract")
    historical = _result(needs, "historical-windows")
    if epoch == "split":
        _check_flag(errors, outputs, "windows", "API to Windows contract", windows)
        if historical != "skipped":
            errors.append(f"historical Windows validation ended {historical!r} on a split source")
    elif epoch == "legacy":
        if windows != "skipped":
            errors.append(f"API to Windows contract ended {windows!r} on a legacy source")
        if historical != "success":
            errors.append(f"historical Windows validation ended {historical!r} on a legacy source")
    return errors


def main() -> int:
    try:
        needs = json.loads(os.environ["NEEDS"])
    except (KeyError, json.JSONDecodeError) as exc:
        print(f"pull request gate cannot read the needs context: {exc}", file=sys.stderr)
        return 1
    errors = check(needs)
    for error in errors:
        print(f"pull request gate: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())

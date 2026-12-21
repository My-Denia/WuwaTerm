#!/usr/bin/env python3
"""Replay a historical data pin and historical Core-curated inputs in isolation.

What it does
------------
1. Reads one historical commit of this repository and takes from it only the
   inputs a replay isolates: the ``arikatsu`` source profile (pin and expected
   versions), ``CORE_TERM_KEYS`` and ``curated_aliases.json``.
2. Installs those inputs over the current engine *in process*, before the
   builder modules are imported. Nothing under ``src/`` is modified.
3. Builds ``terms.db`` (current terms schema) and the companion current
   ``knowledge.db`` into a work directory from a WutheringData checkout at the
   historical pin, then verifies both with the repository's own verifiers plus
   the terms/knowledge pairing checks.
4. Optionally probes the historical translation plan with source text that
   first appeared in a later data revision, and scores the frozen plan against
   that revision's answer text.

What it is not
--------------
No model is called, so this is not a translation-quality measurement. Every
plan is frozen before the later answer is read, and the answer is used only
for independent scoring. The summary reports reference agreement and
dictionary coverage, never a "better" or "worse" translation claim.

All inputs are public: this repository's own history and the Arikatsu
WutheringWaves_Data repository. The script needs no credential, writes no
database or text outside its work directory and uploads nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import json
import re
import subprocess
import sys
import time
import types
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.dont_write_bytecode = True

DEFAULT_HISTORICAL_CORE_COMMIT = "e5ff365be41dd0b04d4654f30f6f05d6410172d8"
DEFAULT_PROBE_DATA_COMMIT = "a96f6c6e87717d528a340de37374d9fc5a5ba563"
DEFAULT_PROBE_KEYS = ("FavorStory_151205_Content", "FavorWord_151216_Content")
MULTITEXT_PATH = "Textmaps/{lang}/multi_text/MultiText.json"
PROBE_LANG = "zh-Hans"
MAX_REPORT_DETAILS = 50
# The numeric id an answer anchor refers to is the one in an official
# ``Term<n>_Title`` key; numeric ids on other rows (speakers, items) are not
# term ids and must never resolve an anchor.
TERM_TITLE_RE = re.compile(r"^Term(\d+)_Title$")


class ReplayError(RuntimeError):
    """A replay precondition or invariant failed."""


# ---------------------------------------------------------------------------
# Git and historical input extraction
# ---------------------------------------------------------------------------


def _run_git(repo: Path, args: Sequence[str], *, text: bool = True) -> str | bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ReplayError(f"git {' '.join(args)} failed in {repo}: {stderr}")
    return proc.stdout.decode("utf-8", errors="replace") if text else proc.stdout


def _git_show(repo: Path, rev: str, path: str) -> bytes:
    return _run_git(repo, ["show", f"{rev}:{path}"], text=False)  # type: ignore[return-value]


def _git_commit_exists(repo: Path, rev: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{rev}^{{commit}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


def _exec_constants(source: bytes, label: str) -> dict[str, Any]:
    """Evaluate one constants module and return its namespace.

    The historical file is public repository code and imports only the
    standard library. Executing it (rather than pattern-matching literals)
    keeps ``SourceProfile(...)`` and the curated dictionaries exact. It runs
    in a temporary module so ``@dataclass`` can resolve its own module.
    """
    module_name = f"_wuwaterm_replay_constants_{label.replace(':', '_')}"
    module = types.ModuleType(module_name)
    sys.modules[module_name] = module
    try:
        exec(compile(source, f"<constants {label}>", "exec"), module.__dict__)
    except Exception as exc:  # noqa: BLE001 - report the exact module that failed
        raise ReplayError(f"cannot evaluate constants from {label}: {exc}") from exc
    finally:
        sys.modules.pop(module_name, None)
    return dict(module.__dict__)


def _alias_entries(raw: bytes) -> list[Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReplayError(f"invalid curated_aliases.json: {exc}") from exc
    entries = payload.get("entries") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        raise ReplayError("curated_aliases.json must contain an 'entries' list")
    return entries


@dataclass(frozen=True)
class CoreInputs:
    """The isolatable inputs one Core commit carries, plus their identity."""

    commit: str
    profile: Any
    core_term_keys: Mapping[str, str]
    curated_aliases_bytes: bytes
    curated_alias_entries: int

    @property
    def pinned_commit(self) -> str:
        return str(self.profile.pinned_commit)

    @property
    def curated_aliases_sha256(self) -> str:
        return hashlib.sha256(self.curated_aliases_bytes).hexdigest()


def load_core_inputs(commit: str) -> CoreInputs:
    if not _git_commit_exists(ROOT, commit):
        raise ReplayError(
            f"commit {commit} is not available in this checkout; fetch it first"
        )
    resolved = str(_run_git(ROOT, ["rev-parse", f"{commit}^{{commit}}"]).strip())
    constants = _exec_constants(
        _git_show(ROOT, resolved, "src/wuwaterm/constants.py"),
        f"constants@{resolved[:12]}",
    )
    profiles = constants.get("SOURCE_PROFILES")
    core_term_keys = constants.get("CORE_TERM_KEYS")
    if not isinstance(profiles, dict) or "arikatsu" not in profiles:
        raise ReplayError(f"{resolved} carries no arikatsu source profile")
    if not isinstance(core_term_keys, dict) or not core_term_keys:
        raise ReplayError(f"{resolved} carries no CORE_TERM_KEYS")
    aliases = _git_show(ROOT, resolved, "src/wuwaterm/curated_aliases.json")
    return CoreInputs(
        commit=resolved,
        profile=profiles["arikatsu"],
        core_term_keys=dict(core_term_keys),
        curated_aliases_bytes=aliases,
        curated_alias_entries=len(_alias_entries(aliases)),
    )


# ---------------------------------------------------------------------------
# In-process isolation
# ---------------------------------------------------------------------------


@dataclass
class Isolation:
    receipt: dict[str, Any]
    alias_reads: list[str]
    recording: bool = True


def install_isolation(historical: CoreInputs, current: CoreInputs) -> Isolation:
    """Overlay the historical inputs on the current engine before any import.

    ``CORE_TERM_KEYS`` keeps the same dict object (cleared and refilled), so a
    module that already bound it sees the historical values, and the builder is
    imported only after the patch so its derived frozenset is historical too.
    """
    if "wuwaterm.builder" in sys.modules or "wuwaterm.knowledge_builder" in sys.modules:
        raise ReplayError(
            "isolation must be installed before wuwaterm.builder or "
            "wuwaterm.knowledge_builder is imported"
        )

    import wuwaterm.constants as constants

    current_profile = constants.SOURCE_PROFILES["arikatsu"]
    applied_profile = replace(
        current_profile,
        pinned_commit=historical.profile.pinned_commit,
        expected_game_version=historical.profile.expected_game_version,
        expected_resource_version=historical.profile.expected_resource_version,
        expected_changelist=historical.profile.expected_changelist,
        representative_exact_hits=historical.profile.representative_exact_hits,
    )
    constants.SOURCE_PROFILES["arikatsu"] = applied_profile

    constants.CORE_TERM_KEYS.clear()
    constants.CORE_TERM_KEYS.update(historical.core_term_keys)

    import wuwaterm.knowledge_db as knowledge_db

    isolation = Isolation(receipt={}, alias_reads=[])

    def _read_historical_aliases() -> bytes:
        if isolation.recording:
            isolation.alias_reads.append(historical.curated_aliases_sha256)
        return historical.curated_aliases_bytes

    # Patch the single packaged-resource reader. knowledge_builder binds it at
    # import time below, and the KB feature fingerprint hashes it too, so both
    # the curated aliases and the recorded builder identity are historical.
    knowledge_db.read_packaged_curated_aliases_bytes = _read_historical_aliases

    import wuwaterm.knowledge_builder as knowledge_builder

    if knowledge_builder.read_packaged_curated_aliases_bytes is not _read_historical_aliases:
        raise ReplayError("knowledge_builder did not bind the isolated alias reader")
    loaded = knowledge_builder.load_curated_aliases()
    if len(loaded) != historical.curated_alias_entries:
        raise ReplayError(
            "the historical curated_aliases.json did not load completely: "
            f"{len(loaded)} of {historical.curated_alias_entries} entries"
        )
    if isolation.alias_reads[-1] != historical.curated_aliases_sha256:
        raise ReplayError("the builder did not read the historical curated aliases")
    # The self-check above proves the patched reader works; clear it so the
    # remaining reads can only come from the actual database build.
    isolation.alias_reads.clear()

    import wuwaterm.builder as builder

    if builder.CORE_TERM_KEYS is not constants.CORE_TERM_KEYS:
        raise ReplayError("builder bound a different CORE_TERM_KEYS object")
    if builder.ARIKATSU_CORE_TEXT_IDS != frozenset(historical.core_term_keys):
        raise ReplayError("builder derived core text ids from the wrong CORE_TERM_KEYS")

    current_only_keys = sorted(set(current.core_term_keys) - set(historical.core_term_keys))
    if any(key in constants.CORE_TERM_KEYS for key in current_only_keys):
        raise ReplayError("current-only CORE_TERM_KEYS leaked into the replay")

    receipt: dict[str, Any] = {
        "historical_core_commit": historical.commit,
        "current_core_commit": current.commit,
        "data_pin": {
            "replayed": applied_profile.pinned_commit,
            "current": current.pinned_commit,
            "differs": applied_profile.pinned_commit != current.pinned_commit,
            "expected_game_version": applied_profile.expected_game_version,
            "expected_resource_version": applied_profile.expected_resource_version,
            "expected_changelist": applied_profile.expected_changelist,
        },
        "core_term_keys": {
            "replayed": len(historical.core_term_keys),
            "current": len(current.core_term_keys),
            "current_only": current_only_keys,
            "differs": dict(historical.core_term_keys) != dict(current.core_term_keys),
        },
        "curated_aliases": {
            "replayed_entries": historical.curated_alias_entries,
            "current_entries": current.curated_alias_entries,
            "replayed_sha256": historical.curated_aliases_sha256,
            "current_sha256": current.curated_aliases_sha256,
            "differs": historical.curated_aliases_sha256
            != current.curated_aliases_sha256,
        },
        "current_inputs_excluded": True,
    }
    for name in ("data_pin", "core_term_keys", "curated_aliases"):
        if not receipt[name]["differs"]:
            raise ReplayError(
                f"the historical commit does not differ from the current tree in {name}; "
                "nothing would be replayed"
            )
    isolation.receipt = receipt
    return isolation


def verify_isolation_after_build(
    isolation: Isolation, historical: CoreInputs, stats: Any
) -> dict[str, Any]:
    import wuwaterm.constants as constants
    from wuwaterm.constants import get_source_profile

    applied_pin = get_source_profile("arikatsu").pinned_commit
    if applied_pin != historical.pinned_commit:
        raise ReplayError(f"data pin drifted during the replay: {applied_pin}")
    if dict(constants.CORE_TERM_KEYS) != dict(historical.core_term_keys):
        raise ReplayError("CORE_TERM_KEYS drifted during the replay")
    applied_aliases = stats.curated_aliases + stats.skipped_curated_aliases
    if applied_aliases != historical.curated_alias_entries:
        raise ReplayError(
            "the knowledge build consumed "
            f"{applied_aliases} curated aliases, expected "
            f"{historical.curated_alias_entries}"
        )
    reads = tuple(isolation.alias_reads)
    # Stop recording before any verifier runs: only the build window counts.
    isolation.recording = False
    if not reads:
        raise ReplayError(
            "the database build never read curated aliases; isolation is unproven"
        )
    read_hashes = set(reads)
    if read_hashes != {historical.curated_aliases_sha256}:
        raise ReplayError(
            "the database build read non-historical curated aliases: "
            f"{sorted(read_hashes)}"
        )
    return {
        "applied_data_pin": applied_pin,
        "applied_core_term_keys": len(constants.CORE_TERM_KEYS),
        "applied_curated_aliases": applied_aliases,
        "added_curated_aliases": stats.curated_aliases,
        "skipped_curated_aliases": stats.skipped_curated_aliases,
        "curated_alias_read_sha256": sorted(read_hashes),
        "curated_alias_reads": len(reads),
        "build_used_only_historical_inputs": True,
    }


# ---------------------------------------------------------------------------
# Data checkout, database build and verification
# ---------------------------------------------------------------------------


def require_data_checkout(data_dir: Path, pin: str) -> None:
    """Reuse the product's source check against the replayed profile."""
    from wuwaterm.data_source import DataSourceError, inspect_data_source

    try:
        inspect_data_source(data_dir, "arikatsu")
    except DataSourceError as exc:
        raise ReplayError(
            f"{data_dir} is not a clean WutheringData checkout at {pin}: {exc}"
        ) from exc


def prepare_data_checkout(
    data_dir: Path, historical: CoreInputs, *, fetch: bool
) -> None:
    if data_dir.exists():
        require_data_checkout(data_dir, historical.pinned_commit)
        return
    if not fetch:
        raise ReplayError(
            f"{data_dir} does not exist; pass --fetch-data to clone the "
            "historical pin, or provide an existing checkout"
        )
    from wuwaterm.data_source import refresh_data

    print(f"fetching WutheringData {historical.pinned_commit} into {data_dir}")
    refresh_data(data_dir, profile_name="arikatsu")
    require_data_checkout(data_dir, historical.pinned_commit)


def ensure_commit(data_dir: Path, commit: str, *, fetch: bool) -> None:
    if _git_commit_exists(data_dir, commit):
        return
    if not fetch:
        raise ReplayError(
            f"data commit {commit} is not in {data_dir}; pass --fetch-probe"
        )
    print(f"fetching probe data commit {commit}")
    _run_git(data_dir, ["fetch", "--depth", "1", "origin", commit])
    if not _git_commit_exists(data_dir, commit):
        raise ReplayError(f"fetching {commit} did not make it available")


def _fresh_work_dir(work_dir: Path, *, force: bool) -> None:
    if work_dir.exists() and not force:
        leftovers = sorted(p.name for p in work_dir.iterdir())
        if leftovers:
            raise ReplayError(
                f"work directory {work_dir} is not empty ({leftovers}); pass "
                "--force to replace its replay outputs"
            )
    work_dir.mkdir(parents=True, exist_ok=True)


def build_replayed_databases(
    data_dir: Path, work_dir: Path, *, force: bool
) -> tuple[Path, Path, Any]:
    _fresh_work_dir(work_dir, force=force)
    terms_db = work_dir / "terms.db"
    knowledge_db = work_dir / "knowledge.db"
    for path in (terms_db, knowledge_db):
        if path.exists():
            path.unlink()

    from wuwaterm.builder import build_database_atomic
    from wuwaterm.knowledge_builder import build_knowledge_database

    started = time.monotonic()
    print("building terms.db from the historical pin")
    term_count = build_database_atomic(data_dir, terms_db, profile_name="arikatsu")
    print(f"building knowledge.db from the historical pin (terms: {term_count})")
    stats = build_knowledge_database(
        data_dir, knowledge_db, terms_db_path=terms_db, profile_name="arikatsu"
    )
    print(
        f"built {term_count} extracted term records and {stats.entities} "
        f"knowledge entities in {round(time.monotonic() - started, 3)}s"
    )
    return terms_db, knowledge_db, stats


def verify_replayed_databases(
    terms_db: Path, knowledge_db: Path, historical: CoreInputs
) -> dict[str, Any]:
    from scripts import verify_db, verify_knowledge_db

    term_counts, term_metadata = verify_db.verify_database(
        terms_db,
        profile_name="arikatsu",
        require_free_text_exclusions=True,
        require_free_text_zh_exclusions=True,
        # The 3.7 checkout carries ja/ko TextMaps, so schema-3 localization
        # coverage is a real check here, not a claim the document makes.
        require_localized_terms=True,
    )
    kb_counts, kb_metadata = verify_knowledge_db.verify_knowledge_database(
        knowledge_db, terms_db_path=terms_db
    )

    from wuwaterm.db import SCHEMA_VERSION
    from wuwaterm.knowledge_db import (
        KB_BUILDER_VERSION,
        compute_terms_db_revision,
        connect_knowledge_db_read_only,
    )

    with closing(connect_knowledge_db_read_only(knowledge_db)) as conn:
        kb_totals = {
            "entities": int(
                conn.execute("SELECT COUNT(*) FROM kb_entities").fetchone()[0]
            ),
            "aliases": int(
                conn.execute("SELECT COUNT(*) FROM kb_aliases").fetchone()[0]
            ),
            "contexts": int(
                conn.execute("SELECT COUNT(*) FROM kb_contexts").fetchone()[0]
            ),
            "relations": int(
                conn.execute("SELECT COUNT(*) FROM kb_relations").fetchone()[0]
            ),
        }

    terms_revision = compute_terms_db_revision(terms_db)
    pin = historical.pinned_commit
    if term_metadata.get("source_commit") != pin:
        raise ReplayError("terms.db source_commit is not the historical pin")
    if kb_metadata.get("source_commit") != pin:
        raise ReplayError("knowledge.db source_commit is not the historical pin")
    if kb_metadata.get("terms_db_revision") != terms_revision:
        raise ReplayError("knowledge.db is not paired with the replayed terms.db")
    if term_metadata.get("schema_version") != SCHEMA_VERSION:
        raise ReplayError(f"the replayed terms.db is not schema {SCHEMA_VERSION}")
    if kb_metadata.get("kb_builder_version") != KB_BUILDER_VERSION:
        raise ReplayError(
            f"the replayed knowledge.db is not builder {KB_BUILDER_VERSION}"
        )
    if kb_metadata.get("source_game_version") != str(
        historical.profile.expected_game_version
    ):
        raise ReplayError("knowledge.db did not record the historical game version")

    return {
        "terms": {
            "schema_version": term_metadata.get("schema_version"),
            "source_commit": term_metadata.get("source_commit"),
            "source_game_version": term_metadata.get("source_game_version"),
            "source_resource_version": term_metadata.get("source_resource_version"),
            "source_changelist": term_metadata.get("source_changelist"),
            "term_count": sum(term_counts.values()),
            "categories": dict(sorted(term_counts.items())),
            "terms_db_revision": terms_revision,
        },
        "knowledge": {
            "kb_builder_version": kb_metadata.get("kb_builder_version"),
            "kb_schema_version": kb_metadata.get("kb_schema_version"),
            "source_commit": kb_metadata.get("source_commit"),
            "source_game_version": kb_metadata.get("source_game_version"),
            "terms_db_revision": kb_metadata.get("terms_db_revision"),
            "kb_feature_fingerprint": kb_metadata.get("kb_feature_fingerprint"),
            **kb_totals,
            "entity_types": dict(sorted(kb_counts.items())),
        },
        "pairing": {
            "source_commit_matches": True,
            "terms_db_revision_matches": True,
            "terms_schema": SCHEMA_VERSION,
            "knowledge_builder": KB_BUILDER_VERSION,
        },
    }


# ---------------------------------------------------------------------------
# Later-version probe texts and plan scoring
# ---------------------------------------------------------------------------


def multitext_texts(
    data_dir: Path, rev: str, lang: str, wanted: Sequence[str]
) -> dict[str, str]:
    """Read wanted TextMap keys from one MultiText file and drop the rest.

    The full array is parsed once and released on return, so two languages are
    never resident together and only the wanted surfaces survive.
    """
    wanted_set = set(wanted)
    raw = _git_show(data_dir, rev, MULTITEXT_PATH.format(lang=lang))
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReplayError(f"cannot parse MultiText {lang} at {rev[:12]}: {exc}") from exc
    found = {
        str(row["Id"]): row["Content"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("Id"), str)
        and row["Id"] in wanted_set
        and isinstance(row.get("Content"), str)
    }
    del rows, raw
    gc.collect()
    return found


def freeze_plan(plan: Any) -> dict[str, Any]:
    """Turn one TranslationPlan into plain data, frozen before the answer is read."""
    return {
        "locks": [{"zh": zh, "en": en} for _placeholder, zh, en in plan.locks],
        "references": [
            {
                "source": row.source,
                "zh": row.zh,
                "en": row.en,
                "category": row.category,
                "origin": row.origin,
                "reason": row.reason,
            }
            for row in plan.references
        ],
        "knowledge_candidates": [
            {
                "entity_id": row.entity_id,
                "source_surface": row.source_surface,
                "zh": row.zh,
                "en": row.en,
                "entity_type": row.entity_type,
                "trust_tier": row.trust_tier,
                "retrieval_channel": row.retrieval_channel,
                "evidence_tier": row.evidence_tier,
                "score": round(float(row.score), 6),
            }
            for row in plan.domain_knowledge_candidates
        ],
        "ambiguous_mentions": len(plan.ambiguous),
        "parallel_examples": len(plan.parallel_examples),
        "knowledge_revision": (
            str(plan.knowledge_revision)
            if plan.knowledge_revision is not None
            else None
        ),
        "context_supplied": plan.context is not None,
    }


@dataclass(frozen=True)
class DictionaryIndex:
    en_to_zh: Mapping[str, tuple[str, ...]]
    by_term_id: Mapping[str, tuple[tuple[str, str], ...]]
    zh_surfaces: frozenset[str]
    term_id_control: Mapping[str, Any]


def load_dictionary_index(terms_db: Path) -> DictionaryIndex:
    from wuwaterm.db import connect
    from wuwaterm.normalize import normalize_text

    en_to_zh: dict[str, set[str]] = {}
    by_term_id: dict[str, set[tuple[str, str]]] = {}
    other_numeric_ids: dict[str, set[tuple[str, str]]] = {}
    zh_surfaces: set[str] = set()
    with connect(terms_db) as conn:
        rows = conn.execute(
            "SELECT text_key, source_id, zh, en FROM terms ORDER BY id"
        ).fetchall()
    for row in rows:
        zh = normalize_text(str(row["zh"] or ""))
        en = normalize_text(str(row["en"] or ""))
        if zh:
            zh_surfaces.add(zh)
            if en:
                en_to_zh.setdefault(en, set()).add(zh)
        pair = (str(row["zh"] or ""), str(row["en"] or ""))
        title = TERM_TITLE_RE.fullmatch(str(row["text_key"] or ""))
        if title is not None:
            by_term_id.setdefault(title.group(1), set()).add(pair)
        elif str(row["source_id"] or "").isdigit():
            other_numeric_ids.setdefault(str(row["source_id"]), set()).add(pair)

    # Negative control: a numeric id that only belongs to a non-Term row must
    # not resolve as a term id. Colliding ids may resolve, but only to the
    # Term-title pairs.
    unrelated = sorted(set(other_numeric_ids) - set(by_term_id))
    if not unrelated:
        raise ReplayError(
            "numeric term-id negative control did not run: no non-Term numeric id"
        )
    leaked = {
        term_id: sorted(str(pair) for pair in other_numeric_ids[term_id] & by_term_id.get(term_id, set()))
        for term_id in sorted(set(other_numeric_ids) & set(by_term_id))
        if other_numeric_ids[term_id] & by_term_id.get(term_id, set())
    }
    if leaked:
        raise ReplayError(f"numeric source ids leaked into the term-id index: {leaked}")
    control = {
        "term_title_ids": len(by_term_id),
        "other_numeric_ids": len(other_numeric_ids),
        "numeric_collisions": len(set(other_numeric_ids) & set(by_term_id)),
        "negative_control_id": unrelated[0],
        "negative_control_resolved": unrelated[0] in by_term_id,
        "leaked_pairs": 0,
    }
    if control["negative_control_resolved"]:
        raise ReplayError("an unrelated numeric id resolved as a term id")

    return DictionaryIndex(
        en_to_zh={key: tuple(sorted(value)) for key, value in sorted(en_to_zh.items())},
        by_term_id={key: tuple(sorted(value)) for key, value in sorted(by_term_id.items())},
        zh_surfaces=frozenset(zh_surfaces),
        term_id_control=control,
    )


def classify_answer_anchor(
    term_id: str, surface: str, index: DictionaryIndex
) -> dict[str, Any]:
    """Classify one later-answer anchor against the historical dictionary.

    The id is the stronger identity signal, so it wins when both are known:
    ``known_correct`` (same id, same name), ``later_mapping`` (same id, the
    later answer uses another name), ``same_name_conflict`` (the name exists
    historically under another id) and ``pure_new_name`` (neither exists).
    """
    from wuwaterm.normalize import normalize_text

    surface_norm = normalize_text(surface)
    rows = index.by_term_id.get(term_id, ())
    historical_zh = sorted({normalize_text(zh) for zh, _en in rows if zh})
    if rows:
        klass = (
            "known_correct"
            if surface_norm in historical_zh
            else "later_mapping"
        )
    elif surface_norm in index.zh_surfaces:
        klass = "same_name_conflict"
    else:
        klass = "pure_new_name"
    return {
        "term_id": term_id,
        "surface": surface,
        "class": klass,
        "historical_zh": historical_zh,
    }


def classify_plan_reference(
    reference: Mapping[str, Any], answer_norm: str, index: DictionaryIndex
) -> dict[str, Any]:
    from wuwaterm.normalize import normalize_text

    target = normalize_text(str(reference.get("zh") or ""))
    source = normalize_text(str(reference.get("en") or ""))
    competitors = sorted(set(index.en_to_zh.get(source, ())) - {target})
    competing_hits = [name for name in competitors if name and name in answer_norm]
    if target and target in answer_norm:
        klass = "confirmed"
    elif competing_hits:
        klass = "same_name_conflict"
    else:
        klass = "unconfirmed"
    return {
        **dict(reference),
        "class": klass,
        "answer_contains_target": bool(target) and target in answer_norm,
        "competing_historical_names": competitors,
        "competing_names_in_answer": competing_hits,
    }


def _count(rows: Sequence[Mapping[str, Any]], name: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        value = str(row[name])
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def _bounded(values: Sequence[Any]) -> dict[str, Any]:
    return {
        "count": len(values),
        "items": list(values[:MAX_REPORT_DETAILS]),
        "truncated": len(values) > MAX_REPORT_DETAILS,
    }


def score_probe(
    key: str,
    frozen: Mapping[str, Any],
    answer: str,
    index: DictionaryIndex,
    *,
    source_chars: int,
) -> dict[str, Any]:
    from wuwaterm.knowledge_builder import extract_te_anchors
    from wuwaterm.normalize import normalize_text, strip_markup

    answer_norm = normalize_text(strip_markup(answer))
    anchor_rows = [
        classify_answer_anchor(term_id, surface, index)
        for term_id, surface in extract_te_anchors(answer)
    ]
    reference_rows = [
        classify_plan_reference(reference, answer_norm, index)
        for reference in frozen["references"]
    ]
    kb_types: dict[str, int] = {}
    for candidate in frozen["knowledge_candidates"]:
        entity_type = str(candidate["entity_type"])
        kb_types[entity_type] = kb_types.get(entity_type, 0) + 1

    return {
        "probe_key": key,
        "source_chars": source_chars,
        "answer_chars": len(answer),
        "plan": {
            "locks": len(frozen["locks"]),
            "references": len(frozen["references"]),
            "knowledge_candidates": len(frozen["knowledge_candidates"]),
            "knowledge_candidate_types": dict(sorted(kb_types.items())),
            "ambiguous_mentions": frozen["ambiguous_mentions"],
            "parallel_examples": frozen["parallel_examples"],
            "knowledge_revision": frozen["knowledge_revision"],
            "context_supplied": frozen["context_supplied"],
        },
        "plan_reference_classes": _count(reference_rows, "class"),
        "answer_anchor_classes": _count(anchor_rows, "class"),
        "details": {
            "plan_references": _bounded(reference_rows),
            "answer_anchors": _bounded(anchor_rows),
        },
    }


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Replay a historical Core-curated input set against the current "
            "engine in isolation and verify the rebuilt terms/knowledge pair."
        )
    )
    parser.add_argument(
        "--historical-core-commit",
        default=DEFAULT_HISTORICAL_CORE_COMMIT,
        help="This repository's commit whose isolated inputs are replayed.",
    )
    parser.add_argument(
        "--data-dir", type=Path, help="WutheringData checkout at the historical pin."
    )
    parser.add_argument(
        "--fetch-data",
        action="store_true",
        help="Clone the historical pin into --data-dir when it does not exist.",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        help="Directory for terms.db, knowledge.db and the JSON report.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace replay outputs already in --work-dir.",
    )
    parser.add_argument(
        "--probe-data-commit",
        default=DEFAULT_PROBE_DATA_COMMIT,
        help="Later WutheringData commit whose new text probes the plan.",
    )
    parser.add_argument(
        "--fetch-probe",
        action="store_true",
        help="Fetch --probe-data-commit into the data checkout when missing.",
    )
    parser.add_argument(
        "--probe-keys",
        default=",".join(DEFAULT_PROBE_KEYS),
        help="Comma-separated TextMap keys that first appear in the probe commit.",
    )
    parser.add_argument(
        "--skip-probes",
        action="store_true",
        help="Build and verify only; read no later-version text.",
    )
    parser.add_argument(
        "--check-inputs",
        action="store_true",
        help=(
            "Only read and compare the historical and current isolated inputs; "
            "build nothing and touch no data checkout."
        ),
    )
    return parser.parse_args(argv)


def _print_isolation(receipt: Mapping[str, Any]) -> None:
    pin = receipt["data_pin"]
    keys = receipt["core_term_keys"]
    aliases = receipt["curated_aliases"]
    print("historical isolation inputs")
    print(f"  historical Core: {receipt['historical_core_commit']}")
    print(f"  current Core:    {receipt['current_core_commit']}")
    print(
        f"  data pin:        {pin['replayed']} ({pin['expected_game_version']} / "
        f"{pin['expected_resource_version']} / {pin['expected_changelist']}) "
        f"[current {pin['current']}]"
    )
    print(
        f"  core term keys:  {keys['replayed']} [current {keys['current']}; "
        f"{len(keys['current_only'])} current-only excluded]"
    )
    print(
        f"  curated aliases: {aliases['replayed_entries']} entries "
        f"{aliases['replayed_sha256'][:12]} [current "
        f"{aliases['current_entries']} entries {aliases['current_sha256'][:12]}]"
    )


def _print_probe(result: Mapping[str, Any]) -> None:
    if result.get("deterministic_answer"):
        print(
            f"probe {result['probe_key']}: the historical dictionary answers it "
            "exactly; no plan was built"
        )
        return
    plan = result["plan"]
    print(f"probe {result['probe_key']} (answer {result['answer_chars']} chars)")
    print(
        f"  plan: {plan['references']} references, {plan['locks']} locks, "
        f"{plan['knowledge_candidates']} KB candidates"
    )
    print(f"  reference classes: {result['plan_reference_classes']}")
    print(f"  answer anchors:    {result['answer_anchor_classes']}")


def _run_probes(
    data_dir: Path,
    terms_db: Path,
    knowledge_db: Path,
    historical: CoreInputs,
    probe_commit: str,
    probe_keys: Sequence[str],
    *,
    fetch_probe: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    ensure_commit(data_dir, probe_commit, fetch=fetch_probe)
    wanted = list(dict.fromkeys(probe_keys))
    if not wanted:
        return [], {}

    # One-way guard: the historical checkout must not already contain these
    # keys, so the probe is new entry text rather than a replay of an entry the
    # historical dictionary was built from.
    historical_present = sorted(
        set(multitext_texts(data_dir, historical.pinned_commit, "en", wanted))
        | set(multitext_texts(data_dir, historical.pinned_commit, PROBE_LANG, wanted))
    )
    if historical_present:
        raise ReplayError(
            f"probe keys already exist at the historical pin: {historical_present}"
        )

    # Read the source side only, freeze every plan, then read the answer.
    probe_en = multitext_texts(data_dir, probe_commit, "en", wanted)
    missing = [key for key in wanted if key not in probe_en]
    if missing:
        raise ReplayError(f"probe keys missing from {probe_commit} en: {missing}")

    from wuwaterm.application import build_translator

    print(f"planning {len(wanted)} probe(s) with the replayed dictionary")
    translator = build_translator(
        terms_db, knowledge_db_path=knowledge_db, parallel_examples_enabled=False
    )
    frozen: dict[str, dict[str, Any]] = {}
    exact_answers: dict[str, str] = {}
    source_chars: dict[str, int] = {}
    source_hashes: dict[str, str] = {}
    try:
        for key in wanted:
            source_chars[key] = len(probe_en[key])
            source_hashes[key] = hashlib.sha256(
                probe_en[key].encode("utf-8")
            ).hexdigest()
            exact, plan = translator.plan_translation(probe_en[key], to_chinese=True)
            if plan is None:
                if exact is not None:
                    exact_answers[key] = exact
                continue
            frozen[key] = freeze_plan(plan)
    finally:
        asyncio.run(translator.aclose())
    del probe_en
    gc.collect()

    probe_zh = multitext_texts(data_dir, probe_commit, PROBE_LANG, wanted)
    index = load_dictionary_index(terms_db)
    results: list[dict[str, Any]] = []
    for key in wanted:
        if key not in frozen:
            results.append(
                {
                    "probe_key": key,
                    "source_chars": source_chars.get(key),
                    "source_sha256": source_hashes.get(key),
                    "deterministic_answer": key in exact_answers,
                    "plan": {},
                    "plan_reference_classes": {},
                    "answer_anchor_classes": {},
                    "details": {},
                }
            )
            continue
        answer = probe_zh.get(key)
        if answer is None:
            raise ReplayError(f"probe key {key} has no {PROBE_LANG} answer")
        result = score_probe(
            key, frozen[key], answer, index, source_chars=source_chars[key]
        )
        result["source_sha256"] = source_hashes[key]
        result["deterministic_answer"] = False
        results.append(result)
    return results, dict(index.term_id_control)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    started = time.time()

    historical = load_core_inputs(args.historical_core_commit)
    current = load_core_inputs("HEAD")
    isolation = install_isolation(historical, current)
    _print_isolation(isolation.receipt)

    if args.check_inputs:
        print(json.dumps(isolation.receipt, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.data_dir is None:
        raise ReplayError("--data-dir is required unless --check-inputs is given")
    data_dir = args.data_dir.resolve()
    prepare_data_checkout(data_dir, historical, fetch=args.fetch_data)

    work_dir = (
        args.work_dir.resolve()
        if args.work_dir is not None
        else Path("/tmp") / f"historical-replay-{historical.commit[:12]}"
    )
    terms_db, knowledge_db, stats = build_replayed_databases(
        data_dir, work_dir, force=args.force
    )
    isolation_after = verify_isolation_after_build(isolation, historical, stats)
    verification = verify_replayed_databases(terms_db, knowledge_db, historical)

    probes: list[dict[str, Any]] = []
    probe_index_control: dict[str, Any] = {}
    if not args.skip_probes:
        probes, probe_index_control = _run_probes(
            data_dir,
            terms_db,
            knowledge_db,
            historical,
            args.probe_data_commit,
            [key.strip() for key in args.probe_keys.split(",") if key.strip()],
            fetch_probe=args.fetch_probe,
        )

    from wuwaterm.native_kernel import native_kernel_available

    report = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_seconds": round(time.time() - started, 3),
        "source_commit": str(_run_git(ROOT, ["rev-parse", "HEAD"]).strip()),
        "historical_core_commit": historical.commit,
        "probe_data_commit": None if args.skip_probes else args.probe_data_commit,
        "runtime": {"native_kernel_available": native_kernel_available()},
        "isolation": isolation.receipt,
        "isolation_after_build": isolation_after,
        "verification": verification,
        "probes": probes,
        "probe_index_control": probe_index_control,
        "probe_contract": {
            "ran": not args.skip_probes,
            "source_side_only": True,
            "answer_read_after_plan": True,
            "translation_cache_constructed": False,
            "document_anchor_supplied": False,
            "model_called": False,
        },
        "limits": (
            "Reference agreement only: no model was called, the later answer "
            "was read after every plan was frozen, and the summary makes no "
            "translation-quality claim. Only anchored later-version names are "
            "classified; unanchored new names are not claimed."
        ),
    }
    report_path = work_dir / "historical-replay.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    print("historical replay verification")
    terms = verification["terms"]
    knowledge = verification["knowledge"]
    print(
        f"  terms.db:      schema {terms['schema_version']}, "
        f"{terms['term_count']} terms, revision {terms['terms_db_revision'][:12]}"
    )
    print(
        f"  knowledge.db:  builder {knowledge['kb_builder_version']}, "
        f"{knowledge['entities']} entities, {knowledge['aliases']} aliases"
    )
    print(f"  pairing:       {verification['pairing']}")
    for result in probes:
        _print_probe(result)
    print(f"report: {report_path}")
    print(
        "This measures reference agreement and dictionary coverage, not "
        "translation quality."
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ReplayError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2)

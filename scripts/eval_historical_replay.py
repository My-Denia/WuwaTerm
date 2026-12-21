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
import tempfile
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
DEFAULT_OLD_CONTROL_KEYS = ("POI_JINKU_14_4", "POI_JINKU_28_16")
DEFAULT_OLD_CONTROL_PIN = "9218d612ad815e398e064e577e42aaf878899968"
MULTITEXT_PATH = "Textmaps/{lang}/multi_text/MultiText.json"
PROBE_LANG = "zh-Hans"
MAX_REPORT_DETAILS = 50
# The numeric id an answer anchor refers to is the one in an official
# ``Term<n>_Title`` key; numeric ids on other rows (speakers, items) are not
# term ids and must never resolve an anchor.
TERM_TITLE_RE = re.compile(r"^Term(\d+)_Title$")
# Official bilingual name rows used as the independent later-version name table.
NAME_KEY_RE = re.compile(r"^(?:RoleInfo|Speaker|FavorRoleInfo)_\d+_Name$")
NAME_MAX_CHARS = 120
# Character-name tables whose rows are proper names. Speaker rows also carry
# roles, titles and pronouns, so they are reported as unjudged for no-candidate.
VERIFIED_NAME_FAMILIES = frozenset({"RoleInfo", "FavorRoleInfo"})
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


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


@dataclass(frozen=True)
class LaterName:
    """One official later-version bilingual name pair."""

    en: str
    en_surface: str
    zh: str
    key_family: str


def _multitext_names(data_dir: Path, rev: str, lang: str) -> dict[str, str]:
    """Name-key rows only, so the later name table stays small."""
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
        and NAME_KEY_RE.fullmatch(row["Id"])
        and isinstance(row.get("Content"), str)
    }
    del rows, raw
    gc.collect()
    return found


def later_name_table(data_dir: Path, rev: str) -> tuple[LaterName, ...]:
    """Official later-version name pairs, reused from the MultiText name keys.

    This is read only on the scoring side, after every plan is frozen. The pair
    comes from the same TextMap id in both languages, so it is bilingual
    co-occurrence rather than a guess from one side.
    """
    from wuwaterm.builder import _PRONOUN_SPEAKERS, _clean_speaker_text
    from wuwaterm.normalize import normalize_text, strip_markup

    en_rows = _multitext_names(data_dir, rev, "en")
    zh_rows = _multitext_names(data_dir, rev, PROBE_LANG)
    names: dict[tuple[str, str], LaterName] = {}
    for key, en_raw in en_rows.items():
        zh_raw = zh_rows.get(key)
        if not isinstance(zh_raw, str):
            continue
        en_surface = strip_markup(en_raw)
        zh_surface = strip_markup(zh_raw)
        # Same cleaning as the dictionary builder: "(Contacting)" and
        # "（通讯中）" are communication state, not another identity.
        zh_surface, en_surface = _clean_speaker_text(zh_surface, en_surface)
        if not en_surface or not zh_surface or zh_surface in _PRONOUN_SPEAKERS:
            continue
        if len(en_surface) > NAME_MAX_CHARS or len(zh_surface) > NAME_MAX_CHARS:
            continue
        en = normalize_text(en_surface)
        zh = normalize_text(zh_surface)
        if en and zh:
            names[(en, zh)] = LaterName(
                en=en,
                en_surface=en_surface,
                zh=zh,
                key_family=key.split("_", 1)[0],
            )
    return tuple(names[key] for key in sorted(names))


def _position_strength(entries: Sequence[Mapping[str, Any]]) -> str:
    """Strength of one position from the matching ledger entries alone."""
    if not entries:
        return "not_in_ledger"
    strengths = sorted(
        {f"{entry['decision']}:{entry['obligation']}" for entry in entries}
    )
    return strengths[0] if len(strengths) == 1 else "mixed"


def _presented_position_strength(
    entries: Sequence[Mapping[str, Any]], presented: bool
) -> str:
    return _position_strength(entries) if presented else "not_presented"


def _mention_sense(mention: Any) -> Any:
    sense = mention.linked_sense
    if sense is None and mention.candidates:
        sense = mention.candidates[0]
    return sense


def _ledger_entry(mention: Any, sense: Any) -> dict[str, Any]:
    return {
        "decision": mention.decision,
        "obligation": mention.obligation,
        "entity_type": sense.entity_type if sense is not None else None,
        "field_role": sense.field_role if sense is not None else None,
        "official_zh": sense.zh_hans if sense is not None else None,
        "official_en": sense.en if sense is not None else None,
    }


def _kb_entity_ids(plan: Any, built: Any) -> set[str]:
    render = built.domain_knowledge_render or plan.domain_knowledge_render
    ids = {
        str(row.entity_id)
        for row in plan.domain_knowledge_candidates
        if getattr(row, "entity_id", None)
    }
    context = getattr(plan, "context", None)
    if context is not None:
        for row in getattr(context, "domain_knowledge_candidates", ()) or ():
            entity_id = getattr(row, "entity_id", None)
            if entity_id:
                ids.add(str(entity_id))
    if render is not None:
        ids.update(str(row.entity_id) for row in render.selected_candidates)
        ids.update(str(fact.entity_id) for fact in render.background_facts)
    ids.discard("")
    return ids


def _reference_ledger_entries(
    reference: Mapping[str, Any],
    span: tuple[int, int] | None,
    mentions: Sequence[Any],
    kb_entity_ids: set[str],
    *,
    presented: bool,
) -> list[dict[str, Any]]:
    """Match one reference position by true channel, canonical pair and span.

    Archive background facts and soft KB candidates can share the same span,
    surface and official pair (for example Zani). They are different ledger
    channels: only the dictionary-reference mention at this position and
    canonical pair contributes its obligation to the reference row.
    """
    if not presented or span is None:
        return []
    from wuwaterm.translation_plan import _field_role_for_category

    category = str(reference.get("category") or "")
    expected_type = category or "term"
    expected_role = _field_role_for_category(category)
    zh = str(reference.get("zh") or "")
    en = str(reference.get("en") or "")
    entries: list[dict[str, Any]] = []
    for mention in mentions:
        if tuple(mention.span) != tuple(span):
            continue
        if mention.semantic_note is not None:
            continue
        sense = _mention_sense(mention)
        if sense is None:
            continue
        if sense.entity_type == "locked_term":
            continue
        if str(sense.entity_id) in kb_entity_ids:
            continue
        if (sense.zh_hans, sense.en) != (zh, en):
            continue
        if sense.entity_type != expected_type or sense.field_role != expected_role:
            continue
        if mention.decided_by not in ("exact_official", "position_evidence"):
            continue
        if mention.decision == "ambiguous" and mention.decided_by != "position_evidence":
            continue
        entries.append(_ledger_entry(mention, sense))
    return entries


def _build_lock_rows(
    plan: Any, rendered: Sequence[Any], mentions: Sequence[Any]
) -> list[dict[str, Any]]:
    """Build lock rows from the real locked_term delivery and required ledger position."""
    lock_items = [item for item in rendered if item.kind == "locked_term"]
    used_items: set[int] = set()
    locked_mentions: list[tuple[Any, Any]] = []
    for mention in mentions:
        if mention.semantic_note is not None:
            continue
        sense = _mention_sense(mention)
        if sense is None:
            continue
        if sense.entity_type != "locked_term" or sense.field_role != "glossary_term":
            continue
        if mention.decided_by != "exact_official":
            continue
        locked_mentions.append((mention, sense))
    used_mentions: set[int] = set()
    rows: list[dict[str, Any]] = []
    for _placeholder, zh, en in plan.locks:
        source = en if getattr(plan, "to_chinese", True) else zh
        item_index = next(
            (
                index
                for index, item in enumerate(lock_items)
                if index not in used_items
                and (item.source, item.zh, item.en) == (source, zh, en)
            ),
            None,
        )
        if item_index is None:
            presented = False
            delivery = "missing"
        else:
            used_items.add(item_index)
            presented = True
            delivery = "locked_term"
            source = str(lock_items[item_index].source)
        entries: list[dict[str, Any]] = []
        span: list[int] | None = None
        for index, (mention, sense) in enumerate(locked_mentions):
            if index in used_mentions:
                continue
            if (
                str(mention.surface).casefold(),
                sense.zh_hans,
                sense.en,
            ) != (str(source).casefold(), zh, en):
                continue
            used_mentions.add(index)
            span = list(mention.span)
            if presented:
                entries.append(_ledger_entry(mention, sense))
            break
        rows.append(
            {
                "source": str(source),
                "zh": zh,
                "en": en,
                "category": "locked_term",
                "origin": "lock",
                "reason": "",
                "span": span,
                "model_span": None,
                "presented": presented,
                "delivery": delivery,
                "ledger": entries,
                "position_strength": _presented_position_strength(
                    entries, presented
                ),
            }
        )
    return rows


def freeze_plan(plan: Any) -> dict[str, Any]:
    """Turn one TranslationPlan into plain data, frozen before the answer is read."""
    from wuwaterm.translation_plan import build_translation_prompt

    built = build_translation_prompt(plan)
    rendered = built.rendered_references.items
    ledger = plan.evidence_ledger
    mentions = tuple(ledger.mentions) if ledger is not None else ()
    kb_render = built.domain_knowledge_render or plan.domain_knowledge_render
    kb_entity_ids = _kb_entity_ids(plan, built)

    def _reference_presentation(source: str, zh: str, en: str) -> dict[str, Any]:
        for item in rendered:
            if item.kind == "dictionary_reference" and (
                item.source,
                item.zh,
                item.en,
            ) == (source, zh, en):
                return {"presented": True, "delivery": "dictionary_reference"}
        return {"presented": False, "delivery": "missing"}

    references: list[dict[str, Any]] = []
    for row in plan.references:
        occurrences = row.occurrences or (None,)
        for occurrence in occurrences:
            span = (
                (occurrence.start, occurrence.end)
                if occurrence is not None
                else None
            )
            presentation = _reference_presentation(row.source, row.zh, row.en)
            presented = bool(presentation["presented"])
            entries = _reference_ledger_entries(
                {
                    "category": row.category,
                    "zh": row.zh,
                    "en": row.en,
                },
                span,
                mentions,
                kb_entity_ids,
                presented=presented,
            )
            references.append(
                {
                    "source": row.source,
                    "zh": row.zh,
                    "en": row.en,
                    "category": row.category,
                    "origin": row.origin,
                    "reason": row.reason,
                    "span": list(span) if span is not None else None,
                    "model_span": (
                        [occurrence.model_start, occurrence.model_end]
                        if occurrence is not None
                        else None
                    ),
                    **presentation,
                    "ledger": entries,
                    "position_strength": _presented_position_strength(
                        entries, presented
                    ),
                }
            )
    locks = _build_lock_rows(plan, rendered, mentions)
    return {
        "locks": locks,
        "references": references,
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
        "knowledge_render": {
            "has_block": bool(kb_render is not None and kb_render.block),
            "selected": [
                r.source_surface
                for r in (kb_render.selected_candidates if kb_render else ())
            ],
            "background_facts": [
                {"surface": f.surface, "field_role": f.field_role}
                for f in (kb_render.background_facts if kb_render else ())
            ],
        },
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
    canonical_pairs: frozenset[tuple[str, str]]
    by_term_id: Mapping[str, tuple[tuple[str, str], ...]]
    zh_surfaces: frozenset[str]
    term_id_control: Mapping[str, Any]


def load_dictionary_index(terms_db: Path) -> DictionaryIndex:
    from wuwaterm.db import connect
    from wuwaterm.normalize import normalize_text

    en_to_zh: dict[str, set[str]] = {}
    canonical_pairs: set[tuple[str, str]] = set()
    by_term_id: dict[str, set[tuple[str, str]]] = {}
    other_numeric_ids: dict[str, set[tuple[str, str]]] = {}
    zh_surfaces: set[str] = set()
    with closing(connect(terms_db)) as conn:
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
                canonical_pairs.add((en, zh))
        pair = (str(row["zh"] or ""), str(row["en"] or ""))
        title = TERM_TITLE_RE.fullmatch(str(row["text_key"] or ""))
        if title is not None:
            by_term_id.setdefault(title.group(1), set()).add(pair)
        elif str(row["source_id"] or "").isdigit():
            other_numeric_ids.setdefault(str(row["source_id"]), set()).add(pair)

    collisions = sorted(set(other_numeric_ids) & set(by_term_id))
    control = {
        "term_title_ids": len(by_term_id),
        "other_numeric_ids": len(other_numeric_ids),
        "numeric_collisions": len(collisions),
        "identical_pair_collisions": sum(
            len(other_numeric_ids[term_id] & by_term_id[term_id])
            for term_id in collisions
        ),
        "distinct_pair_collisions": sum(
            len(other_numeric_ids[term_id] - by_term_id[term_id])
            for term_id in collisions
        ),
    }

    return DictionaryIndex(
        en_to_zh={key: tuple(sorted(value)) for key, value in sorted(en_to_zh.items())},
        canonical_pairs=frozenset(canonical_pairs),
        by_term_id={key: tuple(sorted(value)) for key, value in sorted(by_term_id.items())},
        zh_surfaces=frozenset(zh_surfaces),
        term_id_control=control,
    )


def self_check_term_id_index() -> dict[str, Any]:
    """Run the real index loader on a tiny collision fixture.

    Guards the regression this replay hit once: indexing every numeric
    ``source_id`` let an unrelated speaker row resolve an official term id.
    A change that puts non-Term rows back into ``by_term_id`` fails here.
    """
    import sqlite3

    with tempfile.TemporaryDirectory(prefix="wuwaterm-term-id-") as tmp:
        path = Path(tmp) / "terms.db"
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE terms (id INTEGER PRIMARY KEY, text_key TEXT, "
                "source_id TEXT, zh TEXT, en TEXT)"
            )
            conn.executemany(
                "INSERT INTO terms(text_key, source_id, zh, en) VALUES (?, ?, ?, ?)",
                (
                    ("Term850074_Title", "Term850074_Title", "鸣式", "Threnodian"),
                    ("Speaker_850074_Name", "850074", "无关角色", "Unrelated"),
                    ("ItemInfo_41400010_Name", "41400010", "道具", "Item"),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        index = load_dictionary_index(path)
    checks = {
        "term_id_resolves_to_term_row": index.by_term_id.get("850074")
        == (("鸣式", "Threnodian"),),
        "unrelated_numeric_id_absent": "41400010" not in index.by_term_id,
    }
    if not all(checks.values()):
        raise ReplayError(f"term-id index self-check failed: {checks}")
    return {**checks, "fixture_rows": 3}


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


def _bounded_en(text: str, surface: str) -> bool:
    """Word-bounded English mention, so a name inside a longer word is not one."""
    cleaned = surface.strip()
    if not cleaned:
        return False
    return (
        re.search(
            rf"(?<![A-Za-z0-9]){re.escape(cleaned)}(?![A-Za-z0-9])",
            text,
            re.IGNORECASE,
        )
        is not None
    )


def _longest_matches(text: str, surfaces: frozenset[str], max_len: int) -> set[str]:
    """Surfaces present as longest matches, so a name inside a longer name is not."""
    hits: set[str] = set()
    position = 0
    while position < len(text):
        for size in range(min(max_len, len(text) - position), 0, -1):
            surface = text[position : position + size]
            if surface in surfaces:
                hits.add(surface)
                position += size
                break
        else:
            position += 1
    return hits


def classify_plan_reference(
    reference: Mapping[str, Any],
    source_text: str,
    answer_hits: set[str],
    index: DictionaryIndex,
    later_by_en: Mapping[str, Sequence[LaterName]],
) -> dict[str, Any]:
    """Compare one old reference with the independent later name table.

    ``answer_hits`` are longest-name matches in the later answer, never a bare
    substring. The old name counts as correctly supplied only when the later
    table still gives it for the same English key and the answer uses it.
    """
    from wuwaterm.builder import _clean_speaker_text
    from wuwaterm.normalize import normalize_text

    raw_en = str(reference.get("en") or "")
    en = normalize_text(raw_en)
    old_zh = normalize_text(_clean_speaker_text(str(reference.get("zh") or ""), raw_en)[0])
    source_bounded = _bounded_en(source_text, str(reference.get("source") or ""))
    old_targets = _old_targets_for(index, en, raw_en)
    later_targets = sorted({row.zh for row in later_by_en.get(en, ())})
    later_families = sorted({row.key_family for row in later_by_en.get(en, ())})
    later_in_answer = [target for target in later_targets if target in answer_hits]
    old_in_answer = bool(old_zh) and old_zh in answer_hits
    presented = bool(reference.get("presented", True))

    if not source_bounded:
        klass = "undecidable"
    elif not presented:
        klass = "not_presented"
    elif old_in_answer and old_zh in later_targets and later_in_answer == [old_zh]:
        klass = "old_name_correct"
    elif old_in_answer and len(later_in_answer) > 1:
        klass = "undecidable"
    elif [target for target in later_in_answer if target != old_zh]:
        klass = "old_candidate_wrong"
    else:
        klass = "undecidable"
    return {
        **dict(reference),
        "en_key": en,
        "class": klass,
        "source_bounded": source_bounded,
        "old_targets": old_targets,
        "old_pair_canonical": bool(old_zh) and (en, old_zh) in index.canonical_pairs,
        "later_targets": later_targets,
        "later_families": later_families,
        "later_targets_in_answer": later_in_answer,
        "answer_uses_old_target": old_in_answer,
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


def _old_targets_for(index: DictionaryIndex, en_key: str, raw_en: str) -> list[str]:
    """Historical Chinese names whose (English, Chinese) pair is canonical.

    One English surface can own several old translations. They are separate
    pairs, so a hit is only counted for the exact pair the dictionary stores,
    never for every old translation of the same English key.
    """
    from wuwaterm.builder import _clean_speaker_text
    from wuwaterm.normalize import normalize_text

    targets = index.en_to_zh.get(en_key, ())
    cleaned = {
        normalize_text(_clean_speaker_text(target, raw_en)[0])
        for target in targets
    } - {""}
    return sorted(
        target for target in cleaned if (en_key, target) in index.canonical_pairs
    )


def _control_name_surface(surface: str) -> bool:
    """Reject template placeholders and shared ordinary-word stopwords."""
    from wuwaterm.knowledge_probes import _EN_FTS_STOPWORDS
    from wuwaterm.structural_checks import extract_placeholders

    cleaned = surface.strip()
    if not cleaned or extract_placeholders(cleaned):
        return False
    return cleaned.casefold() not in _EN_FTS_STOPWORDS


def _reference_target(row: Mapping[str, Any]) -> str:
    from wuwaterm.builder import _clean_speaker_text
    from wuwaterm.normalize import normalize_text

    raw_en = str(row.get("en") or "")
    return normalize_text(_clean_speaker_text(str(row.get("zh") or ""), raw_en)[0])


def _name_delivery(
    rows: Sequence[Mapping[str, Any]], en_key: str, target: str | None = None
) -> dict[str, Any]:
    """Per-position delivery of one name key (and optionally one old target)."""
    refs = [
        row
        for row in rows
        if row["en_key"] == en_key
        and (target is None or _reference_target(row) == target)
    ]
    positions: list[dict[str, Any]] = []
    for row in refs:
        ledger = row.get("ledger") or ()
        positions.append(
            {
                "span": row.get("span"),
                "presented": bool(row.get("presented")),
                "delivery": row.get("delivery"),
                "position_strength": row.get("position_strength"),
                "decisions": sorted(
                    {entry["decision"] for entry in ledger if entry.get("decision")}
                ),
                "obligations": sorted(
                    {
                        entry["obligation"]
                        for entry in ledger
                        if entry.get("obligation")
                    }
                ),
                "outcome": row.get("class"),
                "english_context": row.get("english_context"),
            }
        )
    return {
        "planned_positions": len(refs),
        "presented_positions": sum(1 for item in positions if item["presented"]),
        "missing_positions": sum(1 for item in positions if not item["presented"]),
        "optional_positions": sum(
            1 for item in positions if "optional" in item["obligations"]
        ),
        "required_positions": sum(
            1 for item in positions if "required" in item["obligations"]
        ),
        "not_in_ledger_positions": sum(
            1 for item in positions if item["position_strength"] == "not_in_ledger"
        ),
        "positions": positions[:MAX_REPORT_DETAILS],
    }


def _old_kb_identity_evidence(
    knowledge_db: Path, en_key: str, old_targets: Sequence[str]
) -> dict[str, Any]:
    """Inventory of old KB rows for a name; it never confirms identity here.

    A same-name entity row or any relation count only says the archive has
    inventory for that spelling. It does not prove this occurrence is that
    person, so the assessment stays ``not_verified_here``.
    """
    from wuwaterm.knowledge_db import connect_knowledge_db_read_only
    from wuwaterm.normalize import normalize_text

    norms = sorted(
        {normalize_text(en_key), *(normalize_text(t) for t in old_targets if t)}
    )
    placeholders = ",".join("?" for _ in norms)
    with closing(connect_knowledge_db_read_only(knowledge_db)) as conn:
        rows = conn.execute(
            f"SELECT entity_id FROM kb_entities "
            f"WHERE en_norm IN ({placeholders}) OR zh_norm IN ({placeholders})",
            (*norms, *norms),
        ).fetchall()
        ids = sorted({str(row[0]) for row in rows})
        relations = 0
        if ids:
            id_placeholders = ",".join("?" for _ in ids)
            relations = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM kb_relations "
                    f"WHERE src_entity_id IN ({id_placeholders}) "
                    f"OR dst_entity_id IN ({id_placeholders})",
                    (*ids, *ids),
                ).fetchone()[0]
            )
    return {
        "entities": len(ids),
        "relations": relations,
        "assessment": "not_verified_here",
        "identity_confirmed": False,
        "note": "inventory counts only; same name or relations do not prove identity",
    }


def _same_name_identities(
    source_text: str,
    index: DictionaryIndex,
    later_by_en: Mapping[str, Sequence[LaterName]],
    answer_hits: set[str],
    rows: Sequence[Mapping[str, Any]],
    knowledge_db: Path,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for en, names in sorted(later_by_en.items()):
        eligible = [row for row in names if _control_name_surface(row.en_surface)]
        if not eligible:
            continue
        old = _old_targets_for(index, en, eligible[0].en_surface)
        later = sorted({row.zh for row in names})
        if (
            not old
            or set(old) == set(later)
            or not any(_bounded_en(source_text, row.en_surface) for row in eligible)
        ):
            continue
        later_in_answer = [target for target in later if target in answer_hits]
        if not any(target not in old for target in later_in_answer):
            continue
        evidence = _old_kb_identity_evidence(knowledge_db, en, old)
        found.append(
            {
                "name_key": en,
                "old_targets": old,
                "later_targets": later,
                "later_in_answer": later_in_answer,
                "answer_uses_old_target": any(
                    target in answer_hits for target in old
                ),
                **_name_delivery(rows, en),
                "old_kb_inventory": evidence,
                "identity_assessment": evidence["assessment"],
            }
        )
    return found


def _old_control_names(
    key: str,
    source_text: str,
    index: DictionaryIndex,
    name_table: Sequence[LaterName],
    answer_hits: set[str],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Per-person, per-target status for a historical positive control.

    There is no aggregate success flag: a hit for one character must not make
    another character (for example Lily) look verified. Each canonical old
    target reports presentation, optionality and whether it is still
    undetermined on its own row.
    """
    by_en: dict[str, list[LaterName]] = {}
    for row in name_table:
        by_en.setdefault(row.en, []).append(row)
    names: list[dict[str, Any]] = []
    for en, later_names in sorted(by_en.items()):
        eligible = [row for row in later_names if _control_name_surface(row.en_surface)]
        surface = next(
            (
                row.en_surface
                for row in eligible
                if _bounded_en(source_text, row.en_surface)
            ),
            None,
        )
        if surface is None:
            continue
        later_targets = sorted({row.zh for row in later_names})
        verified_family = bool(
            {row.key_family for row in later_names} & VERIFIED_NAME_FAMILIES
        )
        targets = []
        for target in _old_targets_for(index, en, surface):
            in_answer = target in answer_hits
            if not verified_family and not in_answer:
                continue
            delivery = _name_delivery(rows, en, target)
            targets.append(
                {
                    "target": target,
                    "canonical_pair": (en, target) in index.canonical_pairs,
                    "is_later_target": target in later_targets,
                    "in_answer": in_answer,
                    "presented": delivery["presented_positions"] > 0,
                    "optional": delivery["optional_positions"] > 0,
                    "required": delivery["required_positions"] > 0,
                    "undetermined": (
                        delivery["presented_positions"] == 0
                        and delivery["optional_positions"] == 0
                    ),
                    "delivery": delivery,
                }
            )
        if not targets:
            continue
        names.append(
            {
                "name_key": en,
                "en_surface": surface,
                "later_targets": later_targets,
                "targets": targets,
            }
        )
    if not names:
        raise ReplayError(f"old control {key} has no bounded character name")
    return {
        "verified": None,
        "note": "per-name status only; no aggregate success",
        "names": names[:MAX_REPORT_DETAILS],
    }


def _merge_scored_rows(
    reference_rows: Sequence[Mapping[str, Any]],
    lock_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Merge lock and reference rows by exact occurrence without duplicates."""
    rows: list[dict[str, Any]] = []
    by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in (*reference_rows, *lock_rows):
        mutable = dict(row)
        span = mutable.get("span")
        key = (
            mutable.get("source"),
            mutable.get("zh"),
            mutable.get("en"),
            tuple(span) if span is not None else None,
        )
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = mutable
            rows.append(mutable)
            continue
        if mutable.get("presented") and not existing.get("presented"):
            existing["presented"] = True
            existing["delivery"] = mutable.get("delivery")
        elif mutable.get("delivery") == "locked_term" and existing.get("presented"):
            existing["delivery"] = "locked_term"
        ledger = list(existing.get("ledger") or ())
        for entry in mutable.get("ledger") or ():
            if entry not in ledger:
                ledger.append(entry)
        existing["ledger"] = ledger
        existing["position_strength"] = _presented_position_strength(
            ledger, bool(existing.get("presented"))
        )
    return rows


def _freeze_local_context(
    sources: Mapping[str, str],
    frozen: Mapping[str, dict[str, Any]],
    historical_rows: Sequence[Mapping[str, Any]],
) -> None:
    """Count independent English contexts, never infer identity from their absence."""
    from collections import Counter

    surfaces = {
        row["source"]
        for plan in frozen.values()
        for row in (*plan["references"], *plan["locks"])
        if row["source"][:1].isupper()
    }
    if not surfaces:
        return
    pattern = re.compile(
        r"(?<![A-Za-z0-9])(?:"
        + "|".join(map(re.escape, sorted(surfaces, key=len, reverse=True)))
        + r")(?![A-Za-z0-9])"
    )

    def contexts(text: str) -> dict[tuple[int, int], set[tuple[str, str, str]]]:
        matches = list(pattern.finditer(text))
        result = {}
        for match in matches:
            name = match.group()
            cues = {(name, "surface", "")}
            prefix = re.search(r"\b([A-Z][a-z]+\.?)\s+$", text[:match.start()])
            if prefix and prefix[1] != name:
                cues.add((name, "prefix", prefix[1]))
            for other in matches:
                gap = max(other.start() - match.end(), match.start() - other.end())
                if other.group() != name and gap <= 100:
                    cues.add((name, "neighbor", other.group()))
            result[match.span()] = cues
        return result

    def fingerprint(text: str) -> str:
        return " ".join(text.casefold().split())

    seen = {fingerprint(text) for text in sources.values()}
    counts: Counter[tuple[str, str, str]] = Counter()
    for row in historical_rows:
        text = row.get("Content")
        if row.get("Id") in sources or not isinstance(text, str) or not pattern.search(text):
            continue
        signature = fingerprint(text)
        if signature in seen:
            continue
        seen.add(signature)
        counts.update({cue for cues in contexts(text).values() for cue in cues})

    for key, plan in frozen.items():
        local = contexts(sources[key])
        for row in (*plan["references"], *plan["locks"]):
            cues = local.get(tuple(row["span"] or ()), set())
            if (row["source"], "surface", "") not in cues:
                continue
            row["english_context"] = {
                "surface_docs": counts[row["source"], "surface", ""],
                "has_prefix": any(c[1] == "prefix" for c in cues),
                "prefix_docs": sum(counts[c] for c in cues if c[1] == "prefix"),
                "neighbor_docs": {
                    c[2]: counts[c] for c in sorted(cues) if c[1] == "neighbor"
                },
                "identity": "undecidable",
            }


def self_check_scoring_controls() -> dict[str, Any]:
    """Synthetic micro counterexamples for channel, target and lock scoring."""
    from types import SimpleNamespace

    def sense(entity_id: str, entity_type: str, field_role: str, zh: str, en: str) -> Any:
        return SimpleNamespace(
            entity_id=entity_id,
            entity_type=entity_type,
            field_role=field_role,
            zh_hans=zh,
            en=en,
        )

    def mention(
        span: tuple[int, int],
        sense_obj: Any,
        *,
        decision: str = "linked",
        obligation: str = "preferred",
        decided_by: str = "exact_official",
        semantic_note: str | None = None,
        surface: str = "",
    ) -> Any:
        return SimpleNamespace(
            span=span,
            linked_sense=sense_obj if decision == "linked" else None,
            candidates=(sense_obj,),
            decision=decision,
            obligation=obligation,
            decided_by=decided_by,
            semantic_note=semantic_note,
            surface=surface,
        )

    zani_ref = sense("dictionary:resonator:Zani", "resonator", "resonator", "赞妮", "Zani")
    zani_archive = sense("resonator:1507", "resonator", "resonator", "赞妮", "Zani")
    zani_kb = sense("resonator:1508", "resonator", "resonator", "赞妮", "Zani")
    zani_lock = sense("locked_term:0:Zani", "locked_term", "glossary_term", "赞妮", "Zani")
    mixed_mentions = [
        mention((114, 118), zani_ref, obligation="preferred", surface="Zani"),
        mention(
            (114, 118),
            zani_archive,
            obligation="optional",
            semantic_note="archive fact",
            surface="Zani",
        ),
        mention((114, 118), zani_kb, obligation="optional", surface="Zani"),
        mention((114, 118), zani_lock, obligation="required", surface="Zani"),
    ]
    reference = {"category": "resonator", "zh": "赞妮", "en": "Zani"}
    entries = _reference_ledger_entries(
        reference,
        (114, 118),
        mixed_mentions,
        {"resonator:1507", "resonator:1508"},
        presented=True,
    )
    checks: dict[str, bool] = {
        "reference_channel_excludes_archive_kb_lock": (
            [entry["obligation"] for entry in entries] == ["preferred"]
            and _presented_position_strength(entries, True) == "linked:preferred"
        ),
        "unpresented_reference_has_no_obligation": (
            _reference_ledger_entries(
                reference,
                (114, 118),
                mixed_mentions,
                set(),
                presented=False,
            )
            == []
            and _presented_position_strength([], False) == "not_presented"
        ),
    }

    lock_plan = SimpleNamespace(
        locks=(("__WUWA_TERM_x__", "赞妮", "Zani"),), to_chinese=True
    )
    rendered_lock = SimpleNamespace(kind="locked_term", source="Zani", zh="赞妮", en="Zani")
    lock_ref = mention(
        (114, 118), zani_lock, obligation="required", surface="Zani"
    )
    lock_rows = _build_lock_rows(lock_plan, [rendered_lock], [lock_ref])
    missing_lock_rows = _build_lock_rows(lock_plan, [], [lock_ref])
    optional_lock = mention(
        (114, 118), zani_lock, obligation="optional", surface="Zani"
    )
    optional_lock_rows = _build_lock_rows(lock_plan, [rendered_lock], [optional_lock])
    checks["lock_needs_rendered_item_and_required_position"] = (
        len(lock_rows) == 1
        and lock_rows[0]["presented"] is True
        and lock_rows[0]["delivery"] == "locked_term"
        and lock_rows[0]["position_strength"] == "linked:required"
        and lock_rows[0]["ledger"][0]["obligation"] == "required"
    )
    checks["unpresented_lock_has_no_obligation"] = (
        len(missing_lock_rows) == 1
        and missing_lock_rows[0]["presented"] is False
        and missing_lock_rows[0]["delivery"] == "missing"
        and missing_lock_rows[0]["ledger"] == []
        and missing_lock_rows[0]["position_strength"] == "not_presented"
    )
    checks["lock_position_not_hardcoded_required"] = (
        len(optional_lock_rows) == 1
        and optional_lock_rows[0]["position_strength"] == "linked:optional"
    )
    reference_row = {
        "source": "Zani",
        "zh": "赞妮",
        "en": "Zani",
        "span": [114, 118],
        "presented": True,
        "delivery": "dictionary_reference",
        "ledger": entries,
        "position_strength": "linked:preferred",
        "en_key": "zani",
        "class": "old_name_correct",
    }
    merged = _merge_scored_rows([reference_row], lock_rows)
    checks["lock_reference_merge_no_duplicate_or_swallow"] = (
        len(merged) == 1
        and merged[0]["presented"] is True
        and len(merged[0]["ledger"]) == 2
        and len(_merge_scored_rows([], lock_rows)) == 1
    )

    index = DictionaryIndex(
        en_to_zh={
            "hero": ("甲", "乙"),
            "lily": ("丽维",),
            "speakeronly": ("某",),
            "do": ("小哆",),
            "will": ("韦尔",),
            "{playername}": ("{playername}",),
        },
        canonical_pairs=frozenset(
            {
                ("hero", "甲"),
                ("hero", "乙"),
                ("lily", "丽维"),
                ("speakeronly", "某"),
                ("do", "小哆"),
                ("will", "韦尔"),
                ("{playername}", "{playername}"),
            }
        ),
        by_term_id={},
        zh_surfaces=frozenset(),
        term_id_control={},
    )
    control_names = (
        LaterName("hero", "Hero", "甲", "RoleInfo"),
        LaterName("hero", "Hero", "乙", "RoleInfo"),
        LaterName("lily", "Lily", "丽维", "Speaker"),
        LaterName("speakeronly", "SpeakerOnly", "某", "Speaker"),
        LaterName("do", "Do", "小哆", "Speaker"),
        LaterName("will", "Will", "韦尔", "Speaker"),
        LaterName("{playername}", "{PlayerName}", "{playername}", "Speaker"),
    )
    control_source = "Hero Do Will {PlayerName} Lily SpeakerOnly"
    control_rows = [
        {
            "en_key": "hero",
            "zh": "甲",
            "en": "Hero",
            "source": "Hero",
            "span": [0, 4],
            "presented": True,
            "delivery": "dictionary_reference",
            "position_strength": "linked:preferred",
            "ledger": [{"decision": "linked", "obligation": "preferred"}],
            "class": "old_name_correct",
        },
        {
            "en_key": "lily",
            "zh": "丽维",
            "en": "Lily",
            "source": "Lily",
            "span": [27, 31],
            "presented": True,
            "delivery": "dictionary_reference",
            "position_strength": "linked:preferred",
            "ledger": [{"decision": "linked", "obligation": "preferred"}],
            "class": "old_name_correct",
        },
    ]
    control = _old_control_names(
        "synthetic", control_source, index, control_names, {"甲", "丽维"}, control_rows
    )
    by_name = {item["name_key"]: item for item in control["names"]}
    hero_targets = {
        item["target"]: item for item in by_name.get("hero", {}).get("targets", [])
    }
    checks["old_control_per_target_delivery"] = (
        hero_targets.get("甲", {}).get("presented") is True
        and hero_targets.get("乙", {}).get("presented") is False
        and hero_targets.get("乙", {}).get("in_answer") is False
    )
    checks["old_control_filters_placeholders_stopwords_and_unproven_speaker"] = (
        set(by_name) == {"hero", "lily"}
    )
    sample = "Ms. Hero near City" + " " * 101 + "Hero"
    refs: list[dict[str, Any]] = [
        {"source": m.group(), "span": list(m.span())}
        for m in re.finditer("Hero|City", sample)
    ]
    _freeze_local_context(
        {"key": sample},
        {"key": {"references": refs, "locks": []}},
        [
            {"Id": "key", "Content": "Ms. Hero in City"},
            {"Content": sample},
            {"Content": "Ms. Hero visits City"},
            {"Content": "Ms. Hero  visits City"},
            {"Content": "Ms. Heroes visit City"},
        ],
    )
    first, last = refs[0]["english_context"], refs[-1]["english_context"]
    checks["independent_local_context"] = (
        first["surface_docs"] == first["prefix_docs"] == 1
        and first["neighbor_docs"] == {"City": 1}
        and last["prefix_docs"] == 0
        and not last["neighbor_docs"]
        and last["identity"] == "undecidable"
    )
    if not all(checks.values()):
        raise ReplayError(f"scoring control self-check failed: {checks}")
    return checks


def score_probe(
    key: str,
    frozen: Mapping[str, Any],
    answer: str,
    index: DictionaryIndex,
    later_names: Sequence[LaterName],
    *,
    source_text: str,
    knowledge_db: Path,
    old_control: bool = False,
) -> dict[str, Any]:
    from wuwaterm.knowledge_builder import extract_te_anchors
    from wuwaterm.normalize import normalize_text, strip_markup

    answer_norm = normalize_text(strip_markup(answer))
    later_by_en: dict[str, list[LaterName]] = {}
    for row in later_names:
        later_by_en.setdefault(row.en, []).append(row)
    zh_names = frozenset(row.zh for row in later_names)
    max_len = max((len(name) for name in zh_names), default=1)
    answer_hits = _longest_matches(answer_norm, zh_names, max_len)

    anchor_rows = [
        classify_answer_anchor(term_id, surface, index)
        for term_id, surface in extract_te_anchors(answer)
    ]
    reference_rows = [
        classify_plan_reference(reference, source_text, answer_hits, index, later_by_en)
        for reference in frozen["references"]
    ]
    lock_rows = [
        classify_plan_reference(
            {
                "source": str(lock.get("source") or ""),
                "zh": str(lock.get("zh") or ""),
                "en": str(lock.get("en") or ""),
                "category": str(lock.get("category") or "locked_term"),
                "origin": str(lock.get("origin") or "lock"),
                "reason": str(lock.get("reason") or ""),
                "english_context": lock.get("english_context"),
                "span": lock.get("span"),
                "model_span": lock.get("model_span"),
                "presented": bool(lock.get("presented")),
                "delivery": str(lock.get("delivery") or "missing"),
                "ledger": list(lock.get("ledger") or ()),
                "position_strength": str(
                    lock.get("position_strength") or "not_in_ledger"
                ),
            },
            source_text,
            answer_hits,
            index,
            later_by_en,
        )
        for lock in frozen["locks"]
    ]
    delivery_rows = _merge_scored_rows(reference_rows, lock_rows)
    referenced_en = {
        str(row["en_key"]) for row in delivery_rows if row.get("presented")
    }
    no_candidate_rows: list[dict[str, str]] = []
    seen_no_candidate: set[tuple[str, str]] = set()
    unjudged_name_mentions = 0
    for en, rows in sorted(later_by_en.items()):
        if en in referenced_en:
            continue
        for name_row in rows:
            if (
                name_row.zh not in answer_hits
                or not _bounded_en(source_text, name_row.en_surface)
            ):
                continue
            # Speaker rows carry roles, titles and pronouns (Doctor, Girl, It,
            # Students). Only character-name tables count as verified proper
            # names for a no-candidate claim; the rest is reported unjudged.
            if name_row.key_family not in VERIFIED_NAME_FAMILIES:
                unjudged_name_mentions += 1
                continue
            if (en, name_row.zh) in seen_no_candidate:
                continue
            seen_no_candidate.add((en, name_row.zh))
            no_candidate_rows.append({"name_key": en, "later_zh": name_row.zh})

    outcomes = {
        "old_name_correct": 0,
        "old_candidate_wrong": 0,
        "no_candidate": len(no_candidate_rows),
        "not_presented": 0,
        "undecidable": 0,
    }
    for outcome_row in delivery_rows:
        outcome_class = str(outcome_row["class"])
        outcomes[outcome_class] = outcomes.get(outcome_class, 0) + 1

    same_name_rows = _same_name_identities(
        source_text, index, later_by_en, answer_hits, delivery_rows, knowledge_db
    )
    positive_control = (
        _old_control_names(
            key, source_text, index, later_names, answer_hits, delivery_rows
        )
        if old_control
        else None
    )

    kb_types: dict[str, int] = {}
    for candidate in frozen["knowledge_candidates"]:
        entity_type = str(candidate["entity_type"])
        kb_types[entity_type] = kb_types.get(entity_type, 0) + 1
    kb_render = frozen.get("knowledge_render") or {}
    presentation = {
        "planned_positions": len(delivery_rows),
        "presented_positions": sum(
            1 for row in delivery_rows if row.get("presented")
        ),
        "missing_positions": sum(
            1 for row in delivery_rows if not row.get("presented")
        ),
        "deliveries": _count(delivery_rows, "delivery"),
        "position_strengths": _count(delivery_rows, "position_strength"),
        "not_in_ledger_positions": sum(
            1
            for row in delivery_rows
            if row.get("position_strength") == "not_in_ledger"
        ),
        "not_presented_positions": sum(
            1
            for row in delivery_rows
            if row.get("position_strength") == "not_presented"
        ),
    }

    return {
        "probe_key": key,
        "source_chars": len(source_text),
        "answer_chars": len(answer),
        "plan": {
            "locks": len(frozen["locks"]),
            "references": len(frozen["references"]),
            "knowledge_candidates": len(frozen["knowledge_candidates"]),
            "knowledge_candidate_types": dict(sorted(kb_types.items())),
            "knowledge_candidates_rendered": len(kb_render.get("selected") or ()),
            "kb_background_facts": len(kb_render.get("background_facts") or ()),
            "ambiguous_mentions": frozen["ambiguous_mentions"],
            "parallel_examples": frozen["parallel_examples"],
            "knowledge_revision": frozen["knowledge_revision"],
            "context_supplied": frozen["context_supplied"],
        },
        "presentation": presentation,
        "knowledge_render": {
            "has_block": bool(kb_render.get("has_block")),
            "channels": {
                "soft_candidate": len(kb_render.get("selected") or ()),
                "archive_background": len(kb_render.get("background_facts") or ()),
            },
            "selected": _bounded(kb_render.get("selected") or ()),
            "background_facts": _bounded(kb_render.get("background_facts") or ()),
        },
        "reference_outcomes": outcomes,
        "unjudged_name_mentions": unjudged_name_mentions,
        "same_name_identities": _bounded(same_name_rows),
        "positive_control": positive_control,
        "answer_anchor_classes": _count(anchor_rows, "class"),
        "details": {
            "plan_references": _bounded(delivery_rows),
            "answer_anchors": _bounded(anchor_rows),
            "no_candidate_names": _bounded(no_candidate_rows),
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


def _print_probe(result: Mapping[str, Any], *, kind: str = "probe") -> None:
    key = result["probe_key"]
    if result.get("deterministic_answer"):
        print(f"{kind} {key}: exact historical answer; no plan was built")
        return
    print(f"{kind} {key} (answer {result['answer_chars']} chars)")
    print(f"  plan: {result['plan']}")
    print(f"  presentation: {result.get('presentation')}")
    print(f"  KB render: {result.get('knowledge_render')}")
    print(f"  reference outcomes: {result['reference_outcomes']}")
    print(f"  answer anchors:    {result['answer_anchor_classes']}")
    details = result.get("details", {})
    for row in details.get("plan_references", {}).get("items", []):
        if row.get("english_context"):
            print(
                f"  {row['en_key']} {row['span']} global_presented={row['presented']} "
                f"ledger={row['position_strength']} answer_document={row['class']} "
                f"context={row['english_context']}"
            )
    old_names = [
        item
        for item in details.get("plan_references", {}).get("items", [])
        if item.get("class") in {"old_name_correct", "not_presented"}
    ]
    if old_names:
        print(f"  old names: {old_names}")
    print(f"  no candidate names: {details.get('no_candidate_names')}")
    print(f"  same-name identities: {result.get('same_name_identities')}")
    if result.get("positive_control"):
        print(f"  positive control: {result['positive_control']}")


def _run_probes(
    data_dir: Path,
    terms_db: Path,
    knowledge_db: Path,
    historical: CoreInputs,
    probe_commit: str,
    probe_keys: Sequence[str],
    *,
    fetch_probe: bool,
    old_control_keys: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    wanted = list(dict.fromkeys(probe_keys))
    old_wanted = list(dict.fromkeys(old_control_keys))
    if not wanted and not old_wanted:
        return [], [], {}
    if wanted:
        ensure_commit(data_dir, probe_commit, fetch=fetch_probe)
        # One-way guard: new probes must not exist at the historical pin.
        historical_present = sorted(
            set(multitext_texts(data_dir, historical.pinned_commit, "en", wanted))
            | set(multitext_texts(data_dir, historical.pinned_commit, PROBE_LANG, wanted))
        )
        if historical_present:
            raise ReplayError(
                f"probe keys already exist at the historical pin: {historical_present}"
            )

    # Read only sources, freeze every plan, then read answers on the scoring side.
    sources: dict[str, str] = {}
    sections = (
        (wanted, probe_commit, "probe"),
        (old_wanted, historical.pinned_commit, "old control"),
    )
    for keys, rev, label in sections:
        if not keys:
            continue
        texts = multitext_texts(data_dir, rev, "en", keys)
        missing = [key for key in keys if key not in texts]
        if missing:
            raise ReplayError(f"{label} keys missing from {rev[:12]} en: {missing}")
        sources.update(texts)

    from wuwaterm.application import build_translator

    print(
        f"planning {len(wanted)} probe(s) and {len(old_wanted)} "
        "historical-pin control(s) with the replayed dictionary"
    )
    translator = build_translator(
        terms_db, knowledge_db_path=knowledge_db, parallel_examples_enabled=False
    )
    frozen: dict[str, dict[str, Any]] = {}
    exact_answers: dict[str, str] = {}
    source_hashes: dict[str, str] = {}
    try:
        for key in (*wanted, *old_wanted):
            source_hashes[key] = hashlib.sha256(sources[key].encode("utf-8")).hexdigest()
            exact, plan = translator.plan_translation(sources[key], to_chinese=True)
            if plan is None:
                if exact is not None:
                    exact_answers[key] = exact
                continue
            frozen[key] = freeze_plan(plan)
    finally:
        try:
            asyncio.run(translator.aclose())
        finally:
            translator.service.close()

    if frozen:
        _freeze_local_context(
            sources,
            frozen,
            json.loads(
                _git_show(data_dir, historical.pinned_commit, MULTITEXT_PATH.format(lang="en"))
            ),
        )
    index = load_dictionary_index(terms_db)

    def _score_section(keys: Sequence[str], rev: str, old_control: bool) -> list[dict[str, Any]]:
        if not keys:
            return []
        answers = multitext_texts(data_dir, rev, PROBE_LANG, keys)
        names = later_name_table(data_dir, rev)
        out: list[dict[str, Any]] = []
        for key in keys:
            if key not in frozen:
                if old_control:
                    raise ReplayError(f"old control {key} was answered deterministically")
                out.append(
                    {
                        "probe_key": key,
                        "source_sha256": source_hashes.get(key),
                        "deterministic_answer": key in exact_answers,
                        "plan": {},
                        "presentation": {},
                        "knowledge_render": {},
                        "reference_outcomes": {},
                        "same_name_identities": {},
                        "positive_control": None,
                        "answer_anchor_classes": {},
                        "details": {},
                    }
                )
                continue
            answer = answers.get(key)
            if answer is None:
                raise ReplayError(f"{key} has no {PROBE_LANG} answer")
            result = score_probe(
                key,
                frozen[key],
                answer,
                index,
                names,
                source_text=sources[key],
                knowledge_db=knowledge_db,
                old_control=old_control,
            )
            result["source_sha256"] = source_hashes[key]
            result["deterministic_answer"] = False
            out.append(result)
        return out

    results = _score_section(wanted, probe_commit, False)
    old_results = _score_section(old_wanted, historical.pinned_commit, True)
    return results, old_results, dict(index.term_id_control)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    started = time.time()
    probe_keys = (
        []
        if args.skip_probes
        else [key.strip() for key in args.probe_keys.split(",") if key.strip()]
    )
    checks = [("--historical-core-commit", args.historical_core_commit)]
    if probe_keys:
        checks.append(("--probe-data-commit", args.probe_data_commit))
    for label, value in checks:
        if not COMMIT_RE.fullmatch(value):
            raise ReplayError(
                f"{label} must be a full 40-character lowercase commit SHA, "
                f"got {value!r}"
            )

    historical = load_core_inputs(args.historical_core_commit)
    current = load_core_inputs("HEAD")
    isolation = install_isolation(historical, current)
    term_id_self_check = self_check_term_id_index()
    scoring_self_check = self_check_scoring_controls()
    _print_isolation(isolation.receipt)
    print(f"term-id index self-check: {term_id_self_check}")
    print(f"scoring control self-check: {scoring_self_check}")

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
    old_controls: list[dict[str, Any]] = []
    probe_index_control: dict[str, Any] = {}
    old_control_keys = (
        list(DEFAULT_OLD_CONTROL_KEYS)
        if not args.skip_probes
        and historical.pinned_commit == DEFAULT_OLD_CONTROL_PIN
        else []
    )
    if probe_keys or old_control_keys:
        probes, old_controls, probe_index_control = _run_probes(
            data_dir,
            terms_db,
            knowledge_db,
            historical,
            args.probe_data_commit,
            probe_keys,
            fetch_probe=args.fetch_probe,
            old_control_keys=old_control_keys,
        )

    from wuwaterm.native_kernel import native_kernel_available

    report = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_seconds": round(time.time() - started, 3),
        "source_commit": str(_run_git(ROOT, ["rev-parse", "HEAD"]).strip()),
        "historical_core_commit": historical.commit,
        "probe_data_commit": (
            None if args.skip_probes or not probe_keys else args.probe_data_commit
        ),
        "runtime": {"native_kernel_available": native_kernel_available()},
        "isolation": isolation.receipt,
        "isolation_after_build": isolation_after,
        "term_id_self_check": term_id_self_check,
        "scoring_self_check": scoring_self_check,
        "verification": verification,
        "probes": probes,
        "old_controls": old_controls,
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
            "Reference agreement, actual prompt presentation and dictionary/"
            "KB coverage only: no model was called, answers and name tables "
            "were read after every plan was frozen, and the summary makes no "
            "translation-quality claim. Old KB entity and relation counts are "
            "inventory only and never confirm identity; unanchored new names "
            "are not claimed."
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
    for result in old_controls:
        _print_probe(result, kind="old control")
    print(f"report: {report_path}")
    print(
        "This measures reference agreement, prompt presentation and "
        "dictionary/KB coverage, not translation quality."
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ReplayError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2)

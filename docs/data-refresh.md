# Data Refresh

## Data Source

Primary source:

- `https://github.com/Arikatsu/WutheringWaves_Data`
- pinned commit: `fb2fb23e26d5b6ccbae1c5a871e5262ce4704344`
- pinned version: `GameVer 4.0.0 | ResVer 4.0.8 | Changelist 9981458`

Both source profiles, with their pinned commits, are defined in
`src/wuwaterm/constants.py`.

Fallback mirror to try manually if the primary source is unavailable:

- `https://github.com/Dimbreath/WutheringData` is frozen at 3.1.0
  (`e9234ffe094b2d944d16b222d31102e8ab32d954`, 2026-03-13) and is kept only
  as a legacy fallback. It has no machine-readable version file, so metadata
  records those version fields as `unavailable`; its remote, exact HEAD, and
  clean Git checkout are still measured and required. Arbitrary copied
  `ConfigDB` directories are rejected rather than stamped from constants.

The active Arikatsu source profile uses sparse checkout for only:

- `BinData`
- `README.md` (required checkout-version provenance)
- `Textmaps`

Managed HTTP installs fetch the files listed in `ARIKATSU_REQUIRED_SOURCE_FILES`.
These include the `multi_text_1sthalf` and `multi_text_2ndhalf` `MultiText.json`
files that supply text for main-table entries with `RedirectDbIndex=1` and `2`,
`BinData/flowState/flowstate.json` for dialogue positions and branches, and the
knowledge archive tables in `KNOWLEDGE_ARCHIVE_TABLE_PATHS`. Run a data update
after upgrading an older installation. Even at the same pinned commit, when a
cached source lacks newly required files, the updater reuses verified cached
files and fetches only the missing files before rebuilding the databases.

WuwaTerm builds `terms.db` and `knowledge.db` locally. The knowledge database
includes the parallel Chinese and English corpus only when built with
`--with-corpus`. The source TextMaps and both
generated databases stay local and are excluded from Git and release packages.
WuwaTerm does **not** redistribute Wuthering Waves game data. All
Wuthering Waves game data and in-game terminology are © Kuro Games. The
project's MIT license covers its source code only, not the upstream game data or
in-game terminology.

## Local Development

WSL/Linux is the primary development environment. Keep the checkout on the WSL
filesystem (for example under `~/projects/...`) so file watching,
permissions, line endings, and virtualenv scripts behave like Linux.

```bash
test -x .venv/bin/python || uv venv .venv
uv sync --locked --extra api --extra dev
```

Use `uv venv --clear .venv` only when intentionally rebuilding the local
virtualenv from scratch.

If the WSL image has `python3-venv` and pip installed, the standard-library
path also works:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -e ".[api,dev]"
```

Docker data refresh uses the build image, not the production runtime image:

```bash
docker compose -f deploy/docker-compose.yml run --rm wuwaterm-builder refresh-data
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder build-db --atomic
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder verify-db
```

## Build Dictionary

```bash
.venv/bin/python -m wuwaterm.cli refresh-data --dest data/wutheringdata --profile arikatsu
.venv/bin/python -m wuwaterm.cli build-db --data-dir data/wutheringdata --db data/terms.candidate.db --profile arikatsu --atomic
.venv/bin/python scripts/verify_db.py data/terms.candidate.db --profile arikatsu --require-free-text-exclusions --require-free-text-zh-exclusions --require-localized-terms
```

The refresh and build fail closed unless the checkout's `origin`, full HEAD,
clean tracked state, and all three version fields in the root README match the
active source profile. The builder writes those observed values into DB
metadata. The verifier opens the candidate read-only and checks integrity,
exact tables/columns/indexes, schema and source metadata, every required
category, and the representative exact pair `景燃 -> Jingran` in both
directions. It must pass before any production promotion.

`build-db` also reads every official English string that has a Chinese
counterpart and records, in the `free_text_lock_exclusions` metadata key, the
English dictionary surfaces that free-text sentence translation must not lock:
a surface locked at least 10 times whose parallel Chinese string carries its
official Chinese name in fewer than one in five of those lines (for example a
speaker label that is also the ordinary word `It`). It likewise reads every
official Chinese string that has an English counterpart and records, in the
`free_text_lock_exclusions_zh` metadata key, the Chinese surfaces measured the
same way — a line counts as aligned when the parallel English, casefolded and
with surrounding quote characters stripped, carries the surface's official
English (for example the speaker label that is also the ordinary word `大人`).
Both values are sorted compact JSON, so rebuilding the same data yields the
same values. The verifier rejects a malformed key, a key built with other
parameters, or a surface that is not a term, for each key separately;
`--require-free-text-exclusions` and `--require-free-text-zh-exclusions`
(both always passed by the builder image's `verify-db`) each reject a
candidate without the respective key, so the image's default
`verify-db` against a live database built before a key existed fails until
the next full build replaces it. A database built before
these keys existed, or written by `create_database` alone, keeps every surface
lockable. A promoted database is what changes runtime behaviour: the code
alone does not.

The same pass over the Chinese lines records, in the `lowercase_english_pairs`
metadata key, the pairs whose English official sentences write in lower case
([rule](translation-reference-admission.md#ordinary-words-are-spelled-as-official-sentences-spell-them-zh-en-only)).
A database without it keeps the dictionary spelling; the verifier prints the
number of pairs and rejects a malformed value.

Generated candidates remain ignored and are not distributed.

Dialogue rows from `speaker.json` are not all names. The builder drops rows
holding a runtime substitution slot (`{PlayerName}`, `{message}`), rows
upstream marks `dnt/` (performance labels) and development placeholders
(`[临时名]`, `空说话人`). A status marker (`（通讯中）`, or `过去的X` with
`X (Past)`) is removed only when the plain pair does not collide with another
record.

## Move the pinned game data

A pull request that moves the pin in `src/wuwaterm/constants.py` also re-measures
`src/wuwaterm/name_boundary.json`, between the build and the verification above:

```bash
.venv/bin/python scripts/build_name_boundary.py data/terms.candidate.db --data-dir data/wutheringdata
```

The script stops unless the checkout is the pinned commit the candidate was built
from, and the file records that commit. `scripts/verify_db.py` rejects every
candidate while it differs from the pin, and so do its tests in CI. A
table left on older data withdraws some of the new characters' names. Rebuilding
on unchanged data writes the same bytes, so nobody else needs this step. It takes
about 20 seconds.

A changed table also changes `MATCHER_REVISION` in `src/wuwaterm/cjk_span.py`,
which hashes it: `tests/test_cjk_span.py` fails until the literal there and in
that test is updated.

## Lookup

```bash
.venv/bin/python -m wuwaterm.cli lookup --db data/terms.db 声骸
.venv/bin/python -m wuwaterm.cli sentence --db data/terms.db "今汐装备了声骸"
```

## Refresh Checks

`景燃 -> Jingran` remains the required representative exact check. It was
re-measured on the built 4.0.0 candidate and is still single-valued in both
directions, as is `棠宁 -> Tangning`. A representative pair must stay
single-valued in both directions in the built database; pick or keep it by
measuring the candidate, not by reading upstream release notes.
Offline candidate verification proves the source and DB content; it does not
prove that a VPS is running that DB. After a deployment, the
immutable deployment manifest records the DB hash and provenance. A live
`/tr` check is separate real-Telegram evidence and is never implied by offline
or deployment validation. Use [Validation](validation.md) for the full offline
validation command set.

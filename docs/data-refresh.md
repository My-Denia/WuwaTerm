# Data Refresh

## Data Source

Primary source:

- `https://github.com/Arikatsu/WutheringWaves_Data`

The pinned commit and game version of both source profiles are in
`src/wuwaterm/constants.py`, and only there.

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
category, and the source profile's representative exact pair in both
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

The `Upstream data watch` workflow compares upstream with the pin every six
hours and opens, or comments on, an issue labelled `game-data`. It can also be
started by hand from the Actions tab. GitHub switches schedules off after 60
days without repository activity; turn it back on there.

Needed: a clean `main` checkout on Linux or WSL with the development environment
and the [native text kernel](../CONTRIBUTING.md#setting-up), network
access, about 1 GB of temporary disk and 600 MB of free memory.

### 1. Run the command

Upstream also publishes pre-download packages, possibly days before the live
release. Merge the live one.

```bash
git switch -c chore/game-data main
.venv/bin/python scripts/bump_game_data.py --commit <sha from the issue> --report-dir data/bump-report
```

It takes a few minutes: it builds the current dictionary from the committed
code, then in a throwaway copy moves the pin, downloads the new data, builds
both databases, re-measures `src/wuwaterm/name_boundary.json` (and the
`MATCHER_REVISION` that hashes it) and runs the four database verifiers. Only
when all pass does it write `constants.py`, `curated_aliases.json`,
`name_boundary.json` and `cjk_span.py`, then print a summary that is safe for a
public pull request. A failed run changes none of them. Without `--commit` it
takes upstream's newest commit, and exits 0 if that is already pinned.

### 2. Review

Read the summary, and `data/bump-report/diff.txt` for every name. That folder
holds official names in bulk: do not commit, attach or paste it.

- **Unregistered `RedirectDbIndex`**: upstream added a text table. Add it to
  `TEXTMAP_REDIRECT_DIRS` and its `MultiText.json` files to the source manifest
  in `constants.py`.
- **New names with status prefixes, placeholders or editor labels**: add a
  cleaning rule in `builder.py`.
- **Changed or removed core names, or a new name that is also an ordinary
  word**: decide whether matching needs to change.
- **Curated alias targets without an alias**: the entity moved or is gone; fix
  `curated_aliases.json`. Add the community's short names for new characters.
- **`verify_db.py` rejects the representative pair**: run with
  `--work-dir /tmp/bump`, pick a pair that is single-valued both ways in
  `/tmp/bump/terms.db` and set `representative_exact_hits`.

After editing code, run the command again, adding `--rebuild` if the pin files
were already written, and before committing so the summary still compares
against the old data.

A new pin alone moves no version constant: the pin is what makes clients
rebuild. Changed rules do:

- `builder.py` produces other term rows from the same data:
  `TERMS_BUILDER_VERSION` in `constants.py`.
- The knowledge builder produces other rows from the same data:
  `KB_CONTENT_VERSION` in `knowledge_db.py`.
- Leave `KB_BUILDER_VERSION` alone. The Windows client refuses an in-app Core
  update that changes it.

The name table is measured from the dictionary and the curated aliases, and
`verify_db.py` compares only its commit. After changing builder rules or a
two-character alias, run the command with `--commit <current pin> --rebuild`
and commit what it writes.

### 3. Ship

Add a `CHANGELOG.md` line with the old and new game version, open a pull
request, wait for CI, merge, close the reminder issue, and release Core by the
[release checklist](release-checklist.md). Users then get the new names as
follows:

- The public Web reads the production API, so it changes when production's
  databases do.
- Standalone Core and its workbench never rebuild on their own. Running the new
  Core, they report `data_current: false` and the workbench offers an update,
  which downloads the new data and rebuilds both databases.
- The Windows client, once it runs the new Core, shows that a new dictionary is
  available and rebuilds when the user accepts.

### 4. Update production

Run `sh deploy/vps-update.sh` ([deployment](deployment.md)): the full update
builds and verifies new databases before swapping them, and rolls back on
failure. `--runtime-only` does not apply, because it requires the existing
database to match the pin.

Do not build on a host with less than about 2 GB of available memory. On
another machine, run `refresh-data`, `build-db`, `verify-db`, `build-kb` and
`verify-kb` with the builder image of the same release, and copy the two
databases over. On the host, compare their SHA-256 and verify them again, back
up both old databases and note the old image, then stop the service, swap both
databases together and start the new release. Check `/readyz` and look the
representative pair up in both directions. Roll the image and both databases
back together.

## Lookup

```bash
.venv/bin/python -m wuwaterm.cli lookup --db data/terms.db 声骸
.venv/bin/python -m wuwaterm.cli sentence --db data/terms.db "今汐装备了声骸"
```

## Refresh Checks

The required representative exact pair is `representative_exact_hits` in
`src/wuwaterm/constants.py`. It must stay single-valued in both directions in the
built database; pick or keep it by measuring the candidate, not by reading
upstream release notes.
Offline candidate verification proves the source and DB content; it does not
prove that a VPS is running that DB. After a deployment, the
immutable deployment manifest records the DB hash and provenance. A live
`/tr` check is separate real-Telegram evidence and is never implied by offline
or deployment validation. Use [Validation](validation.md) for the full offline
validation command set.

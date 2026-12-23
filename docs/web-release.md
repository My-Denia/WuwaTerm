# Web product releases (`web-v*`)

The Web workspace lives in `web/`. Its product releases use the tag namespace
`web-v<version>` in this repository; the bundles keep the product tag
`v<version>` that the installer compares. The two are different on purpose.

## Release notes

Prepare the Web version in `web/package.json` and `web/package-lock.json`.
Write the user-visible changes in [the matching release notes](../web/releases/0.20.0.md)
under `web/releases/<version>.md`. Publication reads this file from the
dispatch commit. Keep published notes unchanged so a later run can verify
the existing release body. Older releases without a notes file retain their
original generated description.

## Candidate, then publication

Both runs are manual, from `.github/workflows/web-release.yml`, and must be
dispatched on `main`. There is no tag trigger. A candidate always builds the
dispatch commit itself (`github.sha`, the default checkout); no source is
typed into the form. Publication resolves an existing tag as data.

1. **Candidate** (`mode=candidate`, optional `ci_run_id`, `prefix_path`
   default `/private`) is read-only and needs no tag. It:
   - requires a successful Web CI run for that exact commit that really ran
     `build-public`, `checks`, `browser`, `contract` and `selfhost` (a Core-only
     push can succeed with every Web job skipped; a manual full Web CI run is
     accepted);
   - reuses that run's `local-workbench` artifact instead of rebuilding it;
   - builds the Next self-host root and prefix bundles with the existing
     `web/scripts/package-selfhost-release.mjs`;
   - assembles and verifies `web-release-candidate`, one artifact holding the
     final release set.
2. **Publish** (`mode=publish`, `tag=<existing web-v*>`,
   `candidate_run_id=<candidate run>`) downloads that candidate artifact by
   id and digest, verifies it, and publishes the same bytes. It never
   rebuilds: the Next output and the recorded `built_utc` are not
   reproducible, so a rerun must promote, not rebuild. The tag is resolved
   exactly (`refs/tags/<tag>^{commit}`), must equal the candidate's source and
   be on `main`, and is resolved again after staging and before the single
   publication PATCH.

The candidate artifact and the Web CI artifact both expire (14 and 7 days), so
publish while they exist.

## Assets

| Asset | Source |
| --- | --- |
| `wuwaterm-web-workbench-v<version>.tar.gz` | The Web CI `local-workbench` static build, packed as regular files only. |
| `wuwaterm-web-v<version>-linux-x64-root.tar.gz`, `manifest-root.json`, `SHA256SUMS-root` | Self-host bundle for the origin root. |
| `wuwaterm-web-v<version>-linux-x64-prefix-<hash>.tar.gz`, `manifest-prefix.json`, `SHA256SUMS-prefix` | Self-host bundle for the prefix. |
| `web-release-manifest.json` | Source, CI receipt, variants, base paths and checksums in one document. |
| `SHA256SUMS` | Checksums for every other asset. |

The Sites build is not published: the existing Sites delivery and its D1
binding are unchanged.

## The workbench manifest

The static workbench is built by `npm run build:local`
(`web/vite.local.config.ts`), which emits `workbench.json` beside
`index.html`:

```json
{
  "format": "wuwaterm-workbench-v1",
  "version": "<web/package.json version>",
  "api_version": "v1",
  "local_control_version": "local-v1"
}
```

Only the local build emits it, so the Sites and Next outputs never carry it.
`version` is read from `web/package.json` at build time, never typed, and the
Web CI local build step fails when the file is missing
(`verify-no-client-secret.mjs --local`).

The workbench archive contains regular, non-sparse files only: no directory
entries, links, duplicates (also not after Windows case folding), negative
sizes, absolute, drive-qualified or traversing paths, and no member that is a
directory prefix of another in either order. A leading `./` is normalized
away, and every segment must be writable on Windows (no control or reserved
characters, device names, or trailing dots or spaces). `web-release.mjs`
packs it with a fixed member order and metadata, then re-reads the real tar
forward once with `src/wuwaterm/workbench_archive.py`, the stdlib-only reader
the standalone Core also uses before installing (`web-release.mjs` runs it
with `python3 -I`; stdin is not seekable), and requires `index.html`,
`workbench.json` and `wasm/wuwaterm_text_kernel_wasm.wasm`. The archive is
bounded to 4096 members and 256 MiB unpacked, and `workbench.json` itself to
64 KiB. The stamp must match the release:
`format` is `wuwaterm-workbench-v1`, `version` equals the release version, and
`api_version` / `local_control_version` are the single published Core
local-control protocol (`v1` / `local-v1`). `web-release-manifest.json`
records the same four fields in its `workbench` section, plus the archive's
`sha256` and `size`; `verify` re-reads the archive and requires all of them to
agree. The protocol values are arguments: the Web CLI passes its constants
and Core passes `src/wuwaterm/constants.py`, so a second protocol widens those
two declarations, never a validator.

## Installer compatibility

`deploy/setup.sh` reads `archive.name`, `archive.sha256`, `base_path`, `tag`
and `version` from `manifest-{root,prefix}.json` / `BUILD-INFO.json` and checks
the archive against `SHA256SUMS-{variant}`. It does not read `ci`; that field is
provenance for the release record. The published manifests are the candidate
bytes with only the file name changed, so those fields stay as they were.

## Never latest, and published assets are protected

A Web release is published with one PATCH that sets `draft: false`,
`make_latest: false` and the tag's prerelease state, and the workflow fails if
`releases/latest` names the Web tag. Core releases keep that marker.

A published release is only read back and verified. The workflow never
overwrites or deletes an asset (there is no `--clobber`), and it refuses to add
assets to an already published release. After publication it reads back the
complete asset set, including the total `SHA256SUMS`, and compares every byte.
To roll back this release line, revert this workflow and its Web scripts and
stop publishing: the release, tag and assets already published stay as
history and are not deleted.

## Source switch and release host

`web/` is the source for future Web development. `My-Denia/WuwaTerm-Web`
still serves the 0.17.0-era links and emergency releases, but the installer's
recorded default pin is now this repository's `web-v0.19.0` tag. `deploy/setup.sh` routes by version: up to 0.17.x it
reads `v*` tags from that repository, and from 0.18.0 it reads `web-v*` tags
here; `latest` resolves the newest stable `web-v*` release at download time.
`contracts/web-ref.txt` still pins the released Web commit. This release line
does not stop, replace or edit the old repository's releases. A version in
`web/package.json` is not a release; only the two runs above publish one.

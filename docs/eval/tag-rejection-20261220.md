# Tag Integrity Rejection Audit and Shadow-Mode Classification (2026-12-20)

- Status: Wave 1 audit complete (`tag_binding` and `classify_tag_integrity_failure` shipped in shadow mode; delivery gate unchanged). Both helpers were retired on 2026-12-25 ([ADR 0029](../adr/0029-evidence-ledger-and-structured-domain-knowledge.md#revision-2026-12-25)); the rest of this report is the dated record.
- Correction (2026-12-23): the zero counts in section 1 are not evidence about tag rejections. The paired-tag delivery gate merged on 2026-12-17 (#604) and first shipped in `v0.32.0` (2026-12-21); the release records show production on `v0.31.2` or earlier for that window. A rejection is logged as `reason=invalid_response`, not `paired_tag_integrity`. A protected-text request with `fallback_to_plain` is the exception: the log shows only how the plain-text retry ended (`operation_budget` when the repair has used the corrective call, nothing when the retry succeeds). Since 2026-12-23 such a request also logs the rejection of the protected attempt, with the same `reason` and `detail` fields.
- Related: `src/wuwaterm/structural_checks.py`, `tests/test_structural_checks.py`, `docs/adr/0022-deterministic-structure-checks.md`.

## Summary

This report audits whether strict paired-tag rejection is causing legitimate translations to be dropped in production, evaluates the new shadow-mode `fatal_corruption` vs `display_only` classifier against repository fixtures and curated failure scenarios, and documents the cross-repository contract boundary that governs Telegram HTML reordering.

## 1. Production 30-Day Observation

Read-only inspection of the production `wuwaterm-api` service over the trailing 30-day window (sanitized; hostnames, IPs, paths, and user content omitted):

| Metric / Log Event | Trailing 30-Day Count |
| --- | ---: |
| `wuwaterm_requests_server_error_total` | `0` |
| `wuwaterm_requests_client_error_total` | `303` |
| `invalid_response` log events | `0` |
| `paired_tag_integrity` log events | `0` |
| `protected_text_integrity` log events | `0` |
| `post_verify` log events | `4` |

No paired-tag or protected-text rejections were observed over the past 30 days on the production API host, and only 4 `post_verify` events occurred.

## 2. Offline Shadow-Mode Replay

`classify_tag_integrity_failure` and `check_tag_binding` were replayed offline across the committed structure fixtures and a curated 23-case tag-drift suite. (Note: the local replay environment lacked the compiled `_wuwaterm_text_kernel` wheel, so `attribute_signature` used a local read-only parity stub matching `crates/wuwaterm-text-kernel/src/structure_check/markup.rs`, and `check_segment_structure` returned empty findings unless explicitly supplied; exact CI execution with the native extension covers the unit tests in `tests/test_structural_checks.py`.)

### 2.1 Committed Fixtures

| Fixture | Total Cases | Cases With `<` | Genuine Tagged Pairs | `tag_binding` Hits | Shadow Classification |
| --- | ---: | ---: | ---: | ---: | --- |
| `tests/fixtures/structure-numeric-facts.json` | 108 | 4 | 3 (`N42`, `N43`, `N62`) | 0 | 3 intact tagged pairs: `display_only` (no tag defect); `E15` (`Energy Regen < 150%`) is a comparison operator, not markup |
| `tests/fixtures/structure-attribution.json` | 54 | 2 | 2 (`S11`, `C13`) | 0 | `S11`: `fatal_corruption` (`<color=Red>` dropped); `C13`: `display_only` (intact) |

Key observations:
- `0` false positives from `tag_binding` on all intact tagged fixture cases (`N42`, `N43`, `N62`, `C13`).
- `S11` drops `<color=Red>` completely, so `classify_tag_integrity_failure` flags it as `fatal_corruption`; `tag_binding` intentionally stays silent on dropped tags because `placeholder_missing` / `paired_tag_integrity` already own tag deletion.
- For `E15` (`共鸣效率≥150%` vs `Energy Regen < 150%`), no HTML tag is present; with real `check_segment_structure` findings enabled, `number_missing`/`number_unexpected` classify `E15` as `fatal_corruption`.

### 2.2 Curated Tag-Drift Suite (23 Cases, Offline Parity-Stub Replay)

> **Evidence boundary:** The counts below come from an offline Python replay using a read-only parity stub for `attribute_signature` (matching `crates/wuwaterm-text-kernel/src/structure_check/markup.rs`) and empty default `check_segment_structure` findings where none were supplied, because the local environment lacked the compiled `_wuwaterm_text_kernel` wheel. Full native verification is governed by PR CI executing `tests/test_structural_checks.py` with the compiled extension.

| Category | Cases | Count | Classified `fatal_corruption` | Classified `display_only` | Offline Replay |
| --- | --- | ---: | ---: | ---: | ---: |
| Legal display-only drift | `D01` bold split, `D02` bold/italic re-nest, `D03` color split, `D04` italic split, `D05` gender-switch inside split bold, `D06` bold split preserving `<br/>` | 6 | 0 | 6 | 6/6 |
| Fatal corruption | `F01` empty, `F02` `{0}` loss, `F03` `%s` loss, `F04` unclosed `<b>`, `F05` crossed nesting, `F06` `href` mutated, `F07` unclosed `<a ...>`, `F08` tag dropped, `F09` `<color>` attr mutated, `F10` `5星` moved out of `<b>`, `F11` `<te>` split, `F12` `<te>` dropped, `F13` `5星` moved out of `<a href=...>`, `F14` tags-only empty prose (`<b></b><b></b>`), `F15` `<br/>` dropped, `F16` `<br/>` invented, `F17` `HP` shifted out of `<b>` in `HP+20%` | 17 | 17 | 0 | 17/17 |
| **Total** | | **23** | **17** | **6** | **23/23** |

## 3. Cross-Repository Contract Boundary (Telegram Protected Path)

The standalone Telegram bot consumer (`My-Denia/WuwaTerm-Telegram`) enforces strict structural order invariance on protected HTML segments:
- `src/wuwaterm_telegram/telegram_html.py:137`
- `core_backend.py:1420-1427`

Both sites require `translated.structures == source.structures` in exact reading order. Relaxing protected-tag reordering is therefore a cross-repository contract change and cannot be done unilaterally inside Core; it is deferred to Wave 3.

## 4. Wave 2 Recommendation

**Do not relax the current normal-path delivery rejection gate in Wave 2 yet.**

Basis:
1. Trailing 30-day production telemetry shows `0` `paired_tag_integrity`, `0` `protected_text_integrity`, and `0` `invalid_response` rejections (`post_verify = 4`). There is no measured production false-rejection burden justifying a gate relaxation today.
2. In Wave 1, `tag_binding` and `classify_tag_integrity_failure` remain strictly decoupled from `sentence.py` and `structure-check-v1` (preserving OpenAPI, Web BFF, and WASM contracts).
3. Wave 2 should wire both helpers into offline/shadow telemetry first so real production tag failures (if any occur) accumulate classified `fatal_corruption` vs `display_only` counts. Revisit gate relaxation only if shadow data shows non-trivial `display_only` rejections of valid translations.

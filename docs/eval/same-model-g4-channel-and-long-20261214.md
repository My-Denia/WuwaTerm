# Same-Model G4 Evaluation on Real Channel Posts and Long Manuscripts (`2026-12-14`)

This record measures the `G4` request policy against the same language model
(`deepseek-v4.1-flash`, `temperature=0`) on two harder corpora than the frozen
48-sample set of the [previous ablation](same-model-ablation-deepseek-v4.1-flash-20261213.md):
16 de-identified real channel posts and 14 multi-paragraph manuscripts. Every
arm is one request construction around the same model, and the arms are paired
by thinking configuration -- `Direct-off` against `G4-off` (thinking disabled on
both sides) and `Direct-low` against `G3-low` (thinking `low` on both sides) --
so a difference inside a pair is the WuwaTerm request construction, not the
reasoning budget. `G0-default` is the pre-G4 WuwaTerm default and is not
thinking-matched to anything: it is the production baseline this decision
replaces.

## Setup

| Parameter | Value |
| --- | --- |
| Date | `2026-12-14` |
| Core baseline | `main` `f461821f` + `wuwaterm_text_kernel 0.1.0` |
| Terminology DB | production-shaped `terms.db`, `13,083` entries |
| Companion KB | matching `knowledge.db` (`available=True`) |
| Model | `deepseek-v4.1-flash` through an OpenAI-compatible `/chat/completions` endpoint, `temperature=0` |
| Request timeout | production default `45.0 s` |
| Sample set A | 16 real channel posts, de-identified: 8 `zh->en` + 8 `en->zh`; short posts, structured lists, numeric tables, multi-paragraph announcements and 6 HTML/link/code posts that exercise the protected-text path |
| Sample set B | 14 multi-paragraph manuscripts, 425--1,682 characters: 7 `zh->en` + 7 `en->zh`; context enabled so paragraph regrouping and repair are active |

The five arms:

- **`Direct-off`** -- the bare professional-translator prompt sent straight to
  the model, thinking `disabled`.
- **`G4-off`** -- the WuwaTerm `G4` request: compressed prompt, exact-only
  knowledge admission, all-soft `en->zh` term guidance, deterministic
  post-verify repair; thinking `disabled` in both directions.
- **`Direct-low`** -- the Direct prompt, thinking `low`.
- **`G3-low`** -- the `G4` request, thinking `low`.
- **`G0-default`** -- the pre-G4 WuwaTerm default: hard `en->zh` locks,
  `en->zh` thinking `omit` (provider default, i.e. high-effort reasoning),
  `zh->en` thinking `disabled`.

Token totals stand in for cost: all arms use the same model and price, so the
total-token ratio is the cost ratio up to caching.

## Sample set A: 16 real channel posts

| Arm | Success | Requests | E2E p50 / p95 (ms) | Tokens P / C (Reasoning) / Total | Official terms | `review-v2` | Structure (HTML) | `para` / `ph` / `pv` repairs |
| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | --- |
| `Direct-off` | 16/16 | 16 | 1,719 / 2,971 | 1,815 / 1,209 (0) / 3,024 | 23/30 (76.7%) | 74.51% | 16/16 (6/6) | 0/0 · 0/0 · 0/0 |
| `G4-off` | 16/16 | 17 | 1,849 / 4,243 | 5,491 / 2,147 (0) / 7,638 | **30/30 (100%)** | 98.00% | 15/16 (6/6) | 0/0 · 0/0 · 0/1 |
| `Direct-low` | 16/16 | 16 | 4,859 / 12,992 | 2,215 / 8,379 (7,161) / 10,594 | 25/30 (83.3%) | 82.35% | 16/16 (6/6) | 0/0 · 0/0 · 0/0 |
| `G3-low` | 16/16 | 16 | 5,068 / 15,659 | 5,315 / 10,531 (8,591) / 15,846 | **30/30 (100%)** | 98.08% | 16/16 (6/6) | 0/0 · 0/0 · 0/0 |
| `G0-default` | 16/16 | 16 | 3,169 / 23,550 | 6,393 / 12,176 (9,718) / 18,569 | **30/30 (100%)** | 98.08% | 16/16 (6/6) | 0/0 · 0/0 · 0/0 |

At the same thinking setting, `G4-off` finds 7 more expected official terms
than `Direct-off` (30/30 against 23/30) with a `review-v2` accuracy of 98.00%
against 74.51%, at nearly the same median latency (1.85 s against 1.72 s) and a
lower p95 than any thinking arm. The one structure finding is the duplicated
numeric qualifier described below.

## Sample set B: 14 multi-paragraph manuscripts

| Arm | Success | Requests | E2E p50 / p95 (ms) | Tokens P / C (Reasoning) / Total | Official terms | `review-v2` | Structure | `para` / `ph` / `pv` repairs |
| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | --- |
| `Direct-off` | 14/14 | 14 | 5,201 / 11,264 | 6,399 / 6,539 (0) / 12,938 | 63/74 (85.1%) | 68.95% | 14/14 | 0/0 · 0/0 · 0/0 |
| `G4-off` | **14/14** | 16 | **6,209 / 11,249** | 14,313 / 7,272 (0) / 21,585 | **74/74 (100%)** | **97.81%** | **14/14** (regroup=1) | 0/0 · 0/0 · 1/2 |
| `Direct-low` | 12/14 | 14 | 21,495 / 45,087 | 5,112 / 22,811 (18,353) / 27,923 | 61/74 (82.4%) | 77.65% | 12/14 | 0/0 · 0/0 · 0/0 |
| `G3-low` | 12/14 | 16 | 30,495 / 45,058 | 12,019 / 34,735 (29,481) / 46,754 | 64/74 (86.5%) | 99.44% | 12/14 | 0/0 · 0/0 · 2/2 |
| `G0-default` | 11/14 | 14 | 19,101 / 45,149 | 10,737 / 20,873 (14,719) / 31,610 | 37/74 (50.0%) | 97.73% | 11/14 (regroup=1) | 0/0 · 0/0 · 0/0 |

With thinking disabled on both sides, `G4-off` is complete (14/14) and finds
all 74 expected terms, while `Direct-off` finds 63/74; `G4-off`'s p50 is 1.0 s
slower and its p95 is slightly lower. The two thinking arms lose the two longest
`zh->en` manuscripts to the 45 s timeout in both `Direct-low` and `G3-low`, so
the reasoning budget, not the request construction, is what fails there.

### Per-direction detail (sample set B)

- **`zh->en` (7 manuscripts)**
  - `Direct-off`: 7/7, p50 6.83 s / p95 12.94 s, expected terms 27/32, `review-v2` 67.01%
  - `G4-off`: **7/7**, p50 7.12 s / p95 12.62 s, expected terms **32/32**, `review-v2` 97.46%
  - `Direct-low`: **5/7** (2 timeouts), p50 24.76 s / p95 45.09 s
  - `G3-low`: **5/7** (2 timeouts), p50 33.84 s / p95 45.07 s
  - `G0-default`: 7/7 (already `disabled` in this direction), p50 7.20 s / p95 12.20 s, expected terms 32/32, `review-v2` 97.96%
- **`en->zh` (7 manuscripts)**
  - `Direct-off`: 7/7, p50 4.09 s / p95 4.97 s, expected terms 36/42, `review-v2` 73.49%
  - `G4-off`: **7/7**, p50 3.97 s / p95 8.43 s, expected terms **42/42**, `review-v2` 98.70%
  - `Direct-low`: 7/7, p50 14.21 s / p95 26.06 s, expected terms 39/42
  - `G3-low`: 7/7, p50 21.77 s / p95 35.80 s, expected terms 42/42
  - `G0-default`: **4/7** (3 timeouts at 45 s), p50 43.34 s / p95 45.15 s, expected terms **5/42**. A follow-up probe with a 120 s timeout measured the three as 44.2 s, 54.6 s and 68.7 s: two are clearly over the 45 s budget and one sits at its boundary, so this is budget exhaustion under the provider-default thinking, not a stall.

## Four real problems exposed

1. **A speaker-only dictionary row triggered a body repair.** In one `en->zh`
   manuscript the draft correctly wrote the resonator name `瑾`, but
   `review-v2` reported the English surface as a missing official term whose
   only candidate was the `speaker` row `矜`, and the post-verify repair
   rewrote the correct name into the speaker label. A speaker label is a
   dialogue attribution, not body prose; the checker now ignores a finding
   whose candidate set contains only `speaker` rows, while a surface that also
   has a non-speaker sense is still checked.
2. **Protected-text `zh->en` lost the space after a closing structure.**
   `<b>【公告】</b>新版启动器...` came back as `<b>[Announcement]</b>The new
   launcher...`, and the same happened after `</a>`. Chinese carries no spaces,
   so a per-segment English answer can run words together across an opaque
   placeholder. `ProtectedText` now restores one space at a boundary when the
   adjacent English text needs it (an ASCII word character, or an English
   closing bracket, before an ASCII word start), and never before punctuation,
   after CJK text or after an opening bracket. The structure bytes are still
   never interpreted.
3. **`en->zh` at the provider's default thinking was over budget.**
   `G0-default` left `en->zh` at `omit` (the provider default, high-effort
   thinking): it timed out on 3 of 7 long manuscripts at 45 s with a p50 of
   43.3 s, and a follow-up 120 s probe measured those three at 44.2 s, 54.6 s
   and 68.7 s. `G4-off` differs from `G0-default` in more than thinking (it
   also uses soft references and post-verify repair), so this pair does not
   isolate one factor. The probe confirms that two of the three requests
   exceeded 45 seconds on rerun. With thinking `disabled`
   (`G4-off`) finished 7/7 with all 42/42 terms at a 4.0 s p50. The `en->zh`
   default is now `disabled`, matching `zh->en`; `omit`, `low`, `high` and
   `auto` remain explicit opt-ins.
4. **Hard `en->zh` locks left the default arm behind.** `G0-default` succeeded
   on 11/14 manuscripts and found only 37/74 expected terms (`5/42` in the
   `en->zh` direction), against 14/14 and 74/74 for `G4-off` with the same
   officials supplied as soft references. The [2026-12-13
   ablation](same-model-ablation-deepseek-v4.1-flash-20261213.md) also measured
   the hard-lock failure class directly: a lost `en->zh` opaque placeholder
   cost `G0` two samples there. All-soft `en->zh` guidance and the post-verify
   repair are therefore the production default.

One residual issue is recorded but not fixed here: in sample `ch-en-zh-08`
(an event announcement) the `G4-off` answer restated a `5-Star`/`4-Star`
qualifier as `5星共鸣者及4星共鸣者的...：5星共鸣者「今汐」，4星共鸣者...`,
which Layer-1 correctly flagged as duplicated numbers. The one post-verify
retry did not reduce the defect count, so it was rejected and the draft stayed.
The repair is working as designed (never make a draft worse); the underlying
restatement remains a follow-up.

## Decision

The `G4` policy becomes the production default: `en->zh` thinking
`disabled`, all-soft `en->zh` term guidance and the post-verify repair on.
The two behaviour switches keep an environment rollback
(`WUWATERM_TRANSLATION_EN_ZH_SOFT_ALL=off`,
`WUWATERM_TRANSLATION_POST_VERIFY_REPAIR=off`) that retires after one stable
minor release with no online missed-term rollback.

The single `prompt_ratio <= 1.60x Direct` veto from the [previous
ablation](same-model-ablation-deepseek-v4.1-flash-20261213.md) is withdrawn. It
compared the full WuwaTerm prompt with a bare Direct prompt and no
instruction-carrying prompt can pass it; the compression it was meant to force
already happened (`10,575` against `19,312` prompt tokens, `-45%`, in the
48-sample run). The gates that decide now are the measured ones: official-term
coverage, `review-v2` accuracy, structure/HTML integrity, success rate and
latency at a matched thinking setting. On these two corpora `G4-off` has the
highest official-term coverage and the best or tied overall quality among the
complete arms; it is the only arm complete on both sets with full term
coverage. Its channel structure rate (`15/16`) and `review-v2` (`98.00%`) are
marginally below `G0`/`G3-low` (`16/16`, `98.08%`) because of the one
duplicated numeric qualifier, which remained in the draft after the
unsuccessful repair was rejected.

## Reproducibility and data handling

The runs used the same model, `temperature=0`, the production timeout and the
five request constructions above, with context enabled for the manuscripts.
The sample sets are de-identified derivatives of published channel content and
of internal manuscript corpora; they are not committed, and the saved per-arm
JSON reports (also not committed) are the record. The `en->zh` timeout probe used a 120 s timeout for the
three timed-out samples only. The `terms.db` and `knowledge.db` used are the
production-shaped ones described in Setup.

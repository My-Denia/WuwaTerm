# Unseen-v3 Final Evaluation: Dev-16 Development and Holdout-24 One-Shot (`2026-12-21`)

This is the final evaluation record for the `0.32.0` translation candidate on
`unseen-v3`, a corpus of 40 unseen, independent Wuthering Waves articles
spanning eight strata. The corpus has zero overlap with the existing
evaluation datasets, and its corpus validator exits `0`.

`Dev-16` was used for development diagnostics, ablation and pre-freeze
verification. `Holdout-24` stayed sealed until the candidate was frozen and
was then evaluated in a single rollout with no tuning. Every Holdout number in
this record comes from that one rollout. The candidate is
`main @ 22f74abadb101500ed8ec43f971425ce3017e67e`.

The corpus itself is not committed to this repository. The pinned hashes below
identify it, and the run artifacts stay in a local scratch directory.

## Frozen pins and protocol

### Corpus

| Item | Value |
| --- | --- |
| Corpus | `unseen-v3`, 40 unseen independent Wuthering Waves articles across 8 strata, 0 overlap with existing datasets, `validate` exit `0` |
| `manifest_sha256` | `280a13772942a343349958089140c0a64debfb4f7664d513a7e9c94a54b2f5f3` |
| `Dev-16` | 16 documents, 46,902 raw characters; 9 `zh->en` / 7 `en->zh`; scripts 7 `zh-Hant` / 2 `zh-Hans` / 7 `en`; `dev_sha256` `041b756fdd67888ba194a5d63c67a4a51d9ddbe2c2268dd87f3d9cd764f7c66b` |
| `Holdout-24` | 24 documents, 83,837 raw characters / 72,968 non-whitespace characters; 11 `zh->en` / 13 `en->zh`; scripts 6 `zh-Hant` / 5 `zh-Hans` / 13 `en`; `holdout_sha256` `fdf4bb50b56e830208b4ab1c36e9be87355c4f46a0c553f039d9ae71dcd743d9` |

`Dev-16` was used for development diagnostics, ablation and pre-freeze
verification. `Holdout-24` was strictly sealed until candidate freeze and was
evaluated once, with zero tuning afterwards.

### Frozen candidate

| Setting | Value |
| --- | --- |
| Commit | `main @ 22f74abadb101500ed8ec43f971425ce3017e67e` |
| `WUWATERM_TRANSLATION_DOCUMENT_BRIEF` | `off` |
| `WUWATERM_TRANSLATION_PARALLEL_EXAMPLES` | `off` |
| Execution window | 4,500 scalars |
| `terms.db` | SHA-256 `66428c845b6b2fe41ab84f969586464f7c00ce956adaf880aea1705c2c6b7344`; schema `3`, 13,083 entries, 13,047 native `zh-Hant` localizations; pinned WutheringData `3.8.0` (`a96f6c6e`) |
| `knowledge.db` | SHA-256 `c88775959afcf09359ab967f06269fdd66225009166a3d065dbdbc5c68f024b1`; builder `v6`, corpus-free, 229 `Latn` CV shield rows, `ToA` alias bug removed |

### Arms

| Arm | What it is |
| --- | --- |
| `Direct` | Same-model baseline (`deepseek-v4.1-flash`) with a strong direct prompt; no dictionary, no KB. |
| `Prod` | Legacy production `v0.31.2 @ a90fd6cc`, with its own schema-3 `terms.db` (no `zh-Hant`) and builder-v3 `knowledge.db`. |
| `Candidate` | The frozen candidate above. |
| `Strong Direct` | Frontier-model direct arm (`gpt-6.3-astra`), zero DB/KB lookup. |

### Burden grading

Human-edit burden was graded double-blind under
[burden-rubric.md](burden-rubric.md): for each document, four anonymous arms
were randomized and the key sealed. Two cross-family judges graded the arms
independently: Judge 1 `gemini-4-neon` and Judge 2 `gpt-6.3-astra`.

## Holdout-24 one-shot results

### Operational metrics

The three matched Flash arms ran a single rollout with
`--long-text-input-limit 12000 --timeout 300`.

| Arm | Success | Requests (calls/doc) | Total tokens (vs `Direct`) | p50 / p95 | Structure (+ `tag_binding`) | Corrective calls | Numeric recall | `zh-Hant` hits |
| --- | ---: | ---: | --- | --- | ---: | ---: | ---: | ---: |
| `Direct` | 24/0 ok | 60 (2.500) | 316,004 (+0.0%) | 139.0 s / 272.0 s (1.00x) | 10/24 (41.7%) | -- | 0.8742 | 89/177 (50.3%) |
| `Prod (v0.31.2)` | 22/2 ok (2 timeouts at 300 s) | 71 (2.958) | 408,375 (+29.2%) | 141.8 s / 297.8 s (1.10x) | 16/24 (66.7%) | 13 | 0.7131 | 81/177 (45.8%) |
| `Candidate (frozen main)` | **24/0 ok (0 timeouts)** | **32 (1.333)** | **355,421 (+12.5%)** | **139.0 s / 244.3 s** | **21/24 (87.5%)** | 8 | **0.9908** | **148/177 (83.6%)** |

For the candidate, p50 is `1.00x` the `Direct` p50 and p95 is `0.90x` `Direct`
and `0.82x` `Prod`. Request count is `-46.7%` against `Direct` and `-54.9%`
against `Prod`; total tokens are `+12.5%` against `Direct` and `-13.0%` against
`Prod`.

The candidate delivered all 24 documents with no timeout while `Prod` lost two
to the 300 s limit. It used about half the requests of `Direct` (32 against 60)
with a 12.5% higher token total, and its p95 latency was lower than both
baselines. Structure plus `tag_binding` was 21/24 (87.5%), numeric recall
0.9908 and native `zh-Hant` term hits 148/177 (83.6%). KB v6 background facts
were injected on 11/24 documents (82 facts).

### Double-blind human-edit burden

96 document-arms over 72,968 non-whitespace characters. `must_fix` and
`lookup` densities are per 1,000 non-whitespace source characters. `zero-mf` is
the number of documents with no `must_fix` item; `deliverable` is the number a
judge would ship.

**Judge 1 (`gemini-4-neon`)**

| Arm | `must_fix` | /1k | lookup `must_fix` | /1k | `polish` | zero-mf | deliverable | Edit chars |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `Direct` | 205 | 2.81 | 191 | 2.62 | 32 | 4/24 | 2/24 | 9,356 |
| `Prod (v0.31.2)` | 43 | 0.59 | 33 | 0.45 | 19 | 8/24 | 6/24 | 8,820 |
| `Candidate` | **38** | **0.52** | **29** | **0.40** | 22 | **11/24** | 9/24 | 1,042 |
| `Strong Direct (gpt-6.3-astra)` | 65 | 0.89 | 63 | 0.86 | 12 | 10/24 | 10/24 | 921 |

**Judge 2 (`gpt-6.3-astra`)**

| Arm | `must_fix` | /1k | lookup `must_fix` | /1k | `polish` | zero-mf | deliverable | Edit chars |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `Direct` | 208 | 2.85 | 196 | 2.69 | 19 | 2/24 | 1/24 | 5,835 |
| `Prod (v0.31.2)` | 38 | 0.52 | 28 | 0.38 | 13 | 9/24 | 8/24 | 8,499 |
| `Candidate` | **36** | **0.49** | **27** | **0.37** | 15 | **10/24** | **10/24** | **692** |
| `Strong Direct (gpt-6.3-astra)` | 71 | 0.97 | 69 | 0.95 | 1 | 10/24 | 10/24 | 980 |

`Prod` lost two documents to the 300 s timeout in this rollout. Their empty
outputs are scored as `failed-empty-output` under the rubric rather than
excluded: all 96 document-arms are scored, including the failed documents.

**Paired comparisons (candidate against each arm)**

- Judge 1, vs `Direct`: `must_fix` **-81.5%** (95% CI `[-90.7%, -66.5%]`),
  lookup `must_fix` **-84.8%**, win/tie/loss **19/5/0**, destruction
  **0.0%** (167 improved, 0 regressed).
- Judge 1, vs `Prod`: `must_fix` -11.6%, lookup -12.1%, edit characters
  -88.2%.
- Judge 1, vs `Strong Direct`: `must_fix` **-41.5%**, lookup **-54.0%**.
- Judge 2, vs `Direct`: `must_fix` **-82.7%** (95% CI `[-91.0%, -69.3%]`),
  lookup **-86.2%**, win/tie/loss **22/1/1**, destruction **0.6%**
  (173 improved, 1 regressed).
- Judge 2, vs `Prod`: `must_fix` -5.3%, lookup -3.6%, edit characters
  -91.9%.
- Judge 2, vs `Strong Direct`: `must_fix` **-49.3%**, lookup **-60.9%**.

Under both judges the candidate has the lowest `must_fix` count and the lowest
lookup burden of the four arms, and the paired improvement over `Direct` is
large with a confidence interval far from zero. Against `Strong Direct` it
still roughly halves lookup burden. Against `Prod` the `must_fix` difference is
small (-11.6% and -5.3%) on 24 documents, so this record claims the direction
only; the edit-character reduction against `Prod` (-88.2% and -91.9%) is the
sharper difference. Edit characters do not separate the candidate from
`Strong Direct` cleanly: Judge 1 gives `Strong Direct` fewer (921 against
1,042), Judge 2 reverses it (980 against 692).

### Inter-annotator agreement

Agreement is measured over 576 closed cells (96 document-arms x 6 classes).

| Agreement | Cohen's kappa | Observed agreement | Reading |
| --- | ---: | ---: | --- |
| Binary `must_fix` | **0.6587** | 0.9080 | Passes the pre-registered `>= 0.60` gate. |
| 3-level closed grid | 0.4952 | 0.8090 | Reported for transparency; not the gating statistic. |

The 3-level figure is lower because the `polish` threshold is subjective: the
judges marked 85 and 48 `polish` items respectively, while their `must_fix`
totals match closely (351 against 353). The binary `must_fix` agreement, which
is the quantity the burden gates depend on, is the one above the gate.

### Pre-registered gates

| Gate | Candidate result | Verdict |
| --- | --- | --- |
| Operational: completes the Holdout | 24/24, 0 timeouts | PASS |
| Operational: fewer model calls than `Direct` | 32 against 60 | PASS |
| Operational: structure + `tag_binding` above `Direct` | 21/24 against 10/24 | PASS |
| Operational: numeric recall above `Direct` | 0.9908 against 0.8742 | PASS |
| Operational: `zh-Hant` term hits above `Direct` | 148/177 against 89/177 | PASS |
| Burden: `must_fix` below `Direct`, Judge 1 | -81.5%, CI `[-90.7%, -66.5%]` | PASS |
| Burden: `must_fix` below `Direct`, Judge 2 | -82.7%, CI `[-91.0%, -69.3%]` | PASS |
| Agreement: binary `must_fix` kappa `>= 0.60` | 0.6587 | PASS |

Every pre-registered operational and `must_fix` burden gate against `Direct`
passes. Two results are reported without being presented as a pass: the
3-level kappa (0.4952) reflects the subjective `polish` threshold rather than
`must_fix` disagreement, and the burden advantage over `Prod` rests on 24
documents and is not claimed as significant.

## Dev-16 development and ablation summary

These are development diagnostics on `Dev-16`, not sealed-Holdout numbers.

- In the pre-T2-4/T2-5 four-arm dual-blind run (3-level Cohen's kappa `0.6972`,
  binary `must_fix` `0.8113`), the candidate cut `must_fix` by `-88.1%` to
  `-88.6%` against `Direct` (4.30 to 0.49-0.51 per 1k) and by `-76%` to `-79%`
  against `Strong-Model Direct` (2.17-2.32 per 1k) at `+7.3%` tokens.
- A targeted five-document verification after T2-4 and T2-5 measured:
  - single-paragraph blank-line collapse fixed: `1->33` and `1->25` became
    `1->1`;
  - the `ToA` mis-mapping eliminated: `1->0`;
  - plural `他们` for singular `they/them` reduced: `30->1` and `5->0`.
- `DocumentBrief` stays frozen `off` by default and is opt-in: reasoning-enabled
  gateways that ignore `thinking: disabled` spend the full 2,048-token wire cap
  on hidden reasoning, which measured 0/4 accepted briefs, +21,161 tokens and
  one extra timeout.

## Limitations

- All 24 Holdout articles were at most 4,494 characters, so each was a single
  segment under the 4,500-scalar window. Multi-segment carry-over above 4,500
  characters was not exercised by this Holdout.
- This is a single rollout on one subscription gateway. Hidden reasoning
  inflated raw latency across all arms, so the latency ratios are more
  meaningful than the absolute seconds.
- `Strong Direct` Judge 2 (`gpt-6.3-astra`) shares a model family with the
  `Strong Direct` arm. Per-document blind randomization mitigates this, and the
  cross-family Judge 1 (`gemini-4-neon`) produced closely matching numbers.
- Twenty-four documents is a modest sample, especially for the candidate-versus-
  `Prod` burden difference.
- Burden counts a minimum edit distance, not reviewer time or labour cost
  (see [burden-rubric.md](burden-rubric.md)).

## Scope

This record documents an evaluation of a frozen candidate. It does not claim
that `0.32.0` has been released, and it implies no deployment. No raw Holdout
article text is reproduced here.

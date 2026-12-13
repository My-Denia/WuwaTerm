# Same-Model Ablation: Prompt Compression, Exact-KB, Soft `en->zh` and Post-Verify Repair (`2026-12-13`)

This record measures four cumulative configurations of WuwaTerm against the
same language model (`deepseek-v4.1-flash`) and the same frozen 48-sample
dataset used by the [paired evaluation](same-model-deepseek-v4.1-flash-20261213.md)
(`G0`, pull request #500). Every arm calls the same model
(`deepseek-v4.1-flash`) with `temperature=0` requested. The harness `seed`
does not control cloud-side sampling: in `scripts/eval_vs_direct.py` it is
passed only to `build_blind_packets`, where it shuffles the blind-review
candidate order, and `--wuwa-only` skips blind-packet building entirely
(the seed is then only recorded in the report metadata). A difference
between groups is therefore a difference in the WuwaTerm request
construction (prompt, knowledge injection, soft/hard locks, post-verify
repair, and — for `G3`/`G4` — the `en->zh` thinking setting), not a
seeded identical sampling draw from the model.

## Setup and Reproducibility

| Parameter | Value |
| --- | --- |
| Date | `2026-12-13` |
| Base revision | `main` `f61d640a` plus this branch's changes |
| Harness | [`scripts/eval_vs_direct.py`](../../scripts/eval_vs_direct.py) with `--wuwa-only` |
| Dataset | [`tests/fixtures/eval-vs-direct-v1.json`](../../tests/fixtures/eval-vs-direct-v1.json) — 48 frozen samples (24 `zh->en`, 24 `en->zh`) |
| Terminology DB | `terms.db` built from game data `3.8.0` (`resource_version 3.8.9`, changelist `9436312`), `13,497` entries |
| Companion KB | `knowledge.db` built from the same data (`3,111` entities, `2,039` aliases, `6,014` contexts, `3,719` relations) |
| Model | `deepseek-v4.1-flash` (OpenAI-compatible `/chat/completions`, `temperature=0`) |
| Native kernel | `wuwaterm_text_kernel 0.1.0` (`cp311-abi3` manylinux wheel from the `v0.22.0` release) |
| Request budget & seed | `--max-requests 110 --seed 20261213`; each group made exactly `48` HTTP requests, `48/48` HTTP `200`, no retries. The `--seed` value does not seed the cloud model: it only feeds the blind-packet shuffle in `build_blind_packets`, which `--wuwa-only` skips, so under `--wuwa-only` it is recorded in the report metadata and otherwise unused |
| Direct baseline | Reused from `G0` ([#500](same-model-deepseek-v4.1-flash-20261213.md)): no Direct arm was re-run. The reference prompt is Direct (`3,790`); the reference completion is the `G0` WuwaTerm default (`13,263`). Direct completion was `6,983` (total `10,773`, against `G4`'s `11,905` = `1.11x`). The historical Direct baseline is **not** in the same thinking configuration as `G4`: in `G0`, Direct used `zh->en thinking=disabled` and `en->zh` thinking omitted (provider-default reasoning active), whereas `G4` uses `en->zh thinking=disabled`. `G4`-vs-Direct completion and latency deltas therefore combine the WuwaTerm request changes with that `en->zh` thinking-mode change; they do not isolate either one alone |

Each group is a full 48-sample pass of the WuwaTerm arm:

- **G1** — compressed prompt + exact-only knowledge injection, `en->zh` hard
  locks + placeholder repair, `en->zh thinking=omit` (provider default).
- **G2** — G1 plus all-soft `en->zh` term guidance and deterministic
  post-verify repair, `en->zh thinking=omit`.
- **G3** — G2 with `en->zh thinking=low`.
- **G4** — G2 with `en->zh thinking=disabled`.

Reproduce against any OpenAI-compatible endpoint serving
`deepseek-v4.1-flash` and local `3.8.0` databases:

```bash
export WUWATERM_OPENAI_API_KEY="<your-api-key>"
python scripts/eval_vs_direct.py \
  --dataset tests/fixtures/eval-vs-direct-v1.json \
  --db /path/to/terms.db --knowledge-db /path/to/knowledge.db \
  --base-url https://your-openai-compatible-endpoint/v1 \
  --model deepseek-v4.1-flash --max-requests 110 --seed 20261213 --wuwa-only \
  --en-zh-soft-all --post-verify-repair --en-zh-thinking disabled \
  --json-out /tmp/eval-g4.json --md-out /tmp/eval-g4.md
```

## Headline Results (All 48 Samples)

`G0` is the WuwaTerm default arm of the previous paired run (48/48 samples
attempted, 46 succeeded). `G1`–`G4` are complete 48/48 passes.

| Config | Prompt | Completion (reasoning) | Total | E2E p50/p95 (ms) | `en->zh` p95 | `zh->en` p95 | Expected terms | Structure | Forbidden | Failed | `review-v2` accuracy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `G0` (PR #500) | `19,312` | `13,263` (`11,430`) | `32,575` | `1,951.9 / 10,869.9` | `21,360.5` | `1,970.4` | `115/120` (`95.83%`) | `46/48` | `0/14` | `2` | `96.15%` |
| `G1` | `12,796` | `13,895` (`12,014`) | `26,691` | `2,463.1 / 10,917.6` | `13,928.2` | `1,879.8` | `120/120` (`100.00%`) | `48/48` | `0/14` | `0` | `96.30%` |
| `G2` | `11,175` | `9,884` (`8,528`) | `21,059` | `2,695.1 / 6,336.5` | `7,280.7` | `2,366.0` | `120/120` (`100.00%`) | `48/48` | `0/14` | `0` | `96.30%` |
| `G3` | `11,175` | `7,920` (`6,573`) | `19,095` | `2,002.5 / 5,758.7` | `7,136.8` | `1,855.3` | `120/120` (`100.00%`) | `48/48` | `0/14` | `0` | `96.30%` |
| `G4` | `10,575` | `1,330` (`0`) | `11,905` | `1,478.8 / 1,846.6` | `1,668.1` | `1,862.8` | `120/120` (`100.00%`) | `48/48` | `0/14` | `0` | `96.30%` |

### Per Direction

| Config | `en->zh` prompt | `en->zh` completion | `en->zh` expected | `zh->en` prompt | `zh->en` completion | `zh->en` expected |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `G0` (PR #500) | `11,582` | `12,509` | `52/57` | `7,730` | `754` | `63/63` |
| `G1` | `7,958` | `13,137` | `57/57` | `4,838` | `758` | `63/63` |
| `G2` | `6,337` | `9,123` | `57/57` | `4,838` | `761` | `63/63` |
| `G3` | `6,337` | `7,163` | `57/57` | `4,838` | `757` | `63/63` |
| `G4` | `5,737` | `566` | `57/57` | `4,838` | `764` | `63/63` |

### Deltas Against the References

| Config | Prompt vs Direct (`3,790`) | Completion vs `G0` (`13,263`) | Prompt vs `G0` |
| --- | ---: | ---: | ---: |
| `G1` | `3.38x` | `+4.8%` | `0.66x` |
| `G2` | `2.95x` | `-25.5%` | `0.58x` |
| `G3` | `2.95x` | `-40.3%` | `0.58x` |
| `G4` | `2.79x` | `-90.0%` | `0.55x` |

## Acceptance Gates

The gates were frozen before the run.

| Gate | Target | G1 | G2 | G3 | G4 |
| --- | --- | --- | --- | --- | --- |
| Failed samples | `0/48` | pass (`0`) | pass (`0`) | pass (`0`) | pass (`0`) |
| Expected official terms | `>=99%` (target `120/120`) | pass (`120/120`) | pass (`120/120`) | pass (`120/120`) | pass (`120/120`) |
| False locks | `0/14` | pass (`0/14`) | pass (`0/14`) | pass (`0/14`) | pass (`0/14`) |
| Structure | `48/48` | pass | pass | pass | pass |
| Prompt ratio vs Direct | `<=1.60x` (target `~1.25x`) | **fail** (`3.38x`) | **fail** (`2.95x`) | **fail** (`2.95x`) | **fail** (`2.79x`) |
| Completion vs `G0` | `>=-40%` | **fail** (`+4.8%`) | **fail** (`-25.5%`) | pass (`-40.3%`) | pass (`-90.0%`) |
| `en->zh` p95 | `<=6.0 s` | **fail** (`13.93 s`) | **fail** (`7.28 s`) | **fail** (`7.14 s`) | pass (`1.67 s`) |
| Post-verify repair rate | `<=10%` | pass (`0%`) | pass (`0%`) | pass (`0%`) | pass (`0%`) |

`G4` passes seven of eight gates. The prompt-ratio gate is the one that does
not close: the compressed prompt is `2.79x` the Direct prompt instead of
`1.60x`, because the shared task text, the reference lines and the source text
together already exceed the target budget. Measured against `G0` instead of
Direct, every group is far below the target (`0.55x`–`0.66x`).

## What the Numbers Establish

- **Quality does not regress.** Every group hit all `120/120` expected official
  terms and `0/14` forbidden surfaces with `48/48` structure passes and zero
  failed samples. `G0` missed five expected terms and failed two samples, both
  from missing `en->zh` opaque placeholders.
- **All-soft `en->zh` guidance removes the placeholder failure class.** With no
  opaque `en->zh` tokens, the `missing_placeholder` failure that cost `G0` two
  samples cannot occur, and `en->zh` expected terms went from `52/57` to
  `57/57`.
- **Reasoning was the completion cost.** `G4` (`thinking=disabled`) drops
  completion from `13,263` to `1,330` (`-90.0%`) with no measured quality loss,
  and `en->zh` p95 from `21.36 s` to `1.67 s`. `G3` (`low`) keeps `6,573`
  reasoning tokens and does not clear the latency gate.
- **The post-verify repair never fired** (`0` corrective calls in G2–G4): the
  deterministic checker found no high-confidence defect in any of the 48
  answers. It is therefore measured as free (no false positives, no added
  latency) but its independent benefit is not demonstrated by this run; the
  [2026-12-14 real-content run](same-model-g4-channel-and-long-20261214.md)
  exercises it on natural defects (including one false positive that was fixed)
  and the behaviour tests in `tests/test_post_verify_repair.py` cover the
  triggering cases synthetically.
- **The prompt is smaller but not small enough.** Compression took the prompt
  from `19,312` to `10,575` (`-45%`) with the same quality. The remaining
  tokens are mostly the source text and the term references the model needs.

## Decision

The frozen gate rule said a configuration becomes the default only when every
gate passes. `G4` was the best measured configuration (`-90%` completion,
`en->zh` p95 `1.67 s`, full quality) but the prompt-ratio gate failed, so this
change did **not** flip a production default: `en_zh_soft_all` and
`post_verify_repair` stayed opt-in constructor switches, and `en->zh` kept its
`omit` thinking default. The compressed prompt and the exact-only
translation-prompt knowledge gate are unconditional improvements and ship in
this change.

The follow-up decision was taken by the owner after the [2026-12-14
same-thinking run on real channel posts and long
manuscripts](same-model-g4-channel-and-long-20261214.md): the single
`prompt_ratio <= 1.60x Direct` veto is withdrawn (it compares the full
WuwaTerm prompt with a bare Direct prompt and no instruction-carrying prompt
can pass it; compression already took the prompt from `19,312` to `10,575`),
and the `G4` policy is the production default -- `en->zh` thinking `disabled`,
all-soft `en->zh` guidance and post-verify repair on. See that record for the
quantitative comparison and the defects it exposed.

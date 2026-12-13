# Same-Model Paired Evaluation: Direct `deepseek-v4.1-flash` vs WuwaTerm (`2026-12-13`)

This record measures what WuwaTerm's dictionary-first locking, contextual term references, and companion knowledge base change when both arms call the exact same language model (`deepseek-v4.1-flash`) with matched `temperature=0` and matched reasoning settings.

## Setup and Reproducibility

| Parameter | Value |
| --- | --- |
| Date | `2026-12-13` |
| Core revision | `v0.22.0` release line (`main` commit `fdb4b696`, native Rust text kernel `wuwaterm_text_kernel 0.1.0` active) |
| Harness | [`scripts/eval_vs_direct.py`](../../scripts/eval_vs_direct.py) (with production `en_zh_protocol=True` and non-aborting per-sample failure accounting) |
| Dataset | [`tests/fixtures/eval-vs-direct-v1.json`](../../tests/fixtures/eval-vs-direct-v1.json) — 48 frozen samples (24 `zh->en`, 24 `en->zh`; 6 categories × 8 samples) |
| Terminology DB (`terms.db`) | Game data `3.8.0` (`resource_version 3.8.9`, changelist `9436312`, upstream commit `a96f6c6e87717d528a340de37374d9fc5a5ba563`), `13,083` entries, revision `d52ce7945c398adf4f9a78a15ec22f22d5b987933f3b6af28aa5687f67fe0e7b` |
| Companion KB (`knowledge.db`) | Revision `8a87387c776102ad18c9a2f0e020180cd5749e5f768f0f7a48b903577f460662` (`status.available=True`, `retrieval_mode="auto"`, injected background candidates on `11/48` samples) |
| Model | `deepseek-v4.1-flash` (OpenAI-compatible `/chat/completions`, `temperature=0`) |
| Reasoning parity | `zh->en`: `thinking={"type": "disabled"}` on both arms; `en->zh`: omitted (provider default reasoning active) on both arms |
| Request budget & seed | `--max-requests 200 --seed 20261213` (`96` total HTTP requests: `48` direct + `48` WuwaTerm; `96/96` HTTP `200`, `0` retries; wall clock `308.32 s`) |

Reproduce against any OpenAI-compatible endpoint serving `deepseek-v4.1-flash` and local `3.8.0` databases:

```bash
export WUWATERM_OPENAI_API_KEY="<your-api-key>"
python scripts/eval_vs_direct.py \
  --dataset tests/fixtures/eval-vs-direct-v1.json \
  --db /path/to/terms.db \
  --knowledge-db /path/to/knowledge.db \
  --base-url https://your-openai-compatible-endpoint/v1 \
  --model deepseek-v4.1-flash \
  --max-requests 200 \
  --seed 20261213 \
  --json-out /tmp/eval-report.json \
  --md-out /tmp/eval-report.md
```

### Harness Notes from This Run

1. **Production `en->zh` protocol alignment**: `wuwaterm_api/app.py` builds its production `SentenceTranslator` with `en_zh_protocol=True`, which instructs the model to copy opaque lock placeholders (`__WUWA_TERM_...__`) verbatim instead of substituting Chinese text directly. `scripts/eval_vs_direct.py` previously omitted `en_zh_protocol=True`; fixing that aligned the `wuwaterm_default` arm with production.
2. **Per-sample failure accounting**: `scripts/eval_vs_direct.py` previously aborted the entire run on a single `outcome.failed` sample. It now records per-sample failures (`failed`, `error_code`, `failed_samples`, `failure_rate`) and scores failed samples as `0` expected-term hits and `structure_pass=False` while keeping `--max-requests` fail-closed.

## Headline Results (All 48 Samples)

| Metric | Direct Baseline | WuwaTerm Default | Delta (WuwaTerm − Direct) |
| --- | ---: | ---: | ---: |
| `review-v2` term accuracy | `81.48%` (`110/135`) | `96.15%` (`125/130` on 46 succeeded) | `+14.67 pp` |
| Expected term hit rate (all 48 samples) | `81.67%` (`98/120`) | `95.83%` (`115/120`) | `+14.16 pp` |
| Expected term hit rate (succeeded samples only) | `81.67%` (`98/120`, 48/48) | `100.00%` (`115/115`, 46/46) | `+18.33 pp` |
| Forbidden term hit rate (false lock / leakage) | `0.00%` (`0/14`) | `0.00%` (`0/14`) | `0.00 pp` |
| Structure pass rate (tags, numbers, paragraphs) | `100.00%` (`48/48`) | `95.83%` (`46/48`; `46/46` on succeeded) | `-4.17 pp` |
| Failed samples (`llm_unavailable`) | `0 / 48` (`0.00%`) | `2 / 48` (`4.17%`) | `+2` |
| HTTP requests (retries) | `48` (`0` retries) | `48` (`0` retries) | `0` |
| Prompt tokens | `3,790` | `19,312` | `+15,522` (`5.10×`) |
| Completion tokens (incl. reasoning) | `6,983` (`5,629` reasoning) | `13,263` (`11,430` reasoning) | `+6,280` (`1.90×`) |
| Total tokens | `10,773` | `32,575` | `+21,802` (`3.02×`) |
| E2E latency p50 / p95 (ms) | `1,988.9` / `4,832.6` | `1,951.9` / `10,869.9` | `-37.0 ms` (p50) / `+6,037.3 ms` (p95) |
| Paired outcomes (WuwaTerm vs Direct) | — | **12 wins / 2 losses / 34 ties** | `+10` net wins |

<sub>Percentage-point (`pp`) deltas in the table above are computed directly from the harness's 4-decimal rounded rates (for example, `95.83% − 81.67% = +14.16 pp`, whereas rounding the unrounded fraction `17/120` gives `+14.17 pp`).</sub>

What the numbers establish:

- **Terminology precision**: Whenever WuwaTerm returned a translation (`46/48` samples), it hit **100% (`115/115`)** of the frozen expected official terms with **0% (`0/14`)** false locks on negative and non-domain sentences. Direct `deepseek-v4.1-flash` missed `22/120` expected terms (`81.67%`), mostly through pinyin/literal guesses (`今汐 -> Jinxi`, `椿 -> Tsubaki`, `凝夜白霜 -> Frost of the Frozen Night`, `纹秋 -> Wenqiu`, `谐度破坏 -> 调谐断裂`) or leaving English names untranslated in `en->zh` (`Roccia`, `Ciaccona`, `Rinascita`, `Lupa`, `Cantarella`, `Hsin`, `Echo`).
- **Real failure cost (`2/48` `en->zh` fail-closed errors)**: Both WuwaTerm losses (`en-zh-lore-04` and `en-zh-num-02`) occurred when the model response omitted the locked `en->zh` opaque `__WUWA_TERM_...__` token. `LockedSentence.restore()` rejected both responses with `detail=missing_placeholder` (`expected=1, actual=0`), and Core currently does not perform a corrective retry for `missing_placeholder`. Those 2 failures account for all `5` missed expected terms (`115/120`) and both structure-check failures (`46/48`) on the WuwaTerm arm.
- **Token and tail-latency trade-off**: Total token usage was `3.02×` Direct (`32,575` vs `10,773`). In `zh->en` (`thinking=disabled`), output tokens (`754` vs `766`) and E2E latency (`p50 1,412 ms` vs `1,508 ms`, `p95 1,970 ms` vs `1,987 ms`) matched Direct while prompt tokens rose `4.82×` (`7,730` vs `1,605`). In `en->zh` (`thinking=omit`, reasoning active), WuwaTerm recorded higher prompt tokens (`11,582` vs `2,185`), higher completion tokens (`12,509` vs `6,217`; `11,430` vs `5,629` reasoning tokens overall), and higher `en->zh` E2E p95 latency (`21.36 s` vs `5.73 s`; peak `25.41 s` on `en-zh-dlg-04`). The harness measures end-to-end client request latency rather than server-side reasoning vs network breakdown.

## Breakdown by Direction

| Direction | Arm | `review-v2` Term Acc | Expected Terms | Forbidden Hits | Structure Pass | Failed | Prompt / Completion / Total Tokens | E2E p50 / p95 (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `zh->en` | Direct Baseline | `79.45%` (`58/73`) | `80.95%` (`51/63`) | `0/7` (`0.0%`) | `24/24` (`100%`) | `0` | `1,605` / `766` / `2,371` | `1,507.8` / `1,986.6` |
| `zh->en` | WuwaTerm Default | `93.15%` (`68/73`) | `100.00%` (`63/63`) | `0/7` (`0.0%`) | `24/24` (`100%`) | `0` | `7,730` / `754` / `8,484` | `1,412.3` / `1,970.4` |
| `en->zh` | Direct Baseline | `83.87%` (`52/62`) | `82.46%` (`47/57`) | `0/7` (`0.0%`) | `24/24` (`100%`) | `0` | `2,185` / `6,217` / `8,402` | `3,381.9` / `5,731.3` |
| `en->zh` | WuwaTerm Default | `100.00%` (`57/57`) | `91.23%` (`52/57`) | `0/7` (`0.0%`) | `22/24` (`91.67%`) | `2` | `11,582` / `12,509` / `24,091` | `3,492.3` / `21,360.5` |

Note on the `5` `needs_review` findings under WuwaTerm `zh->en` (`68/73` in `review-v2` despite `63/63` expected terms):
- `zh-en-gen-01` (`树叶 -> leaves`) and `zh-en-lore-03` (`回声 -> echoes`) are ordinary non-domain nouns that collide with dictionary entries (`树叶 = Leaf`, `回声 = Convergent`); both arms translated them naturally as ordinary English words, and `review-v2` flags both arms identically.
- `zh-en-lore-01` (`今州`, `令尹`, `岁主`) produced all three official terms (`Jinzhou`, `Magistrate`, `Sentinel`) verbatim in `"Jinhsi, Magistrate of Jinzhou, ... Sentinel Jué"`, but English appositive reordering (`今州令尹今汐` -> `Jinhsi, Magistrate of Jinzhou`) placed `Magistrate` and `Jinzhou` after `Jinhsi`, outside `review-v2`'s monotonic span matcher.

## Breakdown by Category (8 Samples Each)

| Category | Direct Expected | WuwaTerm Expected | Direct `review-v2` | WuwaTerm `review-v2` | Direct / WuwaTerm Forbidden | Direct / WuwaTerm Structure | Direct / WuwaTerm Failed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `official_terms` | `82.35%` (`28/34`) | `100.00%` (`34/34`) | `82.86%` | `100.00%` | `0/0` / `0/0` | `8/8` / `8/8` | `0` / `0` |
| `single_char_disambiguation` | `66.67%` (`8/12`) | `100.00%` (`12/12`) | `75.00%` | `100.00%` | `0/4` / `0/4` | `8/8` / `8/8` | `0` / `0` |
| `polysemy_and_lore` | `80.95%` (`17/21`) | `85.71%` (`18/21`) | `72.00%` | `81.82%` | `0/2` / `0/2` | `8/8` / `7/8` | `0` / `1` |
| `numbers_and_tags` | `84.62%` (`11/13`) | `84.62%` (`11/13`) | `88.89%` | `100.00%` | `0/0` / `0/0` | `8/8` / `7/8` | `0` / `1` |
| `long_dialogue_consistency` | `85.00%` (`34/40`) | `100.00%` (`40/40`) | `86.36%` | `100.00%` | `0/0` / `0/0` | `8/8` / `8/8` | `0` / `0` |
| `general_non_domain` | N/A (`0/0`) | N/A (`0/0`) | `0.00%` (`0/1`)* | `0.00%` (`0/1`)* | `0/8` / `0/8` | `8/8` / `8/8` | `0` / `0` |

<sub>*In `general_non_domain`, the single `review-v2` item evaluated across 8 samples is the ordinary noun `树叶` in `zh-en-gen-01` (translated as `leaves` by both arms).</sub>

## Representative Paired Examples

### 1. Official Terms (`zh->en`) — `zh-en-term-03` (WuwaTerm win)

- **Source**: `忌炎装备纹秋后施放变奏技能，随后切换吟霖触发彻空冥雷套装效果。`
- **Direct baseline (`2/5`)**: `After Jiyan equips Wenqiu and casts his Variation skill, switch to Yinlin to trigger the Celestial Thunder set effect.`
- **WuwaTerm (`5/5`)**: `After Jiyan equips Autumntrace and casts Intro Skill, switch to Yinlin to trigger the Void Thunder set effect.`

### 2. Lore and Multi-Entity Names (`zh->en`) — `zh-en-lore-01` (WuwaTerm win)

- **Source**: `今州令尹今汐与老师长离一同前往乘霄山，调查岁主岁光的共鸣异常。`
- **Direct baseline (`2/4`)**: `Today, Jinzhou Magistrate Jinxi and her teacher Changli went together to Chengxiao Mountain to investigate the resonance anomaly of the Guardian Suiguang.`
- **WuwaTerm (`4/4`)**: `Jinhsi, Magistrate of Jinzhou, went with her Teacher Changli to Mt. Firmament to investigate the Resonance anomaly of the Sentinel Jué.`

### 3. Single-Character Disambiguation (`zh->en` & `en->zh`)

- **Positive (`zh-en-schar-01`, WuwaTerm win)** — `椿在黑海岸的花园里等待漂泊者归来，并演示了她的共鸣技能。`
  - Direct (`3/4`): `Tsubaki waited in the garden on the Black Shores for the Rover to return, and demonstrated her Resonance Skill.`
  - WuwaTerm (`4/4`): `Camellya waits in the garden at The Black Shores for Rover to return, and demonstrated her Resonance Skill.`
- **Positive (`en-zh-schar-03`, WuwaTerm win)** — `Hsin adjusted her Echo loadout before entering the simulation training room.`
  - Direct (`0/2`): `Hsin 在进入模拟训练室前调整了她的 Echo 配装。`
  - WuwaTerm (`2/2`): `进入模拟训练室前，心调整了自己的声骸配置。`
- **Negative (`zh-en-schar-02`, tie, 0 false locks)** — `清明前后刚采摘的香椿嫩芽拌豆腐十分爽口，做菜时只要用心掌握火候就行。`
  - Direct: `Around Qingming, freshly picked tender toon shoots mixed with tofu are very refreshing; when cooking, you just need to carefully master the heat.`
  - WuwaTerm: `Tender toona sprouts picked around Qingming mixed with tofu are very refreshing; when cooking, you just need to carefully control the heat.`

### 4. Multi-Turn Dialogue (`en->zh`) — `en-zh-dlg-04` (WuwaTerm win, with tail-latency cost)

- **Source**:
  `Roccia: Ciaccona left a fresh melody note near the stage in Rinascita.`
  `Lupa: Keep it safe until Cantarella finishes reviewing the guest list.`
- **Direct baseline (`0/5`, `5.88 s`)**:
  `Roccia：Ciaccona在Rinascita的舞台附近留下了一张新的旋律便笺。`
  `Lupa：在Cantarella审阅完宾客名单之前，请妥善保管它。`
- **WuwaTerm (`5/5`, `25.41 s`)**:
  `洛可可：夏空在黎那汐塔的舞台附近留下了一个新的旋律音符。`
  `露帕：在坎特蕾拉核对完宾客名单之前，先把它保管好。`

### 5. Inline Markup and Fail-Closed Placeholder Loss (`zh->en` win vs `en->zh` loss)

- **`zh-en-num-03` (WuwaTerm win)** — `装备<color=#4FC3F7>凝夜白霜</color>5件套时，冷凝伤害提升10%，持续15秒，最多叠加3层。`
  - Direct (`0/1`, tag preserved): `When equipped with the 5-piece set of <color=#4FC3F7>Frost of the Frozen Night</color>, Glacio DMG is increased by 10% for 15 seconds, stacking up to 3 times.`
  - WuwaTerm (`1/1`, tag preserved): `When equipped with the 5-piece <color=#4FC3F7>Freezing Frost</color> set, Glacio DMG is increased by 10% for 15 seconds, stacking up to 3 times.`
- **`en-zh-num-02` (WuwaTerm loss — fail-closed `missing_placeholder`)** — `<color=#9C27B0>Yinlin</color> boosts Outro Skill scaling by 42%, costs {0} energy, and cuts delay by -1.5s.`
  - Direct (`1/2`, structure pass): `<color=#9C27B0>Yinlin</color>使延奏技能倍率提升42%，消耗{0}点能量，并将延迟减少-1.5秒。` (left `Yinlin` untranslated, kept `{0}`, `<color>`, `-1.5`)
  - WuwaTerm (`failed`, `error_code=llm_unavailable`): locked `Outro Skill` as `__WUWA_TERM_..._0000__`; the model omitted the opaque token, causing `LockedSentence.restore()` to fail closed with `missing_placeholder`.
- **`en-zh-lore-04` (WuwaTerm loss — fail-closed `missing_placeholder`)** — `Cantarella and Mortefi compared historical resonance logs collected across Rinascita.`
  - Direct (`3/3`, structure pass): `坎特蕾拉和莫特斐比较了在黎那汐塔各地收集的历史共鸣日志。`
  - WuwaTerm (`failed`, `error_code=llm_unavailable`): locked `Rinascita` as `__WUWA_TERM_..._0000__`; rejected on `missing_placeholder`.

## Follow-Up Hypotheses to Test

1. **Bounded corrective retry (or softer reference handling) for `en->zh` `missing_placeholder`**: `en->zh` succeeded on `22/24` samples with `100%` term accuracy, and both failures were isolated `missing_placeholder` rejections (`expected=1, actual=0`). Adding a bounded corrective retry — or evaluating contextual references instead of opaque placeholder locking for single-lock `en->zh` sentences — is a candidate hypothesis to test in a follow-up live run to measure whether it lowers the `4.17%` failure rate without weakening term integrity.
2. **`en->zh` reasoning effort / thinking policy under rich prompts**: `en->zh` currently leaves thinking omitted (`omit`), where WuwaTerm recorded `11,430` vs `5,629` reasoning tokens overall and `en->zh` E2E p95 of `21.36 s` vs `5.73 s` direct. Comparing `en->zh` with bounded effort (`low`) vs `disabled` is a follow-up experiment to measure the actual trade-off between term accuracy, failure rate, token cost, and E2E tail latency.

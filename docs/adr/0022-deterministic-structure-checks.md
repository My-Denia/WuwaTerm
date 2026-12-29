# ADR 0022: Deterministic structure checks are a separate review track

- Status: Accepted (contract and engine)
- Date: 2026-11-26
- Related: `MY-490`, `MY-504`, `MY-515`,
  [ADR 0018](0018-semantic-review.md),
  [segmentation-v1](../segmentation-v1.md)

## Problem

Some translation breaks are mechanical: a number that changed or went
missing, a placeholder or markup tag that was dropped or translated, two
paragraphs merged into one, a segment left untranslated. `POST /v1/reviews`
checks official dictionary terms only, so it passes all of these.
`POST /v1/semantic-reviews` can notice some of them, but it is a model call:
it costs one, its findings are not reproducible, and it is experimental and off
by default.

These breaks can be found without a model, every time, for free. Adding them to
the `/v1/reviews` response would change a document clients already store under
exact key sets: manuscript v4 saves review reports, and its readers reject a
finding whose key set differs from the published one.

## Decision

Layer 1 deterministic structure checks are a third, separate track:
`POST /v1/structure-checks` with `check_version: "structure-check-v1"`.

1. **Separate tracks.** `/v1/reviews` and `/v1/semantic-reviews` do not change:
   not their requests, not their responses, not their bytes. A test pins the
   `/v1/reviews` schemas and response bytes to what main served before this
   endpoint. A client that wants structure findings calls this endpoint as
   well.
2. **Deterministic and stateless.** No model, no storage, no network. The same
   segments always produce the same findings. Nothing is written into a
   manuscript format; the client decides what to show.
3. **Always listed.** `GET /v1/capabilities` lists `structure-check-v1`
   whether or not a model is configured, because the checks need none. A server
   that does not list it answers 404 on the path; a client then hides the
   feature.
4. **Layer 1 wins an overlap.** Where a model finding and a structure finding
   describe the same break, clients show the structure finding: it is
   reproducible.

## Contract

The request and response shapes are published in `docs/api/openapi.json`. This
section records the rules a schema cannot express.

### Request

- `check_version` is required and is `structure-check-v1`.
- `segments`: 1 to 64 already-paired segments. Each has `source`, `target`,
  and an optional `segment_id` (`^[A-Za-z0-9._:-]{1,128}$`, unique within the
  request) that is echoed back.
- Each side is at most 2,000 Unicode scalars and all sides together at most
  20,000; past either limit the answer is `input_too_long` (422), the same
  answer `/v1/reviews` and `/v1/semantic-reviews` give. Any other malformed
  body is `invalid_request` (400): unknown keys at any level, a wrong
  `check_version`, no segments or more than 64, a repeated `segment_id`, an
  isolated surrogate. The operator's body limit (`WUWATERM_API_MAX_BODY_BYTES`,
  64 KiB by default) applies first (`payload_too_large`, 413), and Chinese text
  at the scalar limits is larger than that, so a client splits its batches by
  serialized request size, not by segment count alone.
- Scope `translate`, counted against the same per-device limit as
  `/v1/reviews`.

### Response

- `checks` lists what ran: `empty_target`, `numbers`, `placeholders`,
  `paragraphs`.
- `segments` has one entry per request segment, in request order, with its
  `index`, its `segment_id` (or null), its `findings`, `omitted_findings` and a
  `layout` of paragraph and non-blank line counts per side.
- A finding is `{rule_id, source_span, target_span}`. Spans are half-open
  Unicode scalar offsets into the side as submitted, before any normalization,
  with the exact text at that range.
- Findings are ordered by rule (`empty_target`, `paragraph_count_mismatch`,
  `line_count_mismatch`, `placeholder_missing`, `placeholder_unexpected`,
  `tag_unbalanced`, `number_missing`, `number_unexpected`) and then by offset.
  At most 16 per segment are returned; `omitted_findings` counts the rest, so a
  response holds at most 1,024 findings. A 1,024-finding response from a
  24 KB request measured 124 KB.

### Rules

- **Blank sides.** A source with no visible scalar (whitespace and invisible
  format characters such as U+200B only) yields no findings. A blank target for
  a non-blank source yields `empty_target` and nothing else, since every other
  check would restate it.
- **Paragraphs.** Paragraph regions are the segmentation-v1 ones (a blank line
  separates two), after `\r\n` and `\r` become `\n`. `paragraph_count_mismatch`
  when the paragraph counts differ; otherwise `line_count_mismatch` when the
  counts of non-blank lines differ.
- **Placeholders and markup.** `{0}`, `{name}`, `{{name}}`, printf
  conversions such as `%s` and `%1$s`, tags such as `<color=Highlight>`,
  `</color>`, `<size=20>`, `<te href=123>`, and WuwaTerm's own opaque tokens.
  A gender switch such as `{Male=him;Female=her}` is compared by its keys only,
  because its values are translated. Each source token the target lacks is
  `placeholder_missing`; each target token the source lacks is
  `placeholder_unexpected`. When both sides carry the same tokens and the
  source tags nest correctly, target tags that do not nest are
  `tag_unbalanced`.
- **Numbers.** Only Arabic-digit numbers are reported. Both sides are read in
  NFKC, digits of any script count as ASCII digits, and characters inside
  placeholders, markup tags, and client-side `{Cus:<Kind>,…}` template
  directives (such as `{Cus:Sap,S=stack P=stacks SapTag=0}`) are not read;
  this rule does not add `{Cus:…}` to placeholder matching, so
  space-containing `{Cus:…}` directives (all occurrences in the 3.7.8 corpus)
  are not treated as placeholders. `1,000` and `1000` are the same number,
  as are `1.50` and `1.5`. A digit number followed by `十百千万亿` or by
  `thousand`, `million` or `billion` (including compound Chinese scales such as
  `百万`, `千万` and `万亿`, while resolving unit words first so scaled units
  `千米`/`公里`/`km`, `千克`/`公斤`/`kg`, and `千瓦`/`kW` normalize against
  their base units and percentage/date markers such as `百分点`, `百分之`, and
  `十一月` stay out of bare scaling) reads as that
  multiple, and the scale is part of the number's value (Chinese text may
  touch the English word, as in `120 million下载`): `1.5万` matches
  `15,000` and `5 million` matches `500万`, while `5 million`, `5 billion` and
  `5` differ. A scale word or Chinese unit numeral bound to a digit number is
  not also read as a standalone word excuse. A trailing scale and unit joined
  to a preceding bare number by an unambiguous two-endpoint non-descending
  range mark (`-`, `–`, `—`, `~`, `〜`, `至`, `到`, `to`, optionally repeating
  a matching currency symbol such as `$550–$600 million`) with no adjacent
  range/slash link on either side apply together to both numbers (without
  overwriting an explicit unit or scale already on the left number), so
  `550–600 million` matches `5.5亿至6亿`, `5–6万` matches `5万至6万`, and
  `5–10 km` carries both `×1,000` and metres onto `5`; ratios (`1/10万`), comma
  lists, dotted versions, multi-part chains (`1-2-3`, `1–2万–3万`), and
  cross-scale ranges (`8000–1.5万`) do not share a scale. A source number the
  target does not account for is
  `number_missing`; a target number the source does not account for is
  `number_unexpected`.
- **Numeric facts.** Two numbers of one value only account for each other
  when they can be the same fact:
  - A percentage (`50%`, `50％`, `50 percent`, `百分之50`) or a multiplier
    (`1.5倍`, `1.5x`, `1.5×`, `2-fold`) is one on both sides: `50%` and `50`
    do not match. `3 times` and `×100` read as a multiplier or as a plain
    count, so `3次` matches `3 times` and `100星声` matches `Astrite ×100`. A
    bare number joined to the next one by a range or list mark takes its
    unit: `30-45%` matches `30%-45%`, and `50/60/70%` matches `50%/60%/70%`.
  - An explicit sign written on both sides agrees: `+20%` and `−20%` do not
    match. `-`, `−` (U+2212) and `–` (U+2013) are minus signs; the em dash
    never is. A dash after a digit, a percent sign or a unit joins a range
    (`100-150`, `100–150`, `3秒-5秒`, `2025-05-22`), after a word it joins a
    compound (`Type-2`), and after an all-capitals stat name it is a sign
    (`ATK-20%`).
  - An explicit comparison written on both sides points the same way:
    `大于`, `超过`, `不低于`, `至少`, `≥`, `>`, `more than`, `at least`,
    `over`, `above`, a trailing `以上` or `or more` against `小于`, `低于`,
    `不超过`, `最多`, `≤`, `<`, `less than`, `at most`, `under`, `below`,
    `up to`, a trailing `以下`, `以内` or `or less`. A leading word sits right
    before the number, with only spaces or tags between them; a trailing one
    follows the number and its unit, with at most one classifier or word
    between (`3层以上`, `3 stacks or more`), and is not followed by another
    number even across markup tags (`3 turns and below 50%` and
    `3 turns and below <color=Red>50%</color>` both give `below` to `50%`). Strictness is not compared:
    `大于` matches `at least`.
  - Units written on both sides agree: `秒`/`s`/`sec`, `分钟`/`min`,
    `小时`/`h`, `米`/`meter` (with `千米`/`公里`/`km`/`kilometer` normalized to
    metres ×1,000), `克`/`g`/`gram` (with `千克`/`公斤`/`kg`/`kilogram`
    normalized to grams ×1,000), `瓦`/`W`/`watt` (with `千瓦`/`kW`/`kilowatt`
    normalized to watts ×1,000), and `瓦时`/`Wh` (with `千瓦时`/`kWh`
    normalized to watt-hours ×1,000, distinct from watts); a bare `m` reads as
    metres or minutes. `20秒` does not match `20m`, `5千米` matches both `5 km`
    and `5000米`, and `5千克` matches both `5 kg` and `5000克`.

  A sign, unit or comparison written on one side only never decides
  anything: dropping `至少` or writing `+20%` for `提高20%` is a translation
  choice. Among numbers of one value, as many pairs are made as their facts
  allow (a maximum matching), so an unsigned `20%` is never spent on the
  wrong `+20%`. A value written more than eight different ways on one side
  is matched by value alone.
- **Build markers.** Resonance Chain and refinement markers are one fact
  each: `S0R1`, `C0R1` (C reads as S), `S6 R5`, `S6`, `R1`, `0+1`, `3+1`,
  `6链`, `0链1精` and `0链1专` (also `鏈`, `專`). Two markers match only
  when both the chain and the refinement agree. `S0R1` matches `0链1精`,
  `0鏈1專` and `0+1`. `S1R0`, `S0R5` and `S0` differ. A marker the other side spells out as plain numbers (`S3R1`
  as `Sequence 3, Refinement 1`) is accounted for by those numbers. `N+M` is
  a marker only for chain 0 to 6 and refinement 1 to 5 standing alone, so
  `1+1=2`, `3+1+1`, `5+1倍`, `5+1x`, `5+1X` and `1+2×3` stay arithmetic.
- **Spans of number findings.** A number finding's span covers the number as
  written: an explicit sign, an attached scale suffix, percent sign, multiplier
  or unit, and a comparison word, as far as they are contiguous text outside
  markup (`+20%`, `5 million`, `5万`, `大于 150%`, `less than 150%`, `S0R1`,
  `3+1`). A scale, unit or comparison read across a tag
  (`<color=Red>1.1</color>倍`) still counts but stays out of the span.
- **What is not checked.** Which number goes with which attribute: `攻击力
  20%，暴击率 10%` translated as `ATK 10%, CRIT Rate 20%` raises nothing.
  The two sides name attributes in different words and orders, and natural
  translations reorder them freely, so pairing numbers by position or by
  neighbouring words would raise a false alarm on every reordered sentence.
  This is left to Layer 2 semantic review.
- **What never raises a number finding.** Chinese numerals (`三`, `二〇二四`,
  `百分之五十`), `上半` and `下半` (1 and 2, for `Phase 1` and `Phase 2`),
  spelled English numbers (`twenty-one`, `two hundred and five`,
  `twice`, `triple`), English month names (`November` for `11月`), list labels
  at the start of a line (`1.`, `2)`, `(3)`, `4、`), compatibility numerals
  (`①`, `²`, `½`, `Ⅳ`), the `:00` following a clock hour (a label such as
  `剩余：0` keeps its count), digits immediately
  preceded by an ASCII letter (`SOL3`, `T-G0NG`) unless the letter is a
  standalone `x`/`X` multiplier prefix (`Kernel x2`) or the digits carry an
  attached percent/unit (`HP50%`), and standalone uppercase ASCII Roman
  numerals 1–39 (`II`, `IV`, `XXXIX`; `L`/`C`/`D`/`M` are excluded, and a bare
  `I` followed by English prose such as `I have` or `I'm` is skipped as a
  pronoun) are never reported. They
  only account for a digit number of the same value on the other side, and
  they do so whatever its facts. The fullwidth comma `，` separates list
  items, so `100，200` is two numbers, and an ASCII `100,200` also matches the
  list `100、200`.
- **A lone bare `1` in Chinese.** Bare means written exactly `1` (fullwidth
  `１` included), with no percent sign, multiplier, scale, unit, sign or
  comparison; `01` and `1.0` are not bare. Such a `1` is not reported on its own
  when its text has Han characters outside markup and the other text has none:
  English writes `a`, or nothing, for `1个`, `1次` and `1层`. It is still
  reported when the other side has a number or build marker nothing accounts
  for, so `1→3` raises `number_missing` and `number_unexpected` as before. A `1`
  in a text without Han characters, or in a pair where both texts have them, is
  reported as before. What now goes unreported: a `1` that was simply dropped,
  an ordinal, label or month included (`第1层`, `阶段1`, `1月`), and a `1`
  rewritten as a spelled number (`1个` as `two` or `a hundred`), since a spelled
  number is never reported.

## Consequences

- Without a model, `GET /v1/capabilities` now answers
  `["ambiguous-mention-v1", "structure-check-v1"]`. ADR 0018's sentence that it
  "lists nothing" describes the state before either feature. The Web client at
  `contracts/web-ref.txt` keeps only the capability names it knows, and the
  Windows client at `contracts/windows-ref.txt` keeps unknown names, so neither
  changes behaviour.
- The number rule is lenient on purpose. A number that a Chinese numeral, a
  spelled word or a list label on the other side could account for is not
  reported, even when that word meant something else. A false alarm on every
  `三个`/`3` pair would teach users to ignore the check. For the same reason a
  lone bare `1` in a Chinese text checked against one without Han characters is
  not reported.
- The numeric facts (MY-504) add no rule id, no check name and no field:
  they still answer `number_missing` and `number_unexpected`, so the Web and
  Windows allow-lists of `STRUCTURE_RULES` and `STRUCTURE_CHECKS` accept
  every response. What changed for a client is where a number finding fires
  and that its span now includes the sign, unit and comparison written with
  the number.
- Web ([WuwaTerm-Web #68](https://github.com/My-Denia/WuwaTerm-Web/pull/68),
  `ae5b396`) and Windows
  ([WuwaTerm-Windows #53](https://github.com/My-Denia/WuwaTerm-Windows/pull/53),
  `b50abdd`) call the endpoint on their main branches. Web `v0.4.5` and
  Windows `v0.6.6`, the latest releases, were cut before either change.

## Measured false alarms and misses (MY-504, MY-515)

`python scripts/eval_structure_checks.py` *(retired offline harness; see
[docs/eval/README.md](../eval/README.md) and git tag `v0.19.0`)* measures the
number rule offline with no model call. Numbers below cover both the initial
numeric-facts rollout (MY-504) and the subsequent false-alarm reduction and
boundary fixes (MY-515).

- **Fixture.** `tests/fixtures/structure-numeric-facts.json` holds 109
  hand-written guide, announcement, skill and story pairs, labelled before the
  rules they measure were implemented (MY-785 below is the exception): the
  original 96 pairs from MY-504 (57
  natural translations including 27 hard negatives, 36 pairs with one injected
  error each, and 3 attribution swaps) plus 11 synthetic pairs for `{Cus:Sap,…}`
  masking, ASCII letter-glued digits (`SOL3`, `T-G0NG`, `HP50%`, `Kernel x2`),
  `5+1x` arithmetic, tagged trailing comparison lookahead, and uppercase ASCII
  Roman numerals with pronoun `I` protection (7 hard negatives and 4 positives),
  and 2 hard negatives for the lone bare `1` (MY-785, below).
  Every case runs in both directions. A positive counts as found only when a
  number finding overlaps the injected error.

  | | Before MY-504 (`fe4555f`, 96 cases) | After MY-504 (`1550de7`, 108 cases) | Current (109 cases) |
  |---|---|---|---|
  | False alarms on natural pairs | 2 / 114 (1.8%) | 14 / 128 (10.9%; 0 / 114 on original 96) | 0 / 132 (0%) |
  | Missed errors | 48 / 72 (66.7%) | 2 / 82 (2.4%; 0 / 72 on original 96) | 0 / 80 (0%) |
  | Attribution swaps found (not claimed) | 0 / 6 | 0 / 6 | 0 / 6 |

  In MY-504, the two earlier false alarms were the month name in `11月26日` /
  `November 26`; its labels were committed before any rule, though the fixture
  was not blind (two adjustments followed from its first run: any-digit lettered
  build markers and month names). The 12 cases added for MY-515 were committed
  before the rule changes; all 7 new negatives failed on `1550de7`, along with
  the `{Cus:Sap,…}` leakage positive where `SapTag=1` excused a missing `1`.
  All 96 original cases remain 0 / 114 false alarms and 72 / 72 detections.
  When a lone bare `1` in Chinese stopped being reported (MY-785), the pairs
  of `E37` and `E40`, each a `1` the English left out, became hard negatives
  (`N65`, `N66`). `E37` now holds a `1` turned into `3`, which must still be
  found. `E40` is gone: an English `1` missing from the Chinese is `E41` run
  backwards.
- **Official corpus.** With `--textmap-root data/wutheringdata/Textmaps`, the
  27,385 zh-Hans/en pairs of the official game text (data `9218d61`, 3.7.8)
  that hold a digit are read in both directions.
  - **MY-504 (`fe4555f` → `1550de7`).** Flagged pairs went from 2,337 to 2,270
    per direction: 75 stopped being flagged (63 `N月` dates and 12
    birthday-month labels `1`/`Jan` to `12`/`Dec`), and 8 were newly flagged,
    each a real difference in the official text (`热熔伤害提升10%` against
    `Gain 10 Fusion DMG Bonus` in four items, `0%` against `0`/`0.0` in two,
    `0` against `0%`, and `+0.02` against `0.02%`).
  - **MY-515 (`1550de7` → current).** Flagged pairs dropped from 2,270 to 990
    per direction (−56.4%: 1,282 cleared, 2 newly flagged), and total number
    findings dropped from 2,863 to 1,291 per direction (−1,572 net: 1,580
    removed, 8 added across 8 keys). Every one of the 8 added findings is a
    Chinese `1` or `0` previously excused by a leaked `SapTag=N` argument
    inside `{Cus:Sap,…}`: 1 direct numeric difference
    (`ResonantChain_31035_Attributes`, fixed digits vs placeholders), while the
    other 7 are new false alarms: the English renders the `1` or `0` implicitly
    (`a stack`, `a wave`, `no Divine Voice`), and they passed before only
    because a leaked `SapTag=N` excused them by accident
    (`RogueBuffPool_335101_BuffDesc` and `RogueResSynergyDesc_1001002_1` newly
    flagged, plus 5 already-flagged keys whose leaked `SapTag` findings were
    replaced). The script prints counts and
    identifiers only; no corpus text is written anywhere.
  - **Lone bare `1` (MY-785).** Data `fb2fb23` (4.0.0), 240,839 distinct
    zh-Hans/en pairs. These figures apply the rule to the previous kernel's
    findings: a simulation, not a run of the new one. On single sentences, on
    a half not used to design the rule, number findings per direction go from
    718 to 584 and flagged pairs from 496 to 387; of 240 hand-labelled
    findings from the other half, 47 of 122 false alarms and 4 of 118 real
    mismatches go away. On segments as the product pairs them (at most 1,800
    characters on the longer side), findings per segment go from 0.111 to
    0.094. With one error injected into 300 samples per cell:

    | zh→en / en→zh | Segment, before | Segment, after | Sentence, before | Sentence, after |
    |---|---|---|---|---|
    | A dropped bare `1` found | 43.3% / 20.0% | 2.3% / 20.0% | 86.0% / 78.3% | 1.0% / 78.3% |
    | `1→N` still raising `number_missing` | 40.0% / 14.3% | 36.3% / 14.3% | 87.3% / 76.7% | 87.0% / 76.7% |

    On a segment, `number_missing` was already often lost for `1→N` before
    this change, because something else there accounts for the `1`.
- **Time.** The slowest of 23 adversarial pairs with both sides at 2,000
  scalars (including `{Cus:Sap,…}` templates, uppercase ASCII Roman numerals,
  letter-glued digits, signs, percents, build markers, comparison words, units,
  ranges, tags, many ways of writing one value, and long digit runs) took
  12.23 ms on Python 3.11 (best of 5) on the development machine, with the
  three new pattern pairs each under 7 ms. The test suite bounds each at
  100 ms, to catch a superlinear path without failing on a slow shared runner.

## Evidence

- `src/wuwaterm/structural_checks.py` (`check_segment_structure`)
- `src/wuwaterm/application.py` (`check_structure`, `service_capabilities`)
- `src/wuwaterm_api/app.py` (`POST /v1/structure-checks`)
- `tests/test_structural_checks.py`, `tests/test_api_structure_checks.py`
- `scripts/eval_structure_checks.py` and `tests/test_eval_structure_checks.py`
  *(retired offline harness; see [docs/eval/README.md](../eval/README.md) and
  git tag `v0.19.0`)*, `tests/fixtures/structure-numeric-facts.json`

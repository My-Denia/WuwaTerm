# ADR 0017: Contextual term references on the model path

- Status: Accepted. Translation admission superseded by
  [ADR 0031](0031-unified-lexicon-and-conditional-glossary-translation.md).
- Date: 2026-11-08
- Amends: [ADR 0006](0006-dictionary-first-before-llm.md) steps 3–4 for the
  model path. Exact lookup, the no-model path, whole-input lookup and review are
  unchanged.

## What the placeholder design solved

[ADR 0006](0006-dictionary-first-before-llm.md) replaced every dictionary
surface in the source text with an opaque `__WUWA_TERM_...__` token before the
model saw it, and restored the official term verbatim afterwards. That decision
solved a real problem: a model could not paraphrase, mistranslate or invent an
official name, and broken output failed closed instead of shipping a wrong
term. It is why `/tr Jinhsi` and a sentence containing `今汐` both preserve the
official pair, and why a dropped token returns an error rather than a guess.

## Why it changed

A forced token hides the very word that decides the meaning, and fixes the
target word form before the sentence exists:

- `Encore! The crowd cheered for another song.` matched the resonator `安可`
  and became a character name. `白芷` (a herb), `椿` (a tree or a plant name),
  `秋水` (autumn water) and `散华` have the same shape.
- P22, a real saved API response, read `You said before that Resonator can
  activate ...` because the Chinese `共鸣者` had no number and `restore`
  substituted singular `Resonator`; `三位共鸣者` would produce
  `three Resonator`, and no article could be chosen for `Echo` because the
  article precedes a token whose expansion the model cannot see.
- The owner ruling of 2026-11-09 is to use terms as references and let the
  sentence decide, not to keep adding per-word exceptions (MY-18).

Recorded evidence: the MY-18 and MY-16 descriptions and comments, the P22
archive note referenced there, and a real-model probe of this decision on
2026-11-08. With Gemini 4 Argon, P22 produced `Resonators` with no article
error, `Encore!` in prose produced 返场, a paragraph with both meanings produced
安可 and 返场, `白芷` in a prescription produced "angelica root", and `欢迎椿`
produced Camellya. With DeepSeek V4.1 Flash the same P22 plural was correct and
the mixed paragraph separated the two meanings, but the standalone exclamation
still became 安可. The change removes the forced substitution, so that remaining
choice is the model's own and is visible to review; it is not a pre-lock error,
and the owner's ruling does not accept hiding it behind per-word exceptions or a
model swap.

## Decision

The model path keeps dictionary terms as **contextual references**:

1. Every term the sentence layer selects is passed to the model as
   `source = official (category)`, with instructions to use the official term
   when the word names an in-game concept, to translate its real meaning when
   the same surface is an ordinary word, a plant or medicine, and to apply each
   meaning separately when one surface occurs with two meanings. English output
   may carry the plural or article the sentence needs (`Resonators`, `Echoes`,
   `an Echo`).
2. Translating **into English**, every selected term is a reference, because
   number and articles cannot be chosen by a fixed substitution.
   Translating **into Chinese**, only name categories (`resonator`, `speaker`)
   are references; other terms keep the hard placeholder, so ordinary official
   nouns still cannot be paraphrased.
3. A single-character resonator name the narrow lock whitelist skips
   (`欢迎椿`, `院子里的椿`) is also offered as a reference unless an ordinary
   word covers the character (`香椿`, `臭椿`, `椿芽`, `春椿`, `椿木`, `椿皮`,
   `椿树`). A character that is also an everyday standalone noun keeps the
   narrow name rule: `心` (`Hsin`) is the 3.7 dictionary's other
   single-character resonator and also the ordinary word for heart, mind or
   core, so `心很重要` is neither referenced to the model nor reviewed. Review
   asks the same question before it reports a one-character finding, so the set
   the translator was given and the set review constrains cannot drift apart.
4. Deterministic paths are untouched: `lock_terms`/`_lock_terms` still produce
   placeholders, `restore()` is still strict for the locks it receives, the
   no-model path still substitutes official terms locally, and exact hits
   still never call a model. Structural markup placeholders remain mandatory.

## Consequences

- A contextual choice no longer fails with `missing_placeholder`; the model's
  sentence is accepted. Structured HTML still fails closed on structural drift.
- Term fidelity on the model path is carried by the prompt and by `review-v2`
  coverage reports, not by forced substitution. A term the model paraphrases is
  visible in review, not blocked in translation.
- The API `/v1` protocol, the `translate`/`review` response shapes, whole-input
  lookup, speaker-prefix resolution, the free-text exclusion lists and
  `review-v1`/`review-v2` judgments are unchanged.
- If a later regression shows terms drifting on the model path, the response is
  a coverage signal or a narrower reference set with evidence, not a return to
  unconditional substitution; the owner's 2026-11-09 ruling rejects per-word
  exceptions as the mechanism.

## Amendment: everyday standalone characters (2026-11-09)

Review asks the same single-character question as #3 before it reports a
finding; that alignment is the point of the amendment, not a new substitute.
The generalization in #3 was measured on the 3.7 official Chinese text map
before it shipped: of 13,605 `心` occurrences, 3,978 are not covered by an
ordinary word, but only 159 of those also sit in a name context. The compound
test alone would therefore have turned ordinary prose such as `心很重要` and
`她的心很痛` into resonator findings about `Hsin`, and into `心 -> Hsin` hints
the model could follow. The narrow context rule applies to `心` only; `椿`
keeps the widened reference admission this record describes. The plant
supplement covers seven surfaces (`香椿`, `臭椿`, `椿树`, `椿芽`, `春椿`,
`椿木`, `椿皮`); none of them occurs in the official 3.7 text map, so it
guards free user text, not official lines. This is a narrower reference and
reporting set with measured evidence, which the Consequences above name as the
permitted response, not a per-word exception to forced substitution.

## Candidate supplement: occurrence-scoped references (2026-11-22, `q7`)

The `q7` candidate (`feat/q7-occurrence-term-admission`) retains the decisions
above and builds occurrence-scoped references directly on the structured
`TermReference`/`TermOccurrence` model. A surface with competing official pairs
supplies alternatives to the model rather than a hard lock. Deterministic
whole-input translation prefers an established dictionary row over a derived
row (`lookup.preferred_exact_entry`), while dictionary lookup exposes every
candidate. A derived reference remains guidance to the model; it does not
create a human precedent or a verified review finding.

Single-character CJK name references require a plausible right boundary as well
as the existing ordinary-word and name-context checks. An unrecognized CJK
continuation or a middle dot on either side does not establish a standalone
name mention. Translation and `review-v2` share this admission rule, advancing
`MATCHER_REVISION` to `wuwaterm-cjk-matcher-v9`.

For Chinese-to-English requests only, `skill_references.py` derives
two-character skill stems from official `BinData/skill/skilltype.json` rows 2,
3, 5, 6, and 11 (`origin="scoped_skill_stem"`). Admission requires local action
and independent game-context evidence within the same clause of the submitted
segment, excludes spans inside known lexicon words or longer selected terms,
and requires a unique local sense marker when a stem has several meanings.
Read-only previous context never enters admission.

Each occurrence-scoped reference supplies zero-based, end-exclusive
`model_start`/`model_end` ranges in the actual model input after placeholder
replacement, validated fail-closed before any HTTP call. Skill-stem ranges also
carry their target string so two meanings of one stem keep distinct positions.
Plain single-meaning requests keep their pre-admission prompt bytes unchanged.
These rules describe the `q7` Draft PR candidate before owner-authorized
Stage-1 evaluation has been run.

### Step B1 refinement: local context snippets and paragraph-level derived gating (2026-11-22)

Offline root-cause analysis of `q5`/`q6` Stage-1 failures (`C-heart-ordinary`
2/2 failures on `心很重要`/`她的心很痛`, `G-M0439` ordinary-word contamination,
`C-derived-ordinary` on `教学楼`, and `D-003` `变奏入场` scoping) established
two general presentation and admission flaws without any per-word exception:

1. **Local context snippets replace bare numeric offsets on the model prompt**:
   Under `zh->en` `thinking: disabled`, models cannot reliably count Unicode
   scalar indices against JSON offset arrays, so placing `心 = Hsin` or
   `椿 = Camellya` in the global reference table leaked the name into ordinary
   occurrences even when `cjk_span.py` (v9) had excluded them. Occurrence-scoped
   references (`single_char_name_mention`, `scoped_skill_stem`) now stay
   coordinate-validated fail-closed via `validated_reference_ranges()`, but
   render in a separate `Scoped term references:` block using deduplicated
   single-line local snippets (`ONLY at:` / `NOT at:`, collapsing to
   `(all occurrences in this text)` when >4 occurrences are admitted) instead
   of bare integer offsets.
2. **Paragraph-level official-term context gating for derived common nouns**:
   Segment-wide (1,800-scalar) gating let an official term in one paragraph
   inject derived common-noun hints (`Area_<n>_Title` such as `教学楼`,
   `tier-base:<id>` soft casings such as `energy core` / `tuner`) into an
   unrelated ordinary-prose paragraph in the same segment. Gating both derived
   common-noun `reference_only` rows (`derived_context_gated_sources`) and
   `derived_soft_casing` rows at natural-paragraph (`\n\n`) granularity keeps
   ordinary paragraphs clean (`C-derived-ordinary`, `energy core`, `tuner`)
   while preserving in-context derived terms (`D-004` `拉贝尔学部`,
   `ordinary-en-zh` `sealed tubes`) and official version titles (`D-005`
   `未选择的梦`).

Both mechanisms strictly preserve ADR 0017's core principle: dictionary terms
remain contextual guidance to the model, never hard-coded word exceptions or
forced mechanical replacements.

### Step B1b refinement: selective in-place locking for mixed single-character proper names (2026-11-22)

The 4-POST `ordinary` Fail-Fast live probe (`469 -> 473`) confirmed that
paragraph-level derived gating fixed `C-derived-ordinary` (`两栋教学楼` moved
from `two Academia Hall buildings` on `0.10.2` to `two classroom buildings` on
`q7`) and preserved `sealed tubes` -> `密音筒` on `ordinary-en-zh`. However,
under `zh->en thinking: disabled`, whenever `心 = Hsin` or `椿 = Camellya`
appeared anywhere in the system prompt — even inside `Scoped term references:`
with explicit `ONLY at:` / `NOT at:` local snippets — `deepseek-flash` suffered
negative-priming leakage and still rendered `心很重要` as `Hsin is very
important` and `红椿蕊` as `Red Camellya Stamens`.

Step B1b resolves this generally without per-word rules or relaxing ADR 0017
for common nouns:

- On `zh->en`, when an admitted single-character CJK proper name
  (`resonator`/`speaker`, `reason == "single_char_name_mention"`) coexists in
  `locked_text` with at least one unadmitted raw occurrence of the same
  character (`raw_other_count > 0`), only the admitted spans passed by
  `cjk_span.py` v9 are locked in place with opaque placeholders
  (`__WUWA_TERM_...__ = Hsin` / `Camellya`) and the `TermReference` is removed
  from the prompt's reference tables.
- Because `Locked terms:` displays only the target English proper name and
  never the Chinese source character, unadmitted occurrences (`心很重要`,
  `她的心很痛`, `红椿蕊`, `香椿拌豆腐`) receive zero source-character priming in
  the system prompt.
- English proper names of resonators/speakers take neither plural inflection
  nor articles, so selective locking preserves ADR 0017's plural/article
  flexibility for every common noun (`Resonators`, `Echoes`), multi-character
  term, unmixed single-character name (`raw_other_count == 0`, e.g. `R1-A5`),
  and `scoped_skill_stem` (`变奏 = Intro Skill`).

### Step B1b refinement 2: does a longer reference already carry the target? (2026-11-22)

`q8` Stage 1 Run #1 (`515 -> 521`) showed where Step B1b over-reaches. `D-003`
carries `心月狐 = Hsin the Moon Fox` as a global reference, so locking `心` put
`Hsin` in the prompt twice — once as the token's target, once inside
`心月狐`'s own line — and `deepseek-flash` wrote that token where `心月狐`
belongs, reusing it 7 times (`duplicate_placeholder`, `actual = 7`); `p41`
(`因为心基础数值最高`) lost the name and came back as `the heart`.

A mixed mention is therefore left as an occurrence-scoped reference when a
longer **global** reference satisfies both conditions:

- the mention's source character is inside the longer source (`心` in `心月狐`), and
- the mention's official target appears in the longer target as a
  case-insensitive whole word (`\bHsin\b` in `Hsin the Moon Fox`).

Such a reference already shows the model that character's official English, so
the lock adds no information and adds a second copy of the same word to
reproduce. Documents whose longer terms do not carry that target keep the lock
unchanged (`ordinary-zh-en` `心` x1 / `椿` x3, `心魔 = Camellya's Alter Ego`
beside `心`); per the Run #1 reference set, no `R1-B1` reference carries
`Camellya` inside a longer `椿` term either, so its `椿` locks stay. `D-003`
and `R1-A3` now carry zero locks and keep `心 = Hsin` as a scoped reference.

## Amendment: generic speaker labels (2026-12-12)

Decision #1's rule text is unchanged; the set it selects from narrows. A
dialogue label that names a role, a relation, a group or an interface
element rather than a person (`视界` = *The Eye*, `主角`, `公告`) is not a
name the prose is using, and the two uses are not the same question.
Review-v2 withholds all twelve labels in `_GENERIC_SPEAKER_LABELS` from its
automatic constraints, because an ordinary mention must not assert an
official form. Translation references withhold only the system/interface
subset `_GENERIC_SPEAKER_SYSTEM_LABELS` (`公告`, `终端`, `视界`), because
their label English is a different sense of the ordinary word (`异常视界` is
not *The Eye*), while a role label (`主角`, `众人`) can still name a person
and stays a soft reference. One union, `_GENERIC_SPEAKER_LABELS`, is the fact
source for
both subsets, and one filter keeps a label only when every dictionary
record for the surface is a `speaker` row, so a listed label another
category also carries keeps its reference and neither path drops it.
Exact whole-input lookup, en->zh, the plain-text speaker-prefix rewrite and
knowledge-base blocks are unaffected.

An ordinary-word test over the pinned CJK lexicon is not that set. The
lexicon also contains names, so an earlier version of this rule — every
speaker surface the lexicon contains — removed real names from the prompt:
`漂泊者遇到了伤痕` and `伤痕加入了残星会` offered `伤痕 = Scar` before that
rule and lost it under it, on the plain and the protected HTML path alike.
A label the list does not carry (`调音师` = Tuner) keeps its reference until
it is verified the same way; nothing is dropped by analogy with the listed
labels.

Two earlier statements narrow with this admission. Decision #4 (and the
ADR 0006 amendment it carried) said the no-model path still substitutes
official terms locally, which no longer holds for the three system/interface
labels, and Consequences said `review-v2` judgments are unchanged, which no
longer holds because the automatic exclusion set gains a non-census source.
On the 13,083-row dictionary review-v2 withholds twelve surfaces, each one a
single speaker row with no other category, and translation references
withhold three of them. The matcher label moves to
`wuwaterm-cjk-matcher-v15`, which also carries the dictionary-surface
admission merged from main, so stored v12 resolution contexts go stale by
the existing freshness rule.

Role labels that stay references are spelled as official sentences spell them
since 2026-12-25; see the last amendment.

## Amendment: a short name inside a longer, unrecorded one (2026-12-23)

A reference that names the wrong person is worse than none: the model copied
`卡洛 = Carlow` for a character the text calls `卡洛娅`. The reference set now
leaves out a name hit that only cuts a longer, unrecorded name. The rule is
statistical and holds no list of names, exceptions or replacements; it is
described in
[translation reference admission](../translation-reference-admission.md#a-short-name-inside-a-longer-unrecorded-name).

Two signals were measured. "The rest already stands on its own as a
two-character piece" was kept: it removed two thirds of the wrong withdrawals
and lost no catch on the 4.0 names. "The same neighbour at every occurrence in
the document" was rejected: it caught nothing more and raised the wrong
withdrawals. Names of four or more characters are not judged: official text gave
no cut among them, only wrong withdrawals. The older two-sided word veto stays,
because it blocks other terms and other positions.

The table ships with the package instead of being built into `terms.db`: the
data pin already lives in the package, so both move in one pull request, and an
existing database needs no rebuild.

## Amendment: playable characters in player shorthand (2026-12-24)

The rule above was measured on official text only. In player text it also
withdrew complete names: 35 of the 104 distinct withdrawn spellings, 29 of them
playable characters such as those in `切今汐`, `加守岸人` and `夏空拉响`. For names
of the category `resonator` it now asks for more evidence, described in
[translation reference admission](../translation-reference-admission.md#a-short-name-inside-a-longer-unrecorded-name).
There is still no list of names or characters.

| distinct spellings | before | after |
| --- | --- | --- |
| playable characters wrongly withdrawn in player text | 29 | 2 |
| other complete names wrongly withdrawn in player text | 6 | 6 |
| real cuts withdrawn in player text | 69 | 69 |
| held-out official names caught | 52 of 76 | 52 of 76 |
| complete names withdrawn in held-out official text | 19 | 12 |

In all official 4.0 text thirteen simplified and twelve traditional hits come
back, each a complete name, and nothing new is withdrawn. The effect on requests
is small, because a segment usually names a character more than once: of 4,556
segments of up to 1,800 characters two regain a reference, and of 24,411
paragraphs taken as requests of their own eighteen do. All of these are right.

Three wider or simpler rules were scored on the same data and rejected:

- the same relief for every speaker returned five more complete names, and with
  them fragments (`小发` in `小发明`, `拉吉` in `费拉吉`) that an answer without a
  model writes out in English;
- treating a playable character like an everyday word (strong evidence, only
  after the name) needs no new data and leaves 6 of 35 wrong, but lets `安娜` out
  of `吉安娜` and `安娜丽卡`;
- never judging playable characters also lets `莉莉` out of `莉莉娅`.

Player spellings were split in halves, the rule chosen on one and scored on the
other. Several versions were scored, so the second half is not a blind test any
more.

## Amendment: ordinary words keep their official lowercase (2026-12-25)

A reference used to hand the model the dictionary spelling, which is title case
even for an ordinary word, and the model copied it: "a Soldier opened the
gate". In a blind comparison on twelve articles this was about a quarter
of all required corrections; the same model called directly, without Core's
prompt, made none of them. A `zh->en` reference now spells such a word the way official sentences do;
the rule and its limits are in
[translation reference admission](../translation-reference-admission.md#ordinary-words-are-spelled-as-official-sentences-spell-them-zh-en-only).

Withholding these references instead was rejected. They carry word choices the
model does not reliably make (`军需官 = Quartermaster`, `日晷 = Sundial`), and
two earlier attempts to withhold references lost correct names. The casing rule
itself was part of one of them
([#715](https://github.com/My-Denia/WuwaTerm/pull/715)) and was withdrawn there
because four cases were too few to judge it, not because it failed.

# Translation references

## Current model requests

Core builds one bilingual `UnifiedLexiconScanner` per dictionary and validated
companion knowledge snapshot. Dictionary-only requests use their own index.
Surfaces, targets, and canonical names strip surrounding `【...】` brackets
bidirectionally so bracketed `core_term` mechanics (e.g. `【静质量能】` /
`Rest Mass Energy`) match cleanly in both directions. The dictionary supplies
official pairs, Traditional Chinese surfaces and eligible English plurals.
The companion adds official names and aliases (including `derived_sonata_short`
such as `轻云套`, `community_expression` entries—supplemented at runtime from
packaged `community_expressions.json` when the knowledge base carries game
properties/expressions—and `community_*_ctx` community shorthand marked
ambiguous), official resonator pronoun attributes from `kb_dossiers` on `zh->en`
(for unambiguous single-gender resonators), clean bilingual official titles/NPCs
and bidirectional pronoun/title/address notes parsed from `favor_address`,
`term:*`-verified `combat_mechanic` pairs, camera senses, and high-confidence
phrase pairs (`support >= 25`, `dice >= 0.75`). Packaged
`curated_translation_notes.json` overlays provenance-backed term notes and
ambiguous multi-sense candidates (such as `Rover` singular-person guidance and
3-sense `Forte` disambiguation) strictly when their required official pair
exists in `terms.db`, with zero hardcoded term overrides in `term_matching.py`.

Only mechanical hygiene guards filter spans out: Latin/ASCII word boundaries
(`_is_latin_word_char`), 1–2 letter non-uppercase ASCII surfaces, build-time
conflicting `speaker` deduplication, and `ordinary_word` single-character CJK
compounds (`classify_single_character_mention`). Legitimate game candidates
with ambiguity risk—all-lowercase `en->zh` surfaces (preserving lowercase
display), sentence-start `HOMOGRAPH_ENGLISH_WORDS`, low-exclusivity categories
(`speaker`, `mentioned_npc`, `lore_story`, `skill`, `item`, `lore_item`,
`property`, `weapon_passive`, `camera`, `official_phrase`,
`community_expression`), `free_text_exclusions`, `lowercase_english_pairs`
(spelled lowercase on `zh->en`), ordinary `cjk_words.txt` / CJK homographs,
`NameBoundary` cuts, `ambiguous_mention` single-character CJK hits, and
`community_*_ctx` shorthand—are never hard-dropped; instead they route to
`<ambiguous_candidates>`. When the same surface (or folded English casing)
appears both as high-confidence and as ambiguous across spans of a document or
batch, shared `<reference>` prefixes conservatively demote it into
`<ambiguous_candidates>` rather than upgrading ambiguous spans into
`<high_confidence_terms>`. Data-driven entity attributes (such as character
pronoun notes from `favor_address`) attach directly to their glossary entries
with zero hardcoded per-term engine overrides, zero `<context_notes>` cards,
and zero global prompt bloat.

The native scanner selects longest non-overlapping matches in each source
unit. A single glossary line offers up to three distinct translations with
their game categories. Exact dictionary answers and dictionary-only
substitution without a model (`lock_terms`) retain their existing behavior.

The directional system message is purely static (aligned to 128-token provider
cache blocks with zero hardcoded game patch rules). Dynamic `<reference>`
(split into `<high_confidence_terms>` and `<ambiguous_candidates>`, with a
0-anchor context signal on line 1 of `<ambiguous_candidates>` whenever
`<high_confidence_terms>` is empty) is placed first in the user message,
followed by optional `<user_glossary>`, `<document_context>`,
`<memory_references>`, `<previous_context_readonly>`, conditional `<tag_rules>`
(so batch-local inline tags never mutate the system message across batches),
and `<source>`. Reserved prompt envelope tags appearing inside untrusted source
text (such as `<source>`, `</source>`, `<reference>`, `</reference>`,
`<high_confidence_terms>`, `<ambiguous_candidates>`) are reversibly protected
with `ProtectedText` placeholders before sending and restored on output.
Documents up to `10,000` scalars translate in a single whole-document streaming
batch; multi-batch long documents (`10,001–50,000` scalars, plain text with
`document_memory=True`) scan once to pin the document-level `<reference>`
prefix across Batch 1..N (best-effort provider prefix cache reuse), project
per-unit `prompt-references-v1` receipts from that single scan's matched
spans, and include the pinned prefix plus per-unit projection digest in
`TranslationCache` keys. A reference does not prove that the model used it.
See [source and structure protection](privacy-and-llm.md#source-text-is-untrusted).

## Historical design notes

The sections below document the earlier occurrence gates and their source
evidence for [ADR 0017](adr/0017-contextual-term-references.md) and
[ADR 0019](adr/0019-document-context-and-human-precedents.md). The model
request path no longer applies those gates, locks individual names or sends
occurrence snippets. Dictionary construction, lookup and review still use
their own matching policies.

## Missing source records

At the pinned WutheringData commit
`9218d612ad815e398e064e577e42aaf878899968`, the Chinese and English
`Textmaps/*/multi_text/MultiText.json` files hold a family of eight
`Advertising_VersionTitle_<number>` keys (`30`–`37`). Earlier the dictionary
carried only the one curated member (`37`). The builder now takes every member
whose key has that shape (adding 7 multi-character release titles on the pinned
3.7 data), keeps curated keys untouched, and refuses a member whose side is
missing or blank. Such a row is a contextual reference in either direction,
never a fixed substitution: it names a release, and the same wording can appear
in prose. Provenance stays the original source key.

The four-tier material extractor used to skip a whole family as soon as one of
its two base surfaces was already taken by a different meaning. That is what
dropped `调谐器 / Tuner` because `Speaker_1513_Name` already supplies
`调音师 / Tuner`. On the pinned 3.7 data, switching the guard to exact pair
uniqueness (`existing_pairs`) unlocks only `调谐器 / Tuner` with zero noisy
additions. The derived row keeps its `tier-base:<smallest Basic row id>`
provenance.

For standalone input, direct official pairs keep their dictionary category
priority. A monster name can precede a dialogue label even though it is only
a suggestion in running text. Within one category, the full term precedes a
short UI tag. Synthesized bases and orphan titles remain fallbacks.
`lookup.preferred_exact_entry` supplies the same choice to translation,
official collision hints and the bilingual entry in Inspect. Japanese and
Korean equivalents in Inspect must belong to that meaning. The original
rows also retain sources the browsing list folds into a single result.
Within the same rank, keep word boundaries when comparing spellings
(`Duke` and `Du Ke` share an index key), then use dictionary row order.
Dialogue uses only established names, even when another source displays
the same bilingual pair.

On the model path, competing pairs are alternatives supplied together as
`TermReference` items (`reason="ambiguous_alternative"`), never a forced
replacement, and a surface with more than one distinct pair is never
hard-locked. Dictionary lookup still exposes all records.

## One reference line per meaning

Several candidate tables can list one name, always pairing the same two
strings and differing only in the category column. `model_reference_candidates`
collapses those rows per surface by `(zh, en)`, keeping the highest-priority
`CATEGORY_ORDER` category, so the model receives one line per meaning rather
than one per row. Only more than one distinct `(zh, en)` pair makes a surface
ambiguous.

## NFKC and middle-dot spellings, and a lowercase leading article

The dictionary stores the name separator as `·` (U+00B7), while game text and
channel posts may spell it `・` (U+30FB) or halfwidth `･` (U+FF65). NFKC folds
`･` into `・` but leaves `・` and `·` alone, so exact matching never joined
them; NFKC also folds other characters a surface may contain, such as
fullwidth punctuation and compatibility ideographs.

`spelling_candidates` describes the whole channel. A surface always keeps its
pure NFKC spelling; a surface that contains a middle dot adds that same string
written with the dot as `·`, `・` and `･` — once for the raw surface and once
for its NFKC spelling. So `异相·巡霄枪卫` also matches `异相・巡霄枪卫` and
`异相･巡霄枪卫`, and `梦魇·绿熔蜥（稚形）` matches the prepared
`梦魇·绿熔蜥(稚形)` as well as the raw `梦魇・绿熔蜥（稚形）` and
`梦魇･绿熔蜥（稚形）`. Each base string is rewritten uniformly, never
combined, so one dot spelling yields at most five candidates beyond itself; a
name whose dots are not all the same character keeps its pure NFKC spelling
as a candidate of its own.

`admissible_nfkc_spellings` admits a spelling on its own, never through the
surface that produced it: an excluded surface or spelling is never matched,
and a spelling that an exact surface, another candidate or a synthesized case
variant already claims with a different official pair adds no candidate while
the same surface keeps its other spellings. Plain translation, protected HTML
translation and `review-v2`'s source side all read that set, so the long form
is the same everywhere; prepared text never carries `･`, so the halfwidth
writing is exercised by the raw protected and review paths.

The submitted text is never rewritten. A matched reference keeps the
dictionary surface as its `source`, and its occurrence coordinates cover the
raw spelling in `locked_text`; range validation accepts the surface, or a
spelling `spelling_candidates` derives from it that the occurrence actually
matched, so a recorded `matched_text` alone never vouches for a range. The
selector's exact default, used by the builder's corpus measurement, is
untouched.

On the target side, `review-v2` also accepts a lowercase leading article when
the official English form begins with `The `: `the Black Shores` is an
occurrence of `The Black Shores`. Only that leading article is relaxed; the
rest of the form stays exact, so `the black shores` is still not a match.

## Casing and paragraph-level context for derived common nouns

The prior hard-lock spelling set remains separate. Derived common-noun rows
(`Area_<n>_Title` such as `教学楼` and `tier-base:<id>` such as `能源核心` /
`能量袋`, via `term_classification.derived_context_gated_sources`) and derived
English soft-casing spellings (`origin="derived_soft_casing"`,
`reason="soft_casing"`, such as `sealed tubes`) are admitted as model
references only when their **natural paragraph** (separated by blank lines
`\n\n`, or by non-empty lines `\n` when a non-context request has no blank
lines) already contains at least one non-derived official dictionary hit
(including admitted resonator/speaker names). This keeps isolated ordinary
paragraphs such as `我们学校的教学楼很旧。`, `the energy core of a star`, or
`a guitar tuner` free of game hints even inside a multi-paragraph segment,
while preserving in-context derived terms (`拉贝尔学部` in a game paragraph,
`sealed tubes` alongside `Sealed Tubes`) and official `Advertising_VersionTitle_<n>`
release titles. The existing exact/plural owner wins, pre-exclusion casefold
collisions block synthesis even if one member is later excluded, and both
free-text exclusion lists still apply.

## Casing and number of established official English names (`en->zh` only)

An English sentence a player writes says `echoes`, `waveplates` and
`resonator`, while the dictionary stores `Echo`, `Waveplate` and `Resonator`.
`term_matching.soft_casing_reference_index` indexes every established row's own
English surface by its case-folded spelling, plus the bounded plural from
`english_plural` (`Waveplate` covers `waveplates`, `Tacet Field` covers
`tacet fields`). The index holds spellings, not patterns: a request looks up
the word sequences its own text contains, so nothing is scanned per dictionary
surface and the runtime's Aho-Corasick matcher is neither doubled nor rebuilt.

The scan joins words with a single space, so a spelling whose own words do not
rebuild it exactly — `Type-S Restorative`, `No. 1` — gets no entry at all
instead of a spaced alias the official surface never matches. Word boundaries
come from the visible context, not from one segment: in `<b>Echo</b>s` the
segment holds `Echo` while the context reads `Echos`, so the glued stem is not
a word of its own.

A hit is **always** a reference — origin `dictionary_soft_casing`, reason
`soft_casing`, no placeholder, `locked_text` unchanged — and it must pass the
same natural-paragraph gate the derived soft casing uses, through either of two
signals:

- the paragraph already holds a non-derived official dictionary span;
- the paragraph carries a curated Wuthering Waves domain marker
  (`domain_knowledge.has_query_domain_context`): `resonator`, `tacet`,
  `sonata`, `Wuthering Waves` and the rest of that list.

A relaxed spelling never qualifies its own paragraph. `Echo`, `Star`, `Old Man`
and `Crowd` are dictionary surfaces whose lowercase spelling is ordinary English,
so `Her voice was just an echo.`, `A single star appeared above the horizon.` and
`A quiet old man sat by the fire.` stay untouched, and a lone lowercase game word
with nothing else in its paragraph (`How many waveplates do I need?`) stays
untouched too. `Jinhsi needs more echoes.` and `Equip this echo to your
resonator and spend waveplates.` gain the reference, and the ordinary
paragraph of a multi-paragraph request gains nothing. The consequence is
deliberate: the cheaper rule — a lowercase multi-word phrase, or any
non-homograph single word, vouching for itself — would admit thousands of
ordinary English phrases (`old man`, `solemn voices`, `silver bullets`), which is
the selective admission this channel exists to avoid.

Exact behavior is untouched. An exact `Echo`/`Echoes` keeps its existing
decision and may still lock, `zh->en` never consults the index, and both
free-text exclusion lists still apply: a surface the official-corpus census
measured as an ordinary word gains no spelling, and neither does a
system/interface generic speaker label (next section). A derived row's
English surface stays on the existing derived soft-casing path.

## Generic speaker labels are not names

A dialogue label that names a role, a relation, a group or an interface
element is not a name the prose is using, and the two uses are separate
questions. Review-v2 withholds all twelve labels in
`term_classification._GENERIC_SPEAKER_LABELS` from its automatic
constraints: a `needs_review` finding there would assert an official form
for an ordinary word. Translation references withhold only the
system/interface subset `_GENERIC_SPEAKER_SYSTEM_LABELS` (`公告`, `终端`,
`视界`), because their label English is a different sense of the ordinary
word: offered as a reference `视界 = The Eye (speaker)` teaches the model
`The Eye` that ordinary prose then copies (`异常视界` is not *The Eye*). A
role label such as `主角` or `众人` can still name a person, is still a
useful soft reference, and stays in the prompt, spelled as the next section
describes. The union `_GENERIC_SPEAKER_LABELS` is the one fact
source for both subsets; `generic_speaker_label_sources` feeds
`review._automatic_term_exclusions_for`, and
`generic_speaker_system_label_sources` feeds
`lookup.build_lockable_snapshot`. Both withhold a label only when every
dictionary record for it is a `speaker` row, and the official-corpus census
stays an independent source on both paths.

The labels are an explicit list, not a lexicon-wide ordinary-word test: the
lexicon such a test reads also contains names, so it dropped them from the
prompt (`伤痕 = Scar`). A label the list does not carry (`调音师 = Tuner`), a
listed label whose surface another category also carries and every name stay
admitted; ADR 0017's 2026-12-12 amendment records the evidence. Exact
whole-input lookup still returns the official pair, and the plain-text
speaker-prefix rewrite is unaffected; the no-model path no longer
substitutes the three system/interface labels locally, and an HTML label
line such as `视界：` loses its hint. A role label keeps both its reference
and its local substitution.

## Ordinary words are spelled as official sentences spell them (`zh->en` only)

The dictionary stores a speaker label or an item name in title case
(`士兵 = Soldier`, `羽毛 = Feather`). Offered like that, the model copies the
capital into prose ("a Soldier opened the gate"), and a reader takes the word for a
name. Official sentences write "a soldier".

`build-db` therefore counts, for every pair, how official English lines spell
the word when their Chinese line selects it. A use at the start of a sentence,
a line, a quotation or a bracket is skipped unless it is lowercase, because the
position decides that capital; a line repeated under several keys counts once;
a capitalized use inside a longer name counts as capitalized. A pair with at
least ten uses, fewer than one in five of them capitalized, goes into the
`lowercase_english_pairs` metadata key. On game data 4.0 that is 89 pairs, 85 of
them among the 11,506 capitalized pairs that can reach a prompt. The rule is
measured, so a new version's words need no hand-written list.

- `zh->en` references spell a listed pair in lower case, in every reference
  section. Which references a request gets, their order, `en->zh`, exact lookup
  and local substitution do not change.
- `review-v2` treats the Chinese word as an ordinary word. Demanding the
  capitalized form had reported a correct "soldier" as `needs_review`.
- Everything else keeps the dictionary spelling: words official text uses both
  ways (`升级 = Upgrade`, 94 lowercase and 138 capitalized uses) and words with
  fewer than ten uses. Most of the latter are names that official sentences
  rarely or never quote, which the counts cannot tell from a word such as
  `画外音 = Narrator`.

This is not a rule about whether a reference is right. How often official
translators chose the word for its Chinese is not measured here, and no
reference is added or removed; removing them was tried and lost correct names
([#715](https://github.com/My-Denia/WuwaTerm/pull/715)).

## A one-character name does not name every compound containing it

ADR 0017 widened single-character references so `欢迎椿` could identify
Camellya. Source admission now also requires a plausible right word boundary:
the existing name grammar, a following known lexicon word, an honorific
(`大人`, `小姐`, `先生`, `女士`, `前辈`, `阁下`, `老师`, `队长`, `长官`), a
one-character particle (`的`, `有`, `却`, `等`, `已`, …), or a non-CJK boundary. An
unrecognized CJK continuation or a middle-dot continuation on either side does
not establish a standalone name. Thus `欢迎椿来到`, `快找椿商量对策`,
`椿却没有回应`, `椿有极其优秀的`, `椿等共鸣者` and `心大人` remain admitted, while the character
inside `红椿蕊`, `红椿·蕾`, `心·蕾` or `红·椿` does not. The ordinary-compound
and everyday-character checks still run first, so `心情`, `心很重要` and
`香椿拌豆腐` stay ordinary words.

Translation (`term_preparation`) and `review-v2` call the same helper in
`cjk_span.py`, so the same character is admitted or withheld in both.
`MATCHER_REVISION` therefore advances cleanly from `wuwaterm-cjk-matcher-v8`
to `wuwaterm-cjk-matcher-v9`, hashing `_SINGLE_NAME_HONORIFICS` and
`_SINGLE_NAME_PARTICLES` alongside the existing inputs so stored `v8`
resolution contexts go stale by the existing freshness contract.

`wuwaterm-cjk-matcher-v10` (#319) put the same right-boundary rule behind
`classify_single_character_mention`, which answers `name_mention`,
`ambiguous_mention` or `ordinary_word`. Translation reference admission
(`term_matching`, `term_preparation`) and `review-v2` admit a one-character
name only on `name_mention`, so an `ambiguous_mention` is withheld exactly as
the boolean predicate `single_character_name_mention_at` (kept then for
compatibility and since removed) withheld it under `v9`. No admission outcome changed from `v9`;
the `MATCHER_REVISION` label moved to `57428b88…`, and stored `v9` resolution
contexts and saved manuscript results went stale by the same freshness
contract and were re-reviewed with the same outcome.

Under `wuwaterm-cjk-matcher-v11` (`286d29e8…`) the matcher
inputs are the `v10` ones; the label moves because `review-v2` gained the
opt-in `ambiguous-mention-v1` feature (`X-WuwaTerm-Review-Features`, together
with `reason-v1`, and listed by `GET /v1/capabilities`). With it, a
one-character resonator name that the classifier calls `ambiguous_mention`, and
whose evidence from the submitted source alone meets the `single_char_context`
threshold (two independent kinds, one of them an entity kind), is reported as
a `not_evaluated` finding with reason `ambiguous_mention` and its official
candidates. It becomes `verified_constraint` or `confirmed_conflict` only after
the user resolves it with `official_pair`. While unresolved it changes no
other finding; it never counts as evaluated, sorts after every other finding
and is the first to be dropped when the finding page or the byte ceiling is
reached. A review
that does not ask for the feature returns the `v10` report; the one difference
is that a response carrying the matcher revision (`review-v2` sent with
`X-WuwaTerm-Matcher-Basis: 1`) now carries the `v11` value instead of the `v10`
one, so only responses without it keep the `v10` bytes. The
translation side still admits only `name_mention`; its opt-in
ambiguous-mention prompt exposure was retired on 2026-12-23. Because the same request can now yield a
different report, stored `v10` resolution contexts and saved manuscript
results go stale by the same freshness contract and are re-reviewed.

The previous matcher was `wuwaterm-cjk-matcher-v12` (`475dd2ad…`). Its matcher inputs are the `v11` ones; the label moved because `review-v2` without alignments now also pairs paragraphs whose counts differ only because the target moved blank lines over the same non-empty lines. The same request can then yield a different report, so stored `v11` resolution contexts and saved manuscript results go stale by the same freshness contract and are re-reviewed.

`wuwaterm-cjk-matcher-v13` (`e12a375f…`, generic speaker labels) and `wuwaterm-cjk-matcher-v14` (`01568712…`, dictionary-surface spellings and the review-v2 article) were the labels of the two changes `v15` carries together, and no release carried either. The previous matcher was `wuwaterm-cjk-matcher-v15` (`0134022f…`). Its matcher inputs are the `v12` ones; the label moves because generic speaker labels (above) are no longer asserted by `review-v2` and their system/interface subset is no longer a translation reference, dictionary-surface admission reads the NFKC spelling channel on protected text and `review-v2`'s source side (a surface stored with `·` also mentions `・` and `･`), and `review-v2`'s target side accepts a lowercase leading `the` for an official form beginning with `The `. The dictionary identity in the translation cache key, the template digest and the request policy do not change with these admission rules, so without the label move cached translations built under the old prompt would keep hitting; the same request can now yield a different prompt and a different report, so stored `v12` resolution contexts and saved manuscript results go stale by the same freshness contract and are re-reviewed.

The previous matcher was `wuwaterm-cjk-matcher-v16` (`589e3e9e…`). Its matcher inputs are the `v12` ones and the SHA-256 of `name_boundary.json`; it moved because a name that only cuts a longer, unrecorded name is withdrawn (next section), so the same request can yield a different prompt and a different report.

The previous matcher was `wuwaterm-cjk-matcher-v17` (`9841e27d…`). Its matcher inputs are the `v16` ones with a re-measured `name_boundary.json`; it moved because the complete name of a playable character beside player shorthand (`切长离`) is no longer withdrawn.

The previous matcher was `wuwaterm-cjk-matcher-v18` (`05217de3…`). It stopped English number inflection on proper-name categories (`resonator` and speaker-only entries), in translation and in `review-v2`.

The previous matcher was `wuwaterm-cjk-matcher-v19` (`0d430b11…`). A one-character name is judged from both the written text and its Simplified folding, so Traditional prose is read like its Simplified writing; translation and `review-v2` use the same helper. The folding table in `name_boundary.json` is learned only from character pairs that share a pronunciation, so a rewording such as `很夯` for `很火` is not read as a spelling.

`wuwaterm-cjk-matcher-v20` is the current label; `MATCHER_REVISION` in `cjk_span.py` is its hash, which also moves when `name_boundary.json` is re-measured. Its matcher inputs are the `v19` ones; it moved because `review-v2` no longer asserts a word official sentences write in lower case, so a database with `lowercase_english_pairs` yields a different report for the same request.

## A short name inside a longer, unrecorded name

Chinese writes no word boundary, so `卡洛` (Carlow) also matches inside `卡洛娅`,
a name the dictionary does not have. `name_boundary` withdraws such a hit. It
judges only a two- or three-character surface that the dictionary carries as a
person and never as a term or a place, and withdraws it when both hold:

- the character touching it belongs *inside* names: counted over distinct
  official names, it stands from the third character on far more often than
  right after a complete name (mirrored for the character before it);
- no word starts (or ends) at that character: neither a lexicon word nor a
  dictionary surface (`卡洛威胁我` keeps Carlow because `威胁` is a word), as
  written or with its traditional characters folded to simplified ones, nor a
  two-character piece official text uses on its own beside other words (`拉起`).

Player text puts the names of playable characters (category `resonator`) beside
any verb: `切维里奈` (switch to Verina), `弗洛洛加专武`. For them alone the rule
asks for more:

- a character that official text uses as a word of its own more often than names
  carry it (`切`, `加`) decides nothing;
- each character of the name itself must be common in official names, counted
  once for each side it continues a name on (six or more). Hardly any other name
  is built from `空`, so `夏空` is whole wherever it stands.

`切莉莉` keeps its pair and `莉莉娅` is still withdrawn. All other speakers keep
the plain rule. Relaxing it for them too brought fragments back, and without a
model such a fragment is written straight into the answer: `小发明` as `Fa明`.

A name that is itself an ordinary word (`教师`) needs much stronger evidence, and
only from the character after it. There is no list of names in the rule. When
the text also uses the short name on its own, that occurrence keeps its pair.

The matcher makes the decision once, where it returns spans. Translation
references, no-model locks, paragraph gating and the prompt's repair requests
only see what is left; knowledge retrieval searches a copy of the text with the
withdrawn names blanked out, and `review-v2` does not ask the target for them.

The measured characters ship as `src/wuwaterm/name_boundary.json` (character
sets, two-character pieces and a one-for-one traditional-to-simplified map; no
official sentence). They belong to the pinned game data: see
[data refresh](data-refresh.md#move-the-pinned-game-data).

What it does not catch: a longer name whose next character is also a common word
(`要`, `安`) or too rare in official names to be measured, and a title in front of
a complete name, which is not a cut. It still withdraws a few complete names:
speakers who are not playable beside a verb (`切心月狐`), and playable ones where
the next name or word looks like a name's end (`洛瑟拉莉莉`, `露帕拉了`). In
traditional text a word is only seen when the official traditional text writes
its characters: `縣` never occurs there, so `安縣` beside a name is not known as a
word and can withdraw the name.

## Closed-class skill stem references (`zh->en` only)

For Chinese-to-English requests only (`to_chinese is False`),
`skill_references.py` derives two-character stems strictly from the five
documented official `BinData/skill/skilltype.json` rows (`SkillType_2_TypeName`,
`SkillType_3_TypeName`, `SkillType_5_TypeName`, `SkillType_6_TypeName`,
`SkillType_11_TypeName`). An occurrence is admitted only when:

- it is not covered by a longer selected dictionary span (such as `变奏技能`)
  and not embedded inside a longer known lexicon word (such as `变奏曲`, checked
  via `cjk_span.span_inside_known_word`);
- local action syntax and independent local game-context evidence (or
  `切<resonator/speaker>`) both appear in the same clause of the submitted
  segment (never read-only previous context);
- for ambiguous stems (`共鸣`), a unique local sense marker (`技能`, `解放`,
  `回路`) disambiguates the target.

Each admitted occurrence is carried as a `TermReference` with
`origin="scoped_skill_stem"`, `reason="local_skill_action"`, and exact
`TermOccurrence` coordinates (`model_start`, `model_end`) in the final model
input. English-to-Chinese requests never invoke this rule.

## Position-uncertain Latin name references (`en->zh`)

An English surface can be a real name at one position and something else at
another: `Aster` stands for the Resonator in one sentence, is a quoted
spelling in the next, and `Aster Voss` is a full name whose head happens
to be the dictionary `Aster`. Selection alone keeps every occurrence, so the
first prompt used to offer the official pair everywhere.

Preparation now records explainable position evidence on the occurrence
itself (`TermOccurrence.position`). It is a two-state grade, never a second
match:

- `admitted` - the occurrence may name the entity.
- `uncertain` - only formal shape raises doubt, with no local context that
  keeps the occurrence.

The evidence authority, strongest first:

1. **Official full name.** An occurrence strictly inside a selected longer
   official span is admitted; the longer term owns it.
2. **Explicit alias.** A quoted spelling introduced by `known as`, `aka`,
   `a.k.a.`, `alias` or `aliased as` is admitted.
3. **Local domain context, for a quoted occurrence.** If the quoted
   occurrence's clause carries the shared `has_query_domain_context` markers,
   it is admitted. This keeps `“Aster” is the Resonator I selected` attached
   to the character. Another known character in the same sentence is not
   context for an unknown full name: `Aster Voss interviewed Beta in Jinzhou`
   still leaves `Aster` uncertain.
4. **Formal shape, which can only lower to uncertain:**
   - a quoted spelling that is not clause-initial and has no local domain
     context (a clause-initial `“Aster” nodded` stays an ordinary emphasis or
     dialogue mention);
   - a one-word person name directly followed by exactly one unknown
     capitalized word (`Aster Voss`). A longer capitalized continuation is
     read as a title or descriptor (`Aster Build Guide`), and a known term in
     that continuation also stops the fragment reading. The fragment rule
     applies only to the name categories (`resonator`/`speaker`) and does not
     consult clause domain context at all.

Nothing here produces a hard `NOT at:` exclusion for a Latin name. A lone odd
name is marked `uncertain` instead of being upgraded to the known character;
the prompt renders those positions as `POSSIBLY at:` beside `ONLY at:` for the
admitted ones. An uncertain position also cannot supply the name's pronoun
fact on its own; the same surface elsewhere in the text still can.

When any uncertain position renders, the scoped instruction is replaced by one
consistent ONLY/POSSIBLY/NOT rule, so the base "only in ONLY at" sentence never
contradicts a `POSSIBLY at:` marker. Range validation accepts the exact
surface, its admissible NFKC spellings and the bounded plural the matcher can
derive from them; a recorded spelling alone still never vouches for a range
the matcher could not have located.

Deliberately not guaranteed: a left-hand compound (`Voss Aster`), a
multi-token unknown continuation (`Aster Voss Smith`) or a middle-name form
is not judged as a fragment; a quoted mention whose clause has no domain
marker is only uncertain even when the wider document is about the game; a
non-name category never gets the fragment reading, even when its surface is
also a person; and a one-token continuation made only of ordinary English
words is still uncertain. Multiple anchors are paired by order only while both
sides keep the same number of them. The rules never use a word list of example
names: they combine the selected official terms and the shared domain-context
evidence.

Deterministic locking, official `zh->en` references and the no-model path are
unchanged.

## Automatic corrective calls

Preferred terms guide the first translation. Only missing paragraphs, markup
without words (`en->zh`), and markup or placeholder defects can trigger
correction; a completely blank answer fails at once in both directions. Line
reflow, extra paragraphs and numeric spelling differences remain visible to
manual structure review without requesting a rewrite.

Short English queries retain disambiguation hints. An external work declaration
or multi-sentence prose of at least 120 characters suppresses isolated dictionary
and KB hints when the document lacks game evidence. Distinctive official
anchors, two different core concepts, hard locks or matching confirmed terms
preserve contextual admission. Speaker labels alone cannot establish the game.

## On-demand request scope and local context snippets

The prompt is unchanged unless the request actually needs the extra
explanation:

- an admitted one-character CJK name mention (`single_char_name_mention`);
- a bounded `scoped_skill_stem` reference (`local_skill_action`);
- a selected surface with more than one distinct official pair;
- a soft-cased spelling of a derived name or of an established official
  English name.

Any request that needs none of these arrives at the model with the exact bytes
it carried before this mechanism existed. `validated_reference_ranges` verifies
every `(model_start, model_end)` coordinate against `locked_text` (after term
and structural placeholders) fail-closed before any HTTP request leaves the
process. Occurrence-scoped references (`single_char_name_mention` when unmixed,
`scoped_skill_stem`, and any paragraph-gated derived reference whose surface
also appears unadmitted elsewhere in `locked_text`) are separated from
`Dictionary term references:` into a `Scoped term references:` block rendered
with deduplicated single-line local context snippets (`ONLY at:` / `NOT at:`).
On `zh->en`, when an admitted single-character CJK proper name
(`resonator`/`speaker`) coexists in `locked_text` with at least one unadmitted
raw occurrence of the same character (`raw_other_count > 0`), the admitted
spans are instead selectively locked in place with opaque placeholders (so
`Locked terms:` exposes only the English proper name, never the Chinese source
character) and removed from reference tables to prevent negative-priming
leakage onto ordinary prose or compounds. One exception keeps the mention as an
occurrence-scoped reference: a longer **global** reference that contains the
same source character and whose target contains the mention's official target
as a case-insensitive whole word (`心` beside `心月狐 = Hsin the Moon Fox`,
`「心」 = "Hsin"`, `心团子 = Hsin Cube`). That reference already shows the model
the same official word, so locking would only add a second copy for the model to
reproduce (see ADR 0017's Step B1b refinement 2 and the `duplicate_placeholder`
evidence from `q8` Stage 1 Run #1). Remaining references (including
`scoped_skill_stem`) have their `(model_start, model_end)` coordinates
re-aligned after the inserted placeholders and validated fail-closed. Any
colliding `ONLY at:` / `NOT at:` snippets automatically escalate through wider
same-line windows, full natural paragraph, `[P{n}]` paragraph prefixes, and
`[start,end)` scalar coordinates until strictly disjoint. Compression to
`(all occurrences in this text)` is applied only when zero other raw
occurrences of the surface exist anywhere in `locked_text` (including spans
covered by longer global terms).

## Prompt-local knowledge admission

`evaluate_knowledge_admission` keeps its single admission flow, homograph
suppression and alias-trimming order for both `/v1/knowledge/query` and
translation prompt preparation. The prompt path adds one validation pass after
normal admission and alias trimming, before candidate-count and scalar-budget
selection: a context-dependent knowledge candidate must carry independent
evidence in every paragraph holding one of its boundary-valid occurrences not
covered by a confirmed locked/reference span or an admitted longer canonical
official candidate. Paragraph boundaries match the request's own splitting
policy (`single_newline_paragraphs=True` for plain requests without explicit
context; `False` when explicit `TranslationContext` or protected markup is in
use). That evidence is a prompt-only curated Wuthering Waves domain marker in
the paragraph (excluding cross-game or generic English terms such as `Electro`,
`Aero`, `Havoc`, `Gauntlets`, `Overworld`, `Energy Regen`, `Sub-DPS`,
`Main DPS`, `Quickswap`, or capitalized generic words), an actually admitted
contextual dictionary occurrence (excluding generic `speaker`, `item`, and
`core_term` labels and `#642` uncertain positions) or soft-referenced official
weapon/sonata occurrence checked against the real source-text slice (not its
bilingual table keys), a locked official surface, or another already-admitted
context-free canonical official pair (excluding generic `item`/`role_tag`/
`term` entity types). All three channels share one prompt-authorizing surface
check: cross-game or generic official terms such as `Electro` or `Overclocking`
keep their own independent self-admission without authorizing other
context-dependent KB candidates. A multi-word context-gated entity alias whose
distinct Latin content words are all supported as whole words by the entity's
official description — with at least one word grounded in the official English
name and at least one independent descriptive word from the description — may
also pass for itself (never authorizing other candidates) when its paragraph
carries an existing combat/role game phrase (`energy regen`, `sub-DPS`,
`main DPS`, `quickswap`), without re-enabling broad query-side markers such as
`sonata` or `electro`; single-word aliases and truncated titles whose words are
not independently grounded in the description (such as `Last Dance`) stay
rejected. The candidate's own surface never vouches for
itself, and unconfirmed/uncertain scoped references or unadmitted
partial-surface long names never cover shorter candidate positions (the global
collision set stays only for deduplication).

Global lines fail closed when they cannot be localized: if any valid occurrence
lacks local evidence, the whole candidate line is dropped instead of being
applied to one paragraph. Official compound phrases still require independent
domain context and never establish it themselves. The deliberate coverage cost
is that generic official phrase pairs without local evidence are omitted — for
example `普攻` / `basic attack`, `dealing damage` / `造成伤害`, and the complete
`Fusion DMG` phrase in `Rover deals Fusion DMG.` where `Rover` and `Fusion` are
only `core_term` `soft_reference` entries and the capitalized generic `Fusion`
is not a prompt-only marker. The query API, canonical work-name behavior and
the existing prompt-reference paths remain unchanged.

## Context fidelity

When a request opts into `translation-context-v1` (`context is not None`), the
context rules also preserve numeric shorthand such as `3+1` or `S0R1`, resolve
omitted actors from the clause without turning rhetorical addressees into
actors, and require every clause to be translated. Previous-segment context
remains read-only and human precedents retain occurrence scope.

The two ADR 0021 members of that context stay outside admission entirely. A
`document_anchor` is prompt background: it adds no `TermReference`, no lock and
no admitted span. A `user_glossary_references` entry renders as a non-binding
preference line, never as a `TermReference` or a `__WUWA_TERM_...__` placeholder,
and it is dropped when the segment's own official locks or references already
own the same source surface — so an official pair always wins, and no user entry
can reach `POST /v1/reviews`.

## Character evidence and bounded corrections

An admitted name still supplies its dictionary rendering. The only background
fact a request carries is a character's pronoun; a locked or referenced
official name supplies it only from a confirmed position.

Missing paragraphs, a lost ordinary placeholder and broken tags share one
corrective call. Broken paired tags also face the delivery check. No
correction can claim a second slot.

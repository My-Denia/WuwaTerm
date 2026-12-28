# Self-hosted translation on fresh source texts, 2026-12-28

A single AI reader found fewer problems requiring game references with
Core 1.0.7. Other prose did not consistently improve. **No whole manuscript
cleared review in any condition.** Human corrections, minutes to delivery,
commercial model performance and supplier bills remain unmeasured.

## What was compared

Freeze the source set and grading criteria before looking at translations.
Use each of 12 public texts once per condition per model, 26,008 source
Unicode scalars, seven Chinese to English and five English to Chinese.
Five were whole pieces including one short post and two guides over 5,500
scalars. The rest were a section, an incomplete article, three single-block
posts and two chat messages. This convenience sample covers different
tasks. It cannot establish their prevalence or rule out model training
exposure. Other sealed experiments were left untouched.

Direct received the complete source in a fresh context with this instruction,
substituting English or Simplified Chinese for the target.

> Translate this Wuthering Waves text into natural, publication-ready
> {target}. Use the official localized names where known. Preserve the
> meaning, register, paragraph breaks and placeholders. Do not omit,
> summarize or add information. Return only the translation.

Core used the same engine over loopback HTTP, document planning, defaults
for grouping and fallback, in-document memory, terms and knowledge, an
empty cache per trial, streamed drafts and native Windows 1.1.1 document
writeback. Short messages used automatic direction. No private glossary or
personal memory. This compares complete translation paths. It cannot isolate
the marginal effect of any retrieval step.

- Core `7a153f82801793e1bd5006e018a08591366b03a6`, native 0.4.10,
  WutheringData 4.0.0 `fb2fb23e26d5b6ccbae1c5a871e5262ce4704344`.
- llama.cpp b13758 CPU, single slot, temperature zero, 16,384 context,
  no prompt cache. GPT-OSS-20B MXFP4 at low reasoning effort and
  Gemma 4 26B A4B IT UD-IQ4_XS with reasoning disabled.
- Independently shuffled runs with balanced order. The same AI evaluator
  who prepared the study saw the source and one anonymous translation at a
  time. Both queues were locked before reading condition labels. Recall,
  differences in formatting and term density could reveal the condition.
  No independent second judge. All 24 pairs had distinct outputs.
- Count one mandatory issue per root cause within a text. Count repeated
  locations separately. Severe issues include reversals, major omissions,
  wrong actors or key facts. Official-name spelling alone need not be severe.
  Check names against the same pinned official data separately from retrieval.
  Exclude optional rewrites and unresolved questions. Locations and local
  replacement distances describe the judge's proposals only.

## Content completeness before comparison

All 48 trials reported operational completion. Guide A01 failed content
review for completeness in two different conditions. Keep the guide in
attempt and failure counts. Report the other 11 pairs separately because
one missing or untranslated passage counts as a single severe issue with
unknown editing cost.

- GPT-OSS with Core had a grouped stream end without a finish marker
  or usage. A subsequent individual response stopped normally, HTTP 200.
  All 1,371 Han characters of lines 35–76 survived in order in the English
  draft. Four units landed, zero pending. Five HTTP calls were observed.
- Gemma direct skipped lines 103–104 and resumed with later material,
  also with a normal stop. A missing middle can escape a tail check.

For each model the following table compares direct → Core on the **11
remaining pairs**, 20,317 scalars. Smaller omissions and all other serious
errors stay in the counts.

| Measure | GPT-OSS | Gemma |
| --- | ---: | ---: |
| Mandatory issues | 217 → 140 | 149 → 77 |
| Per 1,000 source scalars | 10.68 → 6.89 | 7.33 → 3.79 |
| Fewer / equal / more issues | 9 / 1 / 1 | 9 / 1 / 1 |
| Median reduction per text | 6 | 3 |
| Severe subset | 25 → 24 | 15 → 14 |
| Required a domain lookup | 118 → 40 | 97 → 17 |
| Other issues | 99 → 100 | 52 → 60 |
| Official-name issues | 115 → 37 | 94 → 11 |
| Issues outside official names | 102 → 103 | 55 → 66 |
| Affected locations | 351 → 172 | 248 → 91 |
| Proposed edits in Unicode scalars | 3,408 → 2,332 | 1,545 → 1,197 |
| Chinese to English, six texts | 107 → 71 | 60 → 49 |
| English to Chinese, five texts | 110 → 69 | 89 → 28 |
| Four whole pieces, mandatory | 58 → 30 | 40 → 21 |
| Four whole pieces, severe | 6 → 4 | 1 → 2 |

Only one complete long pair remains per engine. On that English guide,
GPT-OSS went from 13 issues to four but gained a severe error. Gemma
went from 11 to six with no severe errors in either version. Across the
three single-block posts, counts went from 62 to 47 and from 30 to 34
respectively. The short messages had one and two issues respectively
in direct translation and none with Core. These subsets overlap.

As a sensitivity check, also excluding the name-heavy update A08
leaves ten texts. Counts were 139 → 90 and 86 → 63, severe 19 → 18
and 11 → 13 respectively. Effects depend heavily on the source.

## All attempts, including A01

| Measure | GPT-OSS | Gemma |
| --- | ---: | ---: |
| Mandatory issues | 316 → 188 | 212 → 106 |
| Severe | 47 → 40 | 27 → 20 |
| Required lookup | 173 → 53 | 138 → 33 |
| Other issues | 143 → 135 | 74 → 73 |
| Fewer / equal / more | 10 / 1 / 1 | 10 / 1 / 1 |
| Zero mandatory, all attempts | 1/12 → 2/12 | 1/12 → 3/12 |
| Zero mandatory, whole pieces | 0/5 → 0/5 | 0/5 → 0/5 |
| Zero mandatory, long whole pieces | 0/2 → 0/2 | 0/2 → 0/2 |
| Calls reporting usage / HTTP calls | 12/12 → 18/19 | 12/12 → 17/17 |
| Reported input + output tokens | 27,003 → ≥40,749 | 25,195 → 37,152 |
| Median seconds to first model text | 60.65 → 75.55 | 37.50 → 44.89 |
| Median seconds through completion | 177.18 → 220.00 | 238.71 → 308.07 |

The 11 bounded pairs had complete usage. Extra reported tokens per net
mandatory issue removed were 8,389 / 77 and 8,086 / 72. Local wall time
includes CPU contention and excludes human review. Tokenizers differ.

One Chinese discussion exposes the trade-off. Both assisted requests
offered Jué for a character abbreviation. Both outputs used it in the
wrong sense. Both adopted a speaker label for a possible generic bystander.
The judge flagged one instance as uncertain and the other as mandatory.
Retain that disagreement. Gemma had fewer name errors there (6 → 3)
but more other issues (10 → 18). Two other posts received a single-character
candidate that neither model visibly adopted. Candidate presence alone
cannot justify changing a default.

## Audit anchors

SHA-256 fingerprints of private study records. No article bodies, translations
or reviewer assignments are distributed here.

| Record | Digest |
| --- | --- |
| Sources | `61da1aca577369ed0cc5f8f34de2ef27277814aa18822c3253e850950fa8c774` |
| Analysis plan | `ba39a4c8f93f51ad16e2fbfc9c8a5ffa0361a46cf7886ee3dc8fbbd482b73dee` |
| GPT-OSS rating manifest | `216473e98f9295e48842527f28016d4a8b343101dae3269c659e41cfbc98c4d9` |
| Gemma rating manifest | `e2b2ab45494147d7230eb8a3a6e13e5b285cc0c88382ff6fc301bbdf92cf3677` |
| Per-condition counts | `333a65e7b93ffabc9fe77b445e58c1036d81856bdbcd69dc67459e1f24870b8c` |

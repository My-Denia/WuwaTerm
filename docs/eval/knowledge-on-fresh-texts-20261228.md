# Additional knowledge on ten fresh texts, 2026-12-28

Keep the knowledge database available to translation. Switching it off
removed useful combat and equipment names. The difference in errors across
whole posts was small, and the two assisted conditions shared a failure
where a chapter title was used for an ordinary word. No measured human
time saving or general improvement in prose follows from this trial.

## What changed

This is separate from the [two-engine comparison](self-hosted-pairs-20261228.md).
Ten other public texts, 8,585 Unicode scalars, were selected and frozen
before request capture. Four complete posts and six contiguous sections
each fit one request. Lengths range from 453 to 1,306. Each direction
covers a guide, opinion, character or story discussion, update commentary
and a personal experience. This convenience sample cannot estimate their
frequency, show long-document performance or rule out training exposure.
No materials from the earlier sealed experiment were opened.

Direct used the same instruction as the previous comparison, including
the game, language, known official names, register and completeness.
Dictionary used the Core 1.0.8 document workflow with the 4.0.0 dictionary,
without the additional knowledge database. Default ran that workflow
with both 4.0.0 databases. The two assisted conditions used empty caches,
no saved preferences, real document events, Windows 1.1.2 bindings and
native kernel 0.4.15. Only the latter comparison isolates the database
setting. Direct to dictionary also changes prompting and text processing.

Gemma 4 26B A4B IT UD-IQ4_XS ran on CPU via llama.cpp b13758,
temperature zero, reasoning off, context 16,384, single slot, no prompt
cache. Off-network preflight checked the exact requests. Controls outside
messages were identical. In B04 and B07 both assisted requests were
byte-identical, so each shared a single generation and assessment by
design. Randomize texts and arms within each text. All 28 distinct
requests matched preflight, returned normally and delivered. All had
substantive coverage, including outputs with local omissions.

A single AI reader saw one anonymous answer and its source at a time.
Related renderings were counted once per distinct necessary correction,
and every non-overlapping location was counted separately. Serious
errors include changing instructions, quantities, attribution, identity,
polarity or key meaning. Spelling alone does not imply a serious error.
Uncertainty and optional wording were excluded. Source selection and
grading rules preceded generation. Analysis details were fixed after
12 calls and before reading answers. All ratings were sealed before
examining assignments and requests. The reader could infer the condition
or remember a prior version. There was no second judge or human edit log.

## Observations

| Source | Direction | Text | Direct | Dictionary | Default |
| --- | --- | --- | ---: | ---: | ---: |
| B01 | zh-en | Equipment section | 35 | 8 | 6 |
| B02 | en-zh | Combat section | 10 | 7 | 5 |
| B03 | zh-en | Underwater controls post | 7 | 5 | 5 |
| B04 | en-zh | Launcher post | 0 | 0 | 0 |
| B05 | zh-en | Story post | 3 | 0 | 0 |
| B06 | en-zh | Voice acting section | 9 | 2 | 4 |
| B07 | zh-en | Exploration section | 7 | 8 | 8 |
| B08 | en-zh | Narrative section | 3 | 3 | 2 |
| B09 | zh-en | Phone performance post | 9 | 1 | 1 |
| B10 | en-zh | First impressions section | 1 | 1 | 2 |

| Metric | Direct | Dictionary | Default |
| --- | ---: | ---: | ---: |
| Required corrections | 84 | 35 | 33 |
| Per 1,000 source scalars | 9.79 | 4.08 | 3.84 |
| Serious | 16 | 14 | 9 |
| Requiring a game reference | 60 | 19 | 16 |
| Other than reference-dependent | 24 | 16 | 17 |
| Official naming | 54 | 12 | 8 |
| Outside official naming | 30 | 23 | 25 |
| Locations | 122 | 45 | 36 |
| Sum of suggested local edit distances | 1,347 | 490 | 462 |
| zh-en required / serious | 61 / 12 | 22 / 8 | 20 / 7 |
| en-zh required / serious | 23 / 4 | 13 / 6 | 13 / 2 |
| Required on four whole posts | 19 | 6 | 6 |
| Whole posts with no required edit | 1 | 2 | 2 |
| Also no unresolved questions | 1 | 1 | 1 |

The lookup and official categories overlap. Distances are Levenshtein
over proposed local Unicode scalar replacements, sensitive to the chosen
wording. They cannot establish actual edits, acceptance or review time.

Default improved on direct on seven texts, tied on one and regressed on
two. Median paired reduction was 2.5. B01 alone accounted for 29 of 51.
Removing either a single source or both guides leaves a reduction, but
for errors outside official naming the leave-one-out reduction ranges
from −1 to 7. No reliable advantage for general prose is established.

Compared with dictionary, default improved on three, tied on five
(including two shared by design) and regressed on two. Median paired
reduction was zero. Removing any one source leaves a net reduction
between zero and four. On whole posts the local distances increased
from 123 to 138. The serious count fell by five across all ten, including
four fewer in English to Chinese.

## Explanations that survive request inspection

- B01 gained references for 逆光套 and 恒谐 and both appeared correctly.
  A set count was still interpreted as a Resonance Chain. B02 gained
  Tune Concord and Outro, distinguishing them from Tune Rupture and
  Intro. Hazard Tower was supplied and still omitted.
- B03 gained Airsphere for 空泡 and used it. The curated 摩托 alias
  also pointed to Inferno Rider, although a different motorbike could
  fit. This was recorded as uncertain. The relationships between
  controls and actions were still wrong.
- In B06 both assisted requests matched lowercase moments to a quest
  chapter title, and both drafts used it for an ordinary description.
  Additional references were pronouns. In B08 both supplied the speaker
  label for tone. Only one used it for narrative tone. The additional
  reference was the game title. These observations do not isolate a
  single cause. The original dictionary rows remain useful in context.
- B05 used a title different from the official one in the source and
  has an unresolved name. It explains the gap between the two whole-post
  checks. B07 shows a wrong actor and misunderstood slang even with
  correct names. B09 recovered most official names with the dictionary
  alone. All B10 drafts misspelled an English title quoted by the author.

Timing and usage comparisons exclude the two shared cases for every arm.
For the same eight texts, total tokens were 7,452 / 10,842 / 11,222,
including 3,717 / 7,128 / 7,548 prompt tokens. Median times to first
content were 16.36 / 31.89 / 34.88 seconds. Median submission to result
times were 90.12 / 121.67 / 115.32 seconds including document delivery
where applicable. CPU load and generated length varied. There is no
measured supplier bill or basis for predicting production latency or
quality with another model.

Source list SHA-256 and sealed rating manifest SHA-256 are below in that order.

```
1b133ca47e4b5168ba56ec2e7f2fd8a1f57afb5b6bfa26e17df7e59d52d4b557
2434fd1bf7efea934f615ad664b1db21aece518822b64a19cc278025b63dfe73
```


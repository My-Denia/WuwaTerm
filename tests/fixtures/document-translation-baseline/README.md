# Document translation baseline

What the long-document paths send the model today, request by request. The
single Core document engine has to reproduce these requests byte for byte,
except where a difference is intended. The document preset differences are listed below.

| Group | Path under test | Replayed by |
| --- | --- | --- |
| `web/` | workbench controller → same-origin proxy → Core → fake model | `web/tests/contracts/document-translation-baseline.test.mjs` |
| `legacy/` | Core `allow_long_text`, JSON and SSE → fake model | `tests/test_document_translation_baseline.py` |

Recorded with Web 0.22.0 and Core 0.38.0. Everything is synthetic:
`lexicon.json` builds the term and knowledge databases, `texts/` holds the
sources, and the model is a loopback fake that answers by call index.

## Replay

```sh
python -m pytest tests/test_document_translation_baseline.py
cd web && WUWATERM_BACKEND_ROOT="$(git rev-parse --show-toplevel)" \
  node --test tests/contracts/document-translation-baseline.test.mjs
```

Both need a Python with Core's runtime dependencies and the text kernel; the web
group looks for `WUWATERM_CORE_PYTHON`, then `.venv` under the backend root.
It also refuses a backend whose `src/` has uncommitted changes.

The web group runs only when the backend and `web/` come from the same checkout,
as in the same-commit step of Core CI's "API to Web contract" job. Against a
pinned Core, or from a released copy of the web workspace, it reports one skipped
test.

Core pytest replays both groups, including when only Python tests change.
The Python replay sends editor actions through the document HTTP endpoint and serves frozen model answers. This comparison needs no Web checkout, Node or browser. The two
aligned-gap cases also resume after filling the first gap. Each delivered
unit is checked against already completed and previously requested spans.

## Intentional differences

`document-changes.json` freezes only the following edits to the decoded
system messages. Call and line numbers start at one in the old recording.
All other lines, user messages and parameters are compared in full.

| Scenario | Call and old line | New behavior |
| --- | --- | --- |
| manuscript-memory-1900 | Calls 1 and 2 | The identical source now uses the single frozen quick-whole-1900 request and response. |
| memory-short-paragraphs | 1, line 22 | The example matches the editor paragraph exactly after normalization, replacing a similar whole-text match. |
| retranslate-one | 4, before 13 and at 17, 19 | Both choices enter the precedents. Gunnar moves from tentative to confirmed. |
| tail-fresh | 1, lines 11 and 14. 2, before 14 and at 15 | Previous context uses the merged prefix. The user typed the translation in this session, so its renderings are sent as confirmed. |
| tail-after-edit | 2, lines 11, 16 and before 15. 3, before 11 and at 15 | Merged prefix context, confirmed rendering and both manual precedents replace the old tail projection. |
| tail-1900 | 1, line 17 | The same range is resumed as before. The user typed the translation in this session, so its renderings are sent as confirmed. |
| aligned-gaps | 1, line 16. 2, before 18 and at 19 | The user typed the translation in this session, so its renderings are sent as confirmed. |
| pair-after-gap | 1, line 13 | The same. |

One more difference is intended and no scenario records it. A manuscript
reopened without alignments, with source paragraphs of one line each between
blank lines and a translation without a blank line, is paired line by line,
because people often separate short paragraphs by single line breaks. So a
translation split over two lines takes the next paragraph as translated,
where the old web counted the whole box as one paragraph. The workbench says
which lines it kept: at the first press of Translate, or on opening when
nothing is left to translate.

The legacy SSE cache test in `test_translation_stream_api.py` requires one
preview per cached unit and no new model calls. The former whole-result
cache emitted only a final answer on a hit.

## Re-record

Run the same commands with `UPDATE_DOCUMENT_BASELINE=1`, only for an intended
change of requests, and review the diff of `expected/`.

## Reading `expected/`

- `calls`: model requests in order. `params` is every payload key except
  `messages`; each message's `content` is a list of lines.
- `responses`: what the fake model answered, by call index. Replay serves these
  bytes back, so later requests depend on the same earlier answers.
- `blocks`: lines used more than once, stored under a `§` hash.
- `{"$in": "source", "at": [start, end]}`: that slice of the scenario's input.
  `head` repeats its first characters when it is a whole message.

## Scenario fields

`source` and `target` are a literal string, `{"paragraphs": [...]}` or
`{"file": "name under texts/"}`, optionally cut to paragraphs `from`..`head`.

Web scenarios list the user's `steps`, plus switches (`precedents`,
`promptReferences`, `userReferences`), local data (`termbase`, `tm`,
`profiles`) and `sameCallsAs` when two flows must send identical requests.
`upstream.overrides` changes how the fake renders a name in matching requests;
`upstream.defects` damages one answer so that Core makes a repair call.

Legacy scenarios give `path` (`json` or `sse`), `to` and an optional request
`context`. Their Core runs with `long_text_input_limit=16384`: the default 4096
is below one 4,500 segment, so it would never split.

## Not covered

- `user_rendering` precedents: the workbench creates them only from accepted
  semantic-review decisions, which this baseline does not drive.
- Protected structures: the web has no channel for them; inline tags and
  placeholders are recorded as sent.

Additional rules apply beyond the recorded examples. The tail of a long
unpunctuated paragraph can join the next translated unit in a history
block after a hard cut, even on the first pass. When the rendering count
or character budget forces a choice and the previous paragraph is
untranslated, names in its source take priority over names in the most
recent translated paragraph.

For conflicting human renderings of one name, an explicit manuscript
choice wins. Otherwise the nearest preceding human decision wins, even
when the first rendering in the bilingual block was different. The old
workbench kept the first confirmation.

# Document translation baseline

What the long-document paths send the model today, request by request. The
single Core document engine has to reproduce these requests byte for byte,
except where a difference is intended. Those scenarios start their
`description` with `INTENDED DIFFERENCE`.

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

A change under `tests/` alone routes CI to the Python suite, which replays only
the legacy group. After editing the shared fixtures or `tests/_document_baseline.py`,
replay the web group by hand.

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

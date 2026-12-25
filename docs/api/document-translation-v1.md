# Document translation v1

Check for `document-translation-v1` in `GET /v1/capabilities`. It describes
the protocol, including dictionary fallback. It does not promise a configured
model. Use a device with the translation scope. The request schema and each
named SSE payload are in [OpenAPI](openapi.json) under
`POST /v1/documents/translations` and its `x-sse-events` map.

## Submit or resume

Send the full source (up to 200,000 Unicode scalars) with the same scope and
completed spans. The JSON body limit is 4 MiB. Authorization precedes body
reading. Two requests at a time may read and replay, then translation uses
the ordinary model slots. Existing endpoints retain their own limits.

```json
{
  "source": "第一章。\n\n风吹过山谷。",
  "to": "en",
  "scope": [{"start": 6, "end": 12}],
  "done": [{"start": 0, "end": 4, "origin": "human", "target": "Chapter One."}],
  "include_prompt_references": true,
  "max_units": 1
}
```

Offsets are half-open Unicode scalar ranges. If omitted, direction is derived
from the full text and scope covers it all. Reuse the returned direction.
Do not combine adjacent completed spans. Within scope only return exact
segment ranges. Outside it, existing translations provide history. Overlap,
disorder or partial unit coverage returns HTTP 422 with `done_misaligned`.
For a new run, exclude already translated spans from scope. To retranslate
one span include it in scope and remove it from done.

A human edit may include the original machine translation as `baseline`.
For each item in `segment.prompt_references.items`, append a `done[].refs`
entry with its `kind`, `source` and translated `target`, in the order received.
When translating into Chinese, use `zh` as target and fall back to `en` for
an empty source. When translating into English, use `en` as target and
fall back to `zh` for an empty source.
Supply only authorized local glossary hits and editor-paragraph examples.
When multiple earlier `choices` exist for the same surface, the nearest earlier
occurrence before the current unit wins, independent of request order.
When document memory is off, omit choices, profiles, references and baselines.
Bilingual context needs the translations of the completed parts that lead up to
the first pending one with only whitespace between them: Core joins adjacent
parts into the previous segment, so send all of those and no others.
See [privacy and data flow](../privacy-and-llm.md).

## Consume the stream

Ignore SSE comment lines starting with `:`. While a frame is pending, Core
sends a `: keepalive` comment every 15 seconds.

1. Read `start` for the request ID, direction, total units and remaining count.
2. A `unit` announces offsets before a model call. A `draft` replaces the
   previous temporary preview and must never be saved. While a whole-batch
   stream waits to verify a group boundary, a `draft` may continue past the
   current unit's end; it remains temporary and must still never be saved.
3. Commit only a `segment`, provided its destination still matches the editor.
   Copy outer whitespace from the original around the translated core. When a
   single line splits into multiple units for English output
   (`direction: "en"`) with no source whitespace between them, Core prefixes a
   single ASCII space to the continuation unit's `draft`, `segment.text`, and
   `parts[0].text` when the preceding translation does not end with whitespace
   and the continuation starts with a letter, digit, opening quote, or opening
   bracket, skipping cuts where both adjacent source characters are ASCII or
   the continuation source starts with closing punctuation or a straight quote.
   If the character immediately before the insertion point is already
   whitespace (for example when retranslating only a later unit in the line),
   the client should drop that leading space.
4. `complete` reports done or partial and the actual model calls, including
   repairs and plain fallback. Transport retries do not count separately.
   Core starts a new upstream call (a streaming batch or single-unit call)
   only if two calls remain so a correction can still run. After the first
   delivered segment, Core also reserves the configured model timeout plus
   15 seconds before starting another call; subsequent groups streaming out
   of an already-open batch do not re-trigger this gate. Unit, call
   and time limits or rate limiting can end a run early. Respect
   `retry_after` in seconds when supplied. On `error` inspect the code
   and retryability. Missing terminal frames mean
   disconnection. Keep committed segments and discard previews.

Stop if there is no progress unless rate limited. On resume, send the same
scope and append completed spans in source order. Replaying a completed span
does not run retrieval or spend a model call.

## Protected text

Concatenate visible strings. Insert an ordered `structures` entry at each
boundary with its scalar offset `at` and up to 32 scalars of visible `hint`.
Keep raw tags, links and variable values locally. Use visible text only in
history and examples. Dictionary fallback cannot be combined with structures.

For each returned part, `index` addresses the original visible string,
including empty strings. Its `lo` and `hi` are relative to that string.
Reinsert the local structures in their original order. At a cut the right
unit owns the structure, except at end of input. No model unit receives
more than 256 structures. Larger same-position groups stay entirely on
the client. If the final character and end groups cannot fit together,
the end group stays local. An all-structure input needs no translation.

With `fallback_to_plain`, a structure integrity failure permits one plain
retry inside the same budget. A segment without parts on a protected
request means formatting was lost. Never reconstruct formatting from guesses.

## Use Core directly

The same engine accepts an asynchronous resource provider. This example
uses a fixed dictionary and translator. A host with hot reload can acquire
and release its current generation inside the context manager.

```python
from contextlib import aclosing, asynccontextmanager
from wuwaterm.application import (
    Complete, CompletedSegment, DocumentRequest, DocumentRuntime,
    build_term_service, build_translator, document_events,
)

async def translate(db_path, source):
    service = build_term_service(db_path)
    translator = build_translator(db_path, service=service, en_zh_protocol=True)

    @asynccontextmanager
    async def acquire():
        yield DocumentRuntime(service, translator)

    try:
        job = DocumentRequest(source=source, to_chinese=False)
        async with aclosing(document_events(job, acquire)) as events:
            async for event in events:
                if isinstance(event, CompletedSegment):
                    yield event.done
                elif isinstance(event, Complete) and event.error:
                    raise RuntimeError(event.error.error_code)
    finally:
        await translator.aclose()
        service.close()
```

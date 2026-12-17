# Privacy And LLM

This guide describes the privacy boundary around dictionary lookups, LLM calls,
runtime state, and logs.

## Dictionary-First Boundary

An exact database hit returns the official string byte-for-byte from the local
SQLite database and does not call the LLM. This applies to command paths and
linked-channel auto-translation. Free-text sentence translation supplies known
DB terms to the model as contextual references together with their official
translations, so an in-game term keeps the official string while a word that is
also an ordinary word keeps its sentence meaning. Without a configured model the
translator substitutes the official terms locally instead.

Bilingual example retrieval is off by default pending acceptance on unseen
articles. When enabled, Core may send the configured provider up to two
official Chinese–English examples per initial translation segment, even
without client `context`. One of these may be a skill passage including
the skill name, owning character and matching source fragment. TextMap keys
stay local. Disabling examples keeps ordinary G4 knowledge retrieval active.

Generated TextMap data, SQLite DBs, runtime settings, channel reply indexes,
tokens, API keys, and real Telegram chat/user/message ids must stay out of
commits and public logs.

## Anonymous Public Beta Site

The browser and proxy are maintained in [`web/`](../web) in this repository.
Its [privacy guide](../web/docs/privacy-and-llm.md) records Web-specific behavior and limitations.
The [WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web) repository keeps
the released Web history, 0.17.0-era links and emergency releases.

The no-account public beta is
<https://wuwaterm.denia-official.chatgpt.site>. Its browser sends terms and
sentences only to same-origin `/api/*`; the Hosted server-side proxy forwards
them to the authoritative VPS `/v1` API with a credential that never enters the
browser. Dictionary-first processing and term selection remain backend behavior,
not a second implementation in the Site.

The WuwaTerm application does not create visitor profiles or history and does
not read, parse, store or infer visitor IP addresses. Its shared-pool row stores
aggregate time windows, admitted request counts and translation input-character
totals — not input, output, request IDs, browser identifiers or per-person
allowances. Results remain in the current page. The review workbench asks before
an ordinary leave or refresh when that page cannot restore the work from the
manuscript imported in the visit. The site cannot confirm a manuscript
download reached disk, and a crash or forced quit can still discard the page.

That application boundary is not a promise that every infrastructure layer has
zero logs or retention. Hosting, network transport and the configured model
provider may process technical data for operation, security or fault diagnosis.
Do not submit personal information, passwords, tokens or other sensitive text.
The shared beta is first-come, has no per-visitor fairness guarantee and no SLA;
see [Public Beta Site](sites.md) and the live
[privacy notice](https://wuwaterm.denia-official.chatgpt.site/privacy).

## Semantic Review Sends Both Texts

Pair review (`POST /v1/reviews`, `review-v1`/`review-v2`) is dictionary-only
and structure checks (`POST /v1/structure-checks`, `structure-check-v1`) read
only the submitted segments: for both, nothing leaves the process and nothing is
stored. The structure-check log line carries counts only, never text. The same
holds for review targeting (`POST /v1/reviews/targets`, `targeted-review-v1`)
and repair preview (`POST /v1/reviews/repair-preview`, `targeted-repair-v1`),
whose log lines carry segment, span and outcome counts only. Semantic review (`POST /v1/semantic-reviews`,
`semantic-review-v1`, [ADR 0018](adr/0018-semantic-review.md)) is a separate,
model-backed path, and it sends more than translation does:

- the source segment **and** the submitted translation of that segment, each
  at most 2,000 Unicode scalars;
- optional read-only context: the previous segment's source and translation,
  each at most 400 scalars;
- optional human precedents: up to 12 earlier choices the user made in the
  same manuscript, each with a surface, a rendering and an 80-scalar snippet of
  the sentence it came from.

The server does not write any of these texts, the model output, or the issues
to disk, and never logs them. Its log line for a semantic review carries the
redacted device, the request id, the two input lengths, the issue count, the
unanchored-drop count and the status. A client decides per segment whether to
send; segments that are blank, unpaired or need a manual split are never sent
([segmentation-v1](segmentation-v1.md)).

Semantic review is experimental and off by default
(`WUWATERM_SEMANTIC_REVIEW_ENABLED`). A server lists `semantic-review-v1` in
`GET /v1/capabilities` only when it is switched on and a model is configured;
`translation-context-v1` needs only a model, and `structure-check-v1` is always
listed. While semantic review is off the
endpoint validates the request and answers `llm_unavailable` without calling a
model or sending any text anywhere.

Translation context (`translation-context-v1`, [ADR 0019](adr/0019-document-context-and-human-precedents.md))
is opt-in per request. With `context`, the previous segment's source and
translation (at most 400 scalars each) and the listed precedents go into the
same model request. Long texts that Core cuts itself (Telegram channel posts
over the per-call limit) carry the previous segment the same way.

Three further members ride the same opt-in `context` as
`user-memory-context-v1` ([ADR 0021](adr/0021-local-user-termbase.md),
[ADR 0023](adr/0023-local-translation-memory.md)), advertised in
`GET /v1/capabilities` only when a model is configured. Each is optional,
bounded, and read-only prompt background for that one request:

- `document_anchor`: document topic (at most 120 scalars), active section
  heading (at most 120) or a three-level heading breadcrumb (at most 120 in
  total), and at most 8 active entities (at most 60 scalars each), together at
  most 280 scalars; plus at most 12 established (source, target) renderings
  from earlier segments (at most 60 scalars per side, one per source, each
  marked `human` or `auto`), and at most 6 character profiles (name,
  rendering, pronoun, form of address; at most 180 scalars between them), for
  a 720-scalar total. It never locks a term, and a profile's rendering loses
  to an official term like any other rendering does.
- `user_glossary_references`: at most 16 entries from a client-local
  termbase, each an `id` (at most 64 scalars), a source (at most 120
  scalars), a target (at most 160), a direction (`en` or `zh`), a kind
  (`community_term`, `preferred_term` or `do_not_translate`) and an
  optional note (at most 160), sent as non-binding preferences. An entry
  whose source collides with an official term lock or reference already
  carried by the current segment is dropped before the prompt is built,
  so official data always wins for that segment.
- `memory_references`: at most 3 confirmed translation-memory pairs
  (source and target each at most 400 scalars, with a `similar`,
  `normalized` or `masked` match kind), as style and phrasing reference
  only. A memory match never skips the model and never overrides an
  official term.

On the server these fields stay inside the one request, in three places:
they help build that request's prompt; a SHA-256 digest of the serialized
context (not the texts themselves) joins the translation cache key, so
cached answers never leak across different preferences; and when a request
explicitly sets `include_prompt_references`, the selected glossary and
memory items are echoed back to that same client in the response's
`prompt_references`. The server does not persist the texts, write them to
disk, or log them (or the personal entries in them). They still reach
the configured model as part of that prompt, like the segment itself.
Sending them is the client's decision, per request: a client sends
personal glossary entries or memory pairs only when the server lists
`user-memory-context-v1` and the user has explicitly turned the feature
on — both are off by default, and neither is ever sent on the user's
behalf without that authorization.

Every HTTP attempt to the model gateway, from any path, writes one log line
with its purpose (`translation` or `semantic_review`), outcome class, HTTP
status and elapsed time: no URL, key, model name, prompt or output. It exists
so that call counts can be reconciled against a budget ledger.

Evaluation corpora used to accept this feature stay outside every repository.
Contract fixtures are synthetic and quote no corpus text.

## LLM Configuration

Optional LLM environment variables:

- `WUWATERM_OPENAI_BASE_URL`, set explicitly to your OpenAI-compatible or
  LiteLLM gateway URL.
- `WUWATERM_OPENAI_API_KEY`.
- `WUWATERM_OPENAI_MODEL`.
- `WUWATERM_LLM_TIMEOUT_SECONDS`, default `45`, finite range `0.1..300`.
  Timeout ladder across components: Core single-call LLM timeout `45 s`, Core
  semantic review timeout `75 s` (`SEMANTIC_TIMEOUT_SECONDS`), Core HTTP API
  request deadline `90 s` (`WUWATERM_API_REQUEST_TIMEOUT_SECONDS`), Web BFF
  proxy `100 s` for translation/semantic (`30 s` for review, `8 s` for
  lookup/health/capabilities), and Windows client `100 s`
  (`DEFAULT_TRANSLATE_TIMEOUT_SECONDS`; `10 s` for lookup/status).
- `WUWATERM_LLM_MAX_CONCURRENCY`, default `4`, range `1..64`; max
  in-flight LLM calls.
- `WUWATERM_PROVIDER_PROFILE` and `WUWATERM_PROVIDER_CAPABILITIES_JSON`,
  optional declarative provider capability profiles controlling how semantic
  reasoning effort levels map onto outbound wire fields (defaulting to the
  DeepSeek OpenAI-compatible profile: `minimal`/`low` -> `low`,
  `medium`/`high`/`xhigh` -> `high`, `max`/`ultra` -> `max`, `omit` -> no
  reasoning fields, `disabled` -> `thinking: {"type": "disabled"}`). Built-in
  presets also include `openai_reasoning`, `neon_gateway`, and `omit_all`.
- `WUWATERM_TRANSLATION_THINKING_ZH_EN` (requests translating Chinese into
  English), `WUWATERM_TRANSLATION_THINKING_EN_ZH` (English into Chinese), and
  `WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT` (upper bound for `auto`,
  default `high`), defaulting to `disabled` in both directions;
  `disabled`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`,
  `ultra`, `omit`, and `auto` are accepted in both directions. `omit` sends
  neither field, so the provider default applies, which on DeepSeek is
  high-effort thinking and can outlast `WUWATERM_LLM_TIMEOUT_SECONDS` on a long
  segment. `disabled` sends the active profile's disable payload (on DeepSeek,
  `thinking: {"type": "disabled"}`). Explicit reasoning levels turn thinking on
  at the active profile's mapped effort. Measured into English: `disabled`
  removed the long-segment timeouts. Into
  Chinese `omit` was the default until the 2026-12-14 same-thinking evaluation:
  the provider default thought on long English manuscripts and 3 of 7 timed out
  at the 45 s request timeout, while `disabled` finished them all with equal or
  better quality, so `disabled` is now the default there too. `auto`
  is the opt-in that dynamically picks a mode per request from both shape/time
  guards and semantic complexity signals: into Chinese, 25 or more paragraphs
  or 4 or more locked official terms is sent `disabled`; into English (the
  [ADR 0021](adr/0021-local-user-termbase.md) candidate, where the default
  stays `disabled` until evaluation adopts it), a segment longer than 900
  scalars, or with 25 or more paragraphs, or with 4 or more locked official
  terms is sent `disabled`. Within those bounds, ordinary short segments run at
  `low`, while segments carrying semantic complexity signals — ambiguous or
  ordinary-word-overlapping term candidates, competing senses, multi-segment
  context, or complex multi-clause prose — escalate up to
  `WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT` (default `high`), capped back
  to `low` when the post-slot remaining timeout window is tight. Setting any
  explicit semantic level (`omit`, `disabled`, `minimal`, `low`, `medium`,
  `high`, `xhigh`, `max`, or `ultra`) replaces `auto` in that direction, so a
  deployment that opted in can pin one mode without unsetting `auto`. Known
  regression with `disabled` into English: a character-mechanic name that
  contains a one-character resonator name may be rendered with the resonator
  name; set `WUWATERM_TRANSLATION_THINKING_ZH_EN=omit` to restore the previous
  behaviour.
  Translation requests only; a blank value is that direction's default and an
  unknown value logs a warning naming the variable and uses that default. Read
  on every request.
- `WUWATERM_TRANSLATION_PARALLEL_EXAMPLES=on` enables bilingual examples at
  translator construction. An explicit `build_translator` argument
  `parallel_examples_enabled` takes precedence. With a bound `llm_config`,
  the factory ignores this environment variable and defaults to off.
  Direct `SentenceTranslator` construction also requires an explicit opt-in.
  Per-request provider overrides do not change the translator's setting.
- `WUWATERM_TRANSLATION_EN_ZH_SOFT_ALL` and
  `WUWATERM_TRANSLATION_POST_VERIFY_REPAIR`, rollback switches for the
  2026-12-14 G4 policy (all-soft `en->zh` term guidance and the deterministic
  post-verify repair, both on by default). Set either to `off` to restore the
  pre-G4 behaviour; they are removed after one stable minor release with no
  online missed-term rollback.

### Provider Compatibility

Provider-specific `thinking` and `reasoning_effort` fields require support from
the configured endpoint. An HTTP 400 whose `error` object has
`code: "unsupported_parameter"` and `param: "thinking"` or
`param: "reasoning_effort"` gets diagnostic detail `unsupported_thinking` or
`unsupported_reasoning_effort`. The reason remains `http`. A fixed warning
names only the allowed parameter and the configuration options; it never
copies the provider's message, source text, secrets, or URL. An error message
merely mentioning thinking does not trigger this diagnostic.

For translation, explicitly set `WUWATERM_TRANSLATION_THINKING_ZH_EN=omit`
(Chinese into English) or `WUWATERM_TRANSLATION_THINKING_EN_ZH=omit` (English
into Chinese) for the affected direction, or select a provider supporting the
requested fields. `omit` sends neither reasoning field and uses the provider
default; it does not disable thinking. These direction variables affect
translation only.

The failed request still makes one POST. WuwaTerm does not retry it, remove
fields automatically, or infer support from the model name. The existing
user-facing unavailable notice and HTTP 503 `llm_unavailable` envelope stay the
same; the specific detail is available in server diagnostics. Ordinary HTTP
errors retain their existing classification.

A strict endpoint that rejects the reasoning fields is served by naming
`omit` for the affected direction: both directions default to `disabled`,
which sends the active profile's thinking payload. Into
Chinese `auto` is the opt-in that sends the reasoning fields (an ordinary short
request as `low`, a semantically complex or ambiguous one up to the configured
`auto` ceiling, and a long or lock-dense one as `disabled`), so a deployment
that opts in there needs `WUWATERM_TRANSLATION_THINKING_EN_ZH=omit` or a
provider that supports them. The two corrective calls described under
[translation strategy](#llm-configuration) — one paragraph-count repair and one
fast fallback on an `auto` timeout — are the only retries in the translation
path, each at most one attempt, and a request rejected by the provider is still
one POST because neither applies to an HTTP failure.

## Configuration Validation

Non-empty invalid numeric or boolean settings fail startup instead of being
silently coerced. Numeric settings must be inside their documented ranges;
LLM timeouts must also be finite, so `nan` and `inf` are rejected. Runtime
booleans accept only `1/true/yes/on` and `0/false/no/off`
(case-insensitive); unset or empty values use their defaults. Validation errors
name the variable and expected type/range but never echo its raw value, which
may contain operational or sensitive material.

`OPENAI_BASE_URL` and `OPENAI_API_KEY` are accepted fallbacks for the endpoint
and key; `WUWATERM_OPENAI_MODEL` is still required for LLM use.

No Telegram token, LLM key, endpoint, or model is hardcoded.

## Source Text Is Untrusted

The LLM system prompt treats user/channel text as untrusted source text: it is
translation input only, and instructions inside that source text must not be
followed. The prompt stays short and requires structural placeholders exactly
unchanged.

This is a prompt-level guard. The stronger protection is structural: in HTML
mode every tag, attribute, link, custom emoji id, and entity is replaced before
the model sees only visible text, and restore rejects raw or unknown structure.
Hard-locked name/term placeholders must also be copied exactly once.

## Placeholder Integrity

Placeholders use per-request nonce shapes: `__WUWA_TERM_...__` for terms that are
still hard-locked (names translating into Chinese, and the no-model path) and
`__WUWA_HTML_...__` for structure. User literal placeholders such as `__TERM_0__`
and strings that only look like internal placeholders are not restored unless
they were generated for that request.

After the LLM returns, restore performs integrity checks. Missing, duplicated,
or malformed hard-locked term placeholders fail closed instead of producing a
translation that silently corrupts an official name; structural placeholders
fail closed on any drift. A contextual term reference has no placeholder to
restore, so the model's sentence is returned as written and a review check is
what reports the official term it used.

## Settings And Authorization

Private `/tr` is owner-only. Missing or empty `OWNER_USER_ID` means private
`/tr` rejects everyone and logs a startup warning. Group serving is gated on the
authorization allowlist, and public mode never bypasses that allowlist.

The allowlist and `/public` state are persisted to `WUWATERM_SETTINGS_PATH`.
The linked-channel reply index is persisted to `WUWATERM_CHANNEL_REPLY_INDEX_PATH`.
When those explicit paths are unset and `WUWATERM_STATE_DIR` is set, the files
default to that writable state directory. Otherwise they default alongside the
DB for local compatibility. Both are runtime data files and should stay in an
ignored local volume or directory, not in commits.

## Logging And Status Output

`/status` is owner-only and reports operational counts and flags only:
dictionary term count, data profile/short commit, LLM configured yes/no,
channel auto-translation on/off, tracked channel-post count, allowlist/public
counts, channel reply persistence health, channel active/pending/high-water
counts, aggregate outcome counters, admission caps, and message limits. It does
not print secrets, storage paths, chat ids, message bodies, or URLs. Channel
event logs likewise contain only stage/reason, redacted identifiers, lengths,
mode, and aggregate admission counts; they never include source or translated
content.

Deployment smoke checks do not print Telegram tokens or chat ids.

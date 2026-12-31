# Self-host WuwaTerm Web

The private runtime serves the same lookup, translation, review and manuscript
workbench as the public site. It requires Node 24, a compatible WuwaTerm Core
HTTP API with an issued device token and `GET /v1/auth/status`
support, and an HTTPS reverse proxy that authenticates visitors. The API and
its dictionary are installed and managed separately; this repository does not
include a dictionary or an API service. The device needs both `meta` and
`translate` scopes. Translation also requires the Core API's own model
configuration.

The reverse proxy must authenticate every request and overwrite the
`X-WuwaTerm-Edge` request header with the shared edge secret. Never let a
visitor choose that header or access the Web listener directly from the
network. TLS is required for the secure session cookie. The Web process checks
the device with the Core API when admitting requests; a revoked device stops
working. These checks have a separate per-device Core probe allowance (120 per
minute by default) and share its authentication concurrency limit. They do not
spend the Core business request allowance. An older Core API without this status
endpoint cannot serve the private workbench; access remains closed.

The workbench supports Core v0.32.0 and later: it expects the response fields and
capability document those releases send. Install a current stable
[Core release](https://github.com/My-Denia/WuwaTerm/releases) with the Core
repository's API setup instructions.

## Version 0.2.0 and semantic review

Web 0.2.0 adds the semantic review workbench and opens manuscript v2 files in the browser.
Semantic review is an experimental Core feature, off by default; the public Site does not
enable it. The workbench shows it, marked experimental, only when the Core API lists
`semantic-review-v1`, which a self-hosted Core does after its operator turns the feature on
(`WUWATERM_SEMANTIC_REVIEW_ENABLED=1` in the Core's environment; see the Core self-hosting guide).
Without it (feature off, or an older Core) the semantic panel is hidden and the rest of the
workbench works as before, including long-manuscript segments, manual splitting and
translation (which needs a Core that lists `document-translation-v1`).
A v2 manuscript cannot be opened by Web 0.1.x or Windows 0.3.x, which reject the format;
v1 manuscripts stay readable everywhere, and a v2 file is written only once the manuscript
holds a semantic decision or history.

## Version 0.3.0 and long manuscripts

Web 0.3.0 resumes the review of a long manuscript from its file. A manuscript with either
side over 2,000 characters is checked one segment at a time; its per-segment term results,
your term choices per segment and the current position are saved as `wuwaterm-manuscript-v3`
([specification](../contracts/manuscript-v3/SPEC.md)). A manuscript without that state still
saves as v1 or v2 exactly as before, and 0.3.0 reads v1, v2 and v3. Web 0.2.0 and
Windows 0.4.2 reject v3 files, so a v3 file needs 0.3.0 or a Windows release that reads v3.
The Core requirements are the same as for 0.2.0: `review-v2` with the
`X-WuwaTerm-Matcher-Basis: 1` header, and `document-translation-v1` for translation. A saved
segment result is reused only after one live review request shows that the Core's dictionary
and matcher basis equal the saved basis.

## Version 0.3.1 and translation failure advice

Web 0.3.1 changes the advice shown when a translation fails. It used to tell you to translate
a long text segment by segment in the review workbench, which only the experimental semantic
workbench offers. It now says to retry later, or, for a long text, to split it into shorter
parts and translate each in "Sentence translation". The cause, wait and request id lines are
unchanged. Core requirements and manuscript formats are the same as for 0.3.0.

## Version 0.4.0 and dense reviews with reasons

Web 0.4.0 reads and writes `wuwaterm-manuscript-v4`
([specification](../contracts/manuscript-v4/SPEC.md)): up to 128 findings, term choices and
resolutions in one answer and in a saved file, and one of five reasons on a `not_evaluated`
finding. The workbench asks a Core for those answers with
`X-WuwaTerm-Review-Features: dense-128,reason-v1` on every review-v2 request, and
`/api/reviews` accepts up to 65,536 bytes (every other endpoint keeps 32,768) so a dense
request fits. The features are a client-side opt-in: the BFF forwards the header only when
the browser sent it, and a Core that does not implement them answers with at most 32
findings and no reason, which 0.4.0 still reads. Core requirements are otherwise the same
as for 0.3.0.

A long manuscript's term list now groups every segment's findings by term and lets one place
be handled on its own: adopt the official pair, mark it not a term, confirm it again, replace
only that occurrence with a candidate, or open an editor for that one segment's translation.
Segments that were not paired automatically are counted above the segment list, with a jump
to the first one that needs a manual split.

Windows 0.6.0 reads and writes v4. Windows 0.5.1 and Web 0.3.1 reject a v4 file with an
explicit error and keep the manuscript they already have open. A manuscript that fits v1, v2
or v3 is still written in that format, so old clients keep reading it.

## Version 0.4.1 and saved term groups

Web 0.4.1 changes what the term groups of a long manuscript read after you reopen a
saved `wuwaterm-manuscript-v3` or `v4` file. A place that came from the saved file stays
`pending` (待处理, and 已保存，尚未核对当前词典与规则) rather than `confirmed` until a live
review request shows that the Core's dictionary and matcher basis still equal the saved
basis, so the to-do filter lists that group instead of hiding it behind a confirmed
status, and the group counts how many of its places rest on a saved result. Choices,
renderings and per-place details are unchanged. The v3 and v4 file formats, the BFF
response shape, the Core and Windows contract pins and the Core requirements are the
same as for 0.4.0.

## Version 0.5.0 and layered review

Web 0.5.0 reads and writes `wuwaterm-manuscript-v5`
([specification](../contracts/manuscript-v5/SPEC.md)). A v5 file records the review
features a saved result was made with, so the result is reused only under the same
features; it accepts the `ambiguous_mention` reason on a `not_evaluated` finding and can
hold gap-tolerant segment records (`segmentation-v1-gaps`): when an edit leaves text
outside the aligned spans, only that gap needs a manual split and the aligned segments
keep their results. A manuscript is written
as v5 only when it holds such content; otherwise the lowest earlier format that fits is
written, as before. With a Core that lists `ambiguous-mention-v1`, a checked long
manuscript is saved as v5. Web 0.4.5 and earlier, and Windows 0.6.6 and earlier, reject a
v5 file; Windows 0.7.0 reads and writes v5.

The manuscript review pane now has three layers. Layer 1 is a deterministic structure
check that you start: empty translations, numbers, placeholders and tags, and paragraph
and line layout, segment by segment. It calls no model, and its results are not written
to the manuscript. The workbench shows it only when the Core API lists
`structure-check-v1`. The BFF forwards it through `/api/structure-checks` to the Core's
`POST /v1/structure-checks`, accepts up to 65,536 bytes there as on `/api/reviews`, and
admits each call as one review, so structure checks count against
`WUWATERM_LOCAL_LIMIT_REVIEWS_PER_DAY`. Without the capability the route answers 503
`structure_check_unavailable` and admits nothing. Layer 2 is the semantic review, still
experimental and off by default in Core: high- and medium-confidence issues come first,
low-confidence ones are folded at the end, and an unhandled issue that a Layer 1 finding
already describes is not raised again. Layer 3 is a reserved switch that sends and stores
nothing.

When the Core lists `ambiguous-mention-v1`, every review-v2 request asks for it with
`X-WuwaTerm-Review-Features: dense-128,reason-v1,ambiguous-mention-v1`; the BFF forwards
the header only as the client sent it and refuses `ambiguous-mention-v1` without
`reason-v1`. A one-character resonator name that Core could not settle then comes back
as `not_evaluated` with the reason `ambiguous_mention`; the workbench lists it separately,
after the judged findings, for you to adopt or ignore, and does not count it as a conflict
or problem.

Quick translation and manuscript translation are two layouts of one document: text over
2,000 characters on either side switches to manuscript translation in place. The My terms
panel holds a personal reference list in `wuwaterm-termbase-v1`. The list lives in page
memory, is imported and exported only as a file you choose, and a reload empties it; it
is not sent with translation or review requests and is not saved into manuscripts.

Core [v0.14.0](https://github.com/My-Denia/WuwaTerm/releases/tag/v0.14.0) is the release
0.5.0 is tested against, and it lists both `structure-check-v1` and
`ambiguous-mention-v1`. With a Core that lists neither, the structure check and the
separate single-character list stay hidden and the rest of the workbench works as before.

## Download the Linux x64 bundle

The standalone release candidate contains the server, browser assets and
dependency notices. It runs with Node 24 on Linux x64 without npm or a build
step. The API, its dictionary and the authenticated HTTPS proxy are separate
requirements described above. Choose a bundle built for the desired path prefix:
the root and `/private` builds are different artifacts. The prefix is recorded in
the bundle manifest and `bundle/BUILD-INFO.json`. A published GitHub Release
names that manifest `manifest-root.json` for the root bundle or
`manifest-prefix.json` for the prefix bundle; a local build output directory or
an Actions artifact keeps the name `manifest.json`.

Download the archive, manifest and checksums from the same trusted GitHub
Release, or the archive, `manifest.json` and `SHA256SUMS` from an Actions run or
a local build output directory. For a GitHub Release, the published asset names
are `manifest-root.json` with `SHA256SUMS-root` for the root bundle and
`manifest-prefix.json` with `SHA256SUMS-prefix` for the prefix bundle. Compare
the archive digest and source identity with the trusted publication or run, then
verify and extract the files. For the root v0.1.0 release bundle, for example:

```sh
sha256sum -c SHA256SUMS-root
tar -xzf wuwaterm-web-v0.1.0-linux-x64-root.tar.gz
cd bundle
```

For a prefix release bundle, run `sha256sum -c SHA256SUMS-prefix` instead. In a
local build output directory or an Actions artifact directory, the same three
files keep the names `manifest.json` and `SHA256SUMS`, so verify there with
`sha256sum -c SHA256SUMS`.

The checksums detect changes to these files; they are not a signature. After
loading the private environment below, run `node start.mjs` in the extracted
directory. `PORT` defaults to 3000 and `WUWATERM_WEB_BIND` defaults to
`127.0.0.1`. Set `WUWATERM_WEB_BASE_PATH` to the bundle's recorded prefix, or
leave it empty for a root build. The bundle includes `LICENSE` and the upstream
dependency license and notice files in `third-party-notices/`.

## Build from source and configure

To build from source, install Node 24 and npm 11.21.3 and then the locked
dependencies. The prefix is fixed into the
browser bundle at build time; leave it empty for the origin root. Rebuild when
changing it. It must be empty or a leading slash followed by one or more
slash-separated letters, digits, underscores or hyphens, with no trailing slash.
Run these commands in `web/`:

```sh
npm ci --no-audit
NEXT_PUBLIC_WUWATERM_BASE_PATH=/private npm run build:selfhost
```

The command produces `.next-selfhost/standalone/`, including the browser assets
and `public/`. The regular `npm run build` remains the public Sites build and
has separate output.

### Release a self-host bundle

Maintainers prepare Web releases from this repository with the **Web
release** workflow (`.github/workflows/web-release.yml`). Its candidate run
builds the dispatch commit itself, requires a full successful Web CI run for
that commit, reuses the workbench artifact, and assembles the root and prefix
bundles into one verified candidate artifact. A later publish run promotes
that candidate to an existing `web-v*` tag without rebuilding. The version in
`package.json` is only prepared by a version bump; a candidate is not a Git tag
or GitHub Release and may expire. The Core repository's `docs/web-release.md`
records the inputs, assets and verification.

`My-Denia/WuwaTerm-Web` still hosts the installer's 0.17.0-era links and keeps
its two-workflow emergency release process documented in that repository. This
repository publishes its own `web-v*` line with the candidate and publish runs
above. See [current releases and Sites deployment](../../docs/products.md).

Create a private environment file outside the repository with permissions that
allow only the service account to read it. Replace every placeholder; use the
same edge secret in this file and in the reverse proxy. The secret must be
32–128 letters, digits, underscores or hyphens. The URL below is an example,
not a service endpoint.

```text
WUWATERM_RUNTIME_MODE=selfhost
WUWATERM_WEB_ORIGIN=https://web.example.invalid
WUWATERM_WEB_EDGE_SECRET=REPLACE_WITH_A_RANDOM_EDGE_SECRET_OF_AT_LEAST_32_CHARACTERS
WUWATERM_WEB_BASE_PATH=/private
WUWATERM_API_BASE_URL=http://127.0.0.1:18789/
WUWATERM_SITE_DEVICE_TOKEN=REPLACE_WITH_CORE_DEVICE_TOKEN
WUWATERM_TRANSLATION_ENABLED=true
WUWATERM_LOCAL_DB_PATH=/var/lib/wuwaterm-web/pool.sqlite3
```

The example is for a `/private` build. For a root build leave
`WUWATERM_WEB_BASE_PATH` empty. `WUWATERM_WEB_ORIGIN` is the external HTTPS origin only, without the prefix or
trailing slash. `WUWATERM_WEB_BASE_PATH`, if set, must equal the build prefix.
The example API uses same-host loopback HTTP. For a protected HTTPS API, set
`WUWATERM_API_BASE_URL` to its exact base URL and
`WUWATERM_API_ALLOWED_HOST` to its lowercase hostname. URL credentials, query
strings, fragments and redirects are rejected. Keep both the edge secret and
device token on the server; they are not browser configuration. Environment
files and container configuration remain readable to the host administrator.

The DB path must be absolute, in an existing directory writable by the service
account. The runtime creates a new mode-0600 SQLite file, or opens its own
previously initialized database. It refuses unrelated databases. Do not point
it at the Core dictionary or device store. Startup fails when configuration or
the admission database is invalid.

After loading the environment into the service process, start a source build on loopback:

```sh
npm run start:selfhost
```

`PORT` defaults to 3000. `WUWATERM_WEB_BIND` defaults to `127.0.0.1`; use a
different bind only with equivalent network isolation. For a downloaded bundle,
use the `node start.mjs` command above.

## Docker on the API host

On Linux, host networking lets Web reach a Core API already bound to loopback;
it does not require exposing the API on all interfaces. Run both commands from
`web/`, which is the build context, and select the prefix at build time:

```sh
docker build --build-arg NEXT_PUBLIC_WUWATERM_BASE_PATH=/private -t wuwaterm-web:local .
docker run --network host --user "$(id -u):$(id -g)" \
  --env-file /secure/path/wuwaterm-web.env \
  --env HOSTNAME=127.0.0.1 --env PORT=3000 \
  --mount type=bind,src=/absolute/path/to/web-data,dst=/var/lib/wuwaterm-web \
  wuwaterm-web:local
```

Prepare a private, writable data directory before starting the container, and
put the container path `/var/lib/wuwaterm-web/pool.sqlite3` in the environment
file. The image runs as a non-root user by default; the example uses the host
user's numeric ID so it can write its own bind mount. The data directory and
environment file are not included in the image or build context.

## Reverse-proxy example

Configure TLS and the proxy's own authentication first. For example, an nginx
HTTPS server may route the `/private` build as follows. The included file must
be readable only by the proxy administrator and contain exactly a
`proxy_set_header X-WuwaTerm-Edge "<the shared edge secret>";` directive. The
directive replaces any client-supplied value. Protect the password file and
provision credentials using the proxy's normal administration procedure.

```nginx
location ~ ^/private(?:/|$) {
    client_max_body_size 4m; # a translation request carries the whole manuscript
    auth_basic "Private workbench";
    auth_basic_user_file /etc/nginx/private-workbench-users;
    include /etc/nginx/private-workbench-edge.conf;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_pass http://127.0.0.1:3000;
}
```

The proxy must forward the prefix unchanged and apply authentication and the
edge-header replacement to pages, API routes and static assets alike. For a
root build, use an equivalent authenticated `location /` instead. Do not
serve the generated static directory directly from an unauthenticated route.

## Limits, sessions and data

The local SQLite database stores aggregate admission windows and counts, not
manuscripts. A self-hosted instance has its own defaults, separate from the
public site's shared pool: 15 upstream requests per calendar minute, at most one
per second; 12 translations per calendar minute; and per UTC day 5,000 term
lookups, 1,000 translations, 500,000 translation input characters, 1,000
metadata requests and 2,000 reviews. Admissions count even if the upstream
request later fails.

The per-minute defaults are meant to sit under Core's own, so that a long
manuscript is slowed rather than interrupted. Core allows 30 requests per device
and 30 model calls in any 60 seconds by default, and a calendar-minute window
can admit up to twice its limit across a minute boundary. When this instance
refuses a request the workbench waits and continues by itself; when Core refuses
one, the run stops (`rate_limited`) or pauses (`llm_budget_exhausted`). One
translation can make more than one model call (a timeout fallback or a paragraph
repair), so a run with many of those can still reach Core's budget. The daily
defaults cap what a runaway script can spend on your model account. If you change
Core's `WUWATERM_API_RATE_LIMIT_PER_MINUTE` or
`WUWATERM_API_LLM_CALLS_PER_MINUTE`, keep these in step, and remember that other
clients of the same Core draw on its model-call budget too.

Configure positive integer overrides before starting the process:

```text
WUWATERM_LOCAL_LIMIT_UPSTREAM_PER_MINUTE
WUWATERM_LOCAL_LIMIT_TRANSLATIONS_PER_MINUTE
WUWATERM_LOCAL_LIMIT_TERMS_PER_DAY
WUWATERM_LOCAL_LIMIT_TRANSLATIONS_PER_DAY
WUWATERM_LOCAL_LIMIT_CHARACTERS_PER_DAY
WUWATERM_LOCAL_LIMIT_META_PER_DAY
WUWATERM_LOCAL_LIMIT_REVIEWS_PER_DAY
```

The Web session is an opaque, Secure, HttpOnly, SameSite=Strict cookie scoped to
the build prefix. It expires after 900 seconds by default; set
`WUWATERM_WEB_SESSION_TTL_SECONDS` to a positive number up to 86400 to change
it. Sessions are held in memory and end on restart. The language preference is
a separate cookie. Your proxy, Core API, operating system and model provider
may retain technical data under their own policies.

This is a new local admission database; public D1 quota and the legacy private
renderer are not migrated into it. Existing manuscript files remain usable in
the workbench. In self-host mode, the runtime also stores confirmed translation
memory entries in `tm.sqlite3` in the same directory as `WUWATERM_LOCAL_DB_PATH`
(alongside the admission database), following the same `data/` persistence,
mode-0600 permissions, and stop-before-copy backup/restore rules. Keep
`public/wasm/` in the standalone package. Both the Node store and browser
use the [same kernel](../../crates/README.md#personal-translation-memory)
to validate and export memory. If the module is missing, its digest differs
or an older store fails validation, the memory endpoint returns HTTP 503.
Restore the matching package and check a copy of the database before retrying.

Public Sites mode keeps translation memory in page memory. In both modes, clearing site data removes three kinds of saved information.

- **Send personal references** opt-in flag (`localStorage`, off by default, contains no user text).
- **Unfinished deliveries** use tab and browser storage to keep random numbers, manuscript identifiers and digests until receipt or UTC expiry. The retry identifier sent to the site is a random number. This storage holds no input or output text. See [delivery limits](sites.md#shared-pool-contract) for the scope of a retry.
- **Auto-save draft in this browser** (off by default): only after you enable it does the browser store the opt-in flag in `localStorage` and manuscripts from manuscript mode (the same `.wuwaterm` payload as “Save manuscript”, never standalone My terms or Translation memory) in `IndexedDB` on the user's device only, saving about 1 second after pausing and every 5 seconds while typing continuously (so an abrupt close or crash can still lose up to about 5 seconds of recent edits), with one-click restore on reload and replaced manuscripts kept as recoverable drafts. Turning the switch off clears all stored drafts and the preference immediately; “Clear local draft” deletes this tab's draft and unrecovered drafts without deleting drafts open in other tabs; clearing the manuscript deletes this tab's draft.

`0.27.0` and later add the columns `receipts` and `resends_used` to the
admission database the first time they start. They remember which parts of a
translation were counted that day, so that a part lost on the way is not counted
twice; they hold digests, never text. `0.26.0` and earlier refuse to start with
these columns. Before going back to one of them, stop the Web process and run:

~~~sh
sqlite3 /var/lib/wuwaterm-web/pool.sqlite3 \
  'ALTER TABLE shared_pool DROP COLUMN receipts; ALTER TABLE shared_pool DROP COLUMN resends_used;'
~~~

For an installation made with `deploy/setup.sh`, the file is
`state-web/data/pool.sqlite3` in the checkout; stop the container with
`docker stop wuwaterm-web` and run the command with `sudo`.

Without the `sqlite3` tool, move that file away instead, with `pool.sqlite3-wal` and
`pool.sqlite3-shm` if they are there: a new one is created, and the day's counts
start again from zero.

For `1.0.0` and later, upgrade the Core API to `0.43.0` or later first. With
an older Core nothing fails or goes missing, but if a translation is cut off with
1,801 to 2,000 characters left, continuing it can count one part twice. If you
installed with `deploy/setup.sh`, follow
[Upgrade WuwaTerm-Web](../../docs/self-hosting.md#upgrade-wuwaterm-web) from a
checkout of the new Core tag, not from the old one.

For a consistent quota backup, stop the Web process before
copying its SQLite databases, and restore them only while the process is stopped;
retain their owner-only permissions. Keep the Core API's dictionary, device store
and credentials under their own backup procedures.

// Live Core + fake LLM contract test for WB: knowledge-retrieval-v1 & prompt-references-v1 (Core ADR 0025).
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_PROMPT_REFERENCES,
} from '../../lib/knowledge-query.js';
import { createNodeEnvironment } from '../../lib/runtime/node.js';
import {
  parseKnowledgeQueryRequest,
  parseTranslationRequest,
  proxyCapabilitiesRequest,
  proxyKnowledgeQueryRequest,
  proxyTranslationRequest,
} from '../../lib/wuwaterm-proxy.js';
import { requireBackendRoot } from './backend-source.mjs';

const backendRoot = requireBackendRoot();
const helper = fileURLToPath(new URL('../helpers/core-knowledge-server.py', import.meta.url));

let child;
let environment;
let workdir;
let handshakeData;

function corePython() {
  const candidates = [
    process.env.WUWATERM_CORE_PYTHON,
    process.env.WUWATERM_CONTRACT_PYTHON,
    join(backendRoot, '.venv', 'bin', 'python'),
    'python3',
  ].filter(Boolean);
  for (const candidate of candidates) {
    const probe = spawnSync(candidate, ['-c', 'import fastapi, uvicorn, httpx, pytest, _wuwaterm_text_kernel'], { stdio: 'ignore' });
    if (probe.status === 0) return candidate;
  }
  assert.fail(
    'No Python has the pinned Core runtime dependencies (fastapi, uvicorn, httpx, pytest, _wuwaterm_text_kernel); set WUWATERM_CORE_PYTHON',
  );
}

function startCoreServer() {
  // The handshake carries the device token, so the helper writes it to the
  // private fd 3 pipe; stdout and stderr stay logs.
  const running = spawn(corePython(), ['-B', helper, backendRoot], { stdio: ['ignore', 'ignore', 'pipe', 'pipe'] });
  let first = '';
  let errors = '';
  running.stderr.setEncoding('utf8');
  running.stderr.on('data', chunk => { errors = (errors + chunk).slice(-8_000); });
  const control = running.stdio[3];
  const handshake = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`Core knowledge server did not start in 120s\n${errors}`)), 120_000);
    control.setEncoding('utf8');
    control.on('data', chunk => {
      if (first.includes('\n')) return;
      first += chunk;
      const end = first.indexOf('\n');
      if (end === -1) return;
      clearTimeout(timer);
      try { resolve(JSON.parse(first.slice(0, end))); }
      catch (err) { reject(new Error(`Invalid handshake: ${err.message}`)); }
    });
    running.on('error', err => { clearTimeout(timer); reject(err); });
    running.on('exit', code => { clearTimeout(timer); reject(new Error(`Core knowledge server exited with ${code}\n${errors}`)); });
  });
  return { running, handshake };
}

before(async () => {
  const started = startCoreServer();
  child = started.running;
  handshakeData = await started.handshake;
  assert.match(handshakeData.base_url, /^http:\/\/127\.0\.0\.1:[1-9][0-9]*\/$/u);
  assert.match(handshakeData.knowledge_revision, /^[0-9a-f]{64}$/u);
  assert.match(handshakeData.terms_db_revision, /^[0-9a-f]{64}$/u);
  workdir = mkdtempSync(join(tmpdir(), 'wuwaterm-web-live-knowledge-'));
  environment = createNodeEnvironment({
    WUWATERM_RUNTIME_MODE: 'selfhost',
    WUWATERM_TRANSLATION_ENABLED: 'true',
    WUWATERM_API_BASE_URL: handshakeData.base_url,
    WUWATERM_SITE_DEVICE_TOKEN: handshakeData.token,
    WUWATERM_LOCAL_DB_PATH: join(workdir, 'pool.sqlite3'),
    WUWATERM_LOCAL_LIMIT_UPSTREAM_PER_MINUTE: '60',
    WUWATERM_LOCAL_LIMIT_TRANSLATIONS_PER_MINUTE: '60',
  });
});

after(() => {
  try { environment?.DB.close(); } catch { /* ignore */ }
  if (workdir) rmSync(workdir, { recursive: true, force: true });
  if (!child || child.exitCode !== null) return;
  child.kill('SIGTERM');
  const deadline = setTimeout(() => child.kill('SIGKILL'), 10_000);
  child.once('exit', () => clearTimeout(deadline));
});

async function advanceSecond() {
  // Move shared_pool's 1/s gate back so sequential protocol tests do not sleep 1s each.
  await environment.DB.prepare('UPDATE shared_pool SET second_key = second_key - 5 WHERE id = 1').first();
}

test('live Core advertises knowledge-retrieval-v1 and prompt-references-v1 through BFF capabilities', async () => {
  const res = await proxyCapabilitiesRequest({ environment });
  assert.equal(res.status, 200);
  const body = await res.json();
  assert.ok(body.capabilities.includes(CAPABILITY_KNOWLEDGE_RETRIEVAL), JSON.stringify(body));
  assert.ok(body.capabilities.includes(CAPABILITY_PROMPT_REFERENCES), JSON.stringify(body));
});

test('live Core /v1/knowledge/query passes Web parser, BFF strict K1 validator, category filter, and terms 0-char quota', async () => {
  const req = new Request('https://web.example.test/api/knowledge/query', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ query: '  夜归冷凝', top_k: 5 }),
  });
  const parsed = await parseKnowledgeQueryRequest(req);
  assert.equal(parsed.ok, true);
  await advanceSecond();
  let sentBody = null;
  const res = await proxyKnowledgeQueryRequest({
    environment,
    input: parsed.input,
    fetchImpl: async (url, init) => {
      if (String(url).endsWith('/v1/knowledge/query')) sentBody = JSON.parse(init.body);
      return await fetch(url, init);
    },
  });
  const body = await res.json();
  assert.equal(res.status, 200, JSON.stringify(body));
  assert.deepEqual(sentBody, { query: '  夜归冷凝', mode: 'lexical', top_k: 5 });
  assert.equal(body.knowledge_revision, handshakeData.knowledge_revision);
  assert.equal(body.mode_used, 'lexical');
  assert.equal(body.source_provenance.terms_db_revision, handshakeData.terms_db_revision);
  assert.equal(body.source_provenance.source_game_version, '3.7.0');
  assert.ok(body.hits.length >= 2, JSON.stringify(body.hits));
  const rangers = body.hits.find(h => h.entity_id === 'faction:midnight_rangers');
  assert.ok(rangers, JSON.stringify(body.hits));
  assert.equal(rangers.lock_eligible, false);
  assert.equal(rangers.match_reason.evidence_kind, 'surface');
  assert.deepEqual(rangers.match_reason.matched_spans, [{ start: 2, end: 4 }]);
  assert.equal(rangers.contexts.length, 1);
  assert.equal(rangers.relations.length, 1);
  assert.equal(rangers.relations[0].related_entity_id, 'region:huanglong');

  const row = await environment.DB.prepare('SELECT terms_used, character_used, translation_used FROM shared_pool WHERE id = 1').first();
  assert.equal(row.terms_used, 1);
  assert.equal(row.character_used, 0);
  assert.equal(row.translation_used, 0);

  // Category filter passes through to live Core.
  await advanceSecond();
  const filteredRes = await proxyKnowledgeQueryRequest({
    environment,
    input: { query: '夜归冷凝', top_k: 5, categories: ['element'] },
  });
  const filtered = await filteredRes.json();
  assert.equal(filteredRes.status, 200, JSON.stringify(filtered));
  assert.equal(filtered.hits.length, 1);
  assert.equal(filtered.hits[0].entity_type, 'element');
  assert.equal(filtered.hits[0].en, 'Glacio');
});

test('live Core /v1/translations: ordinary 5-key unchanged, opt-in prompt_references and retrieval_mode work end to end', async () => {
  // 1. Plain translation keeps exact 5 keys.
  await advanceSecond();
  const plainParsed = await parseTranslationRequest(new Request('https://web.example.test/api/translations', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ text: '今汐带领夜归前进。', to: 'en' }),
  }));
  assert.equal(plainParsed.ok, true);
  const plainRes = await proxyTranslationRequest({ environment, input: plainParsed.input });
  const plainBody = await plainRes.json();
  assert.equal(plainRes.status, 200, JSON.stringify(plainBody));
  assert.deepEqual(Object.keys(plainBody).sort(), ['dictionary_miss', 'direction', 'kind', 'request_id', 'text']);
  assert.equal(plainBody.kind, 'llm');

  // 2. Opt-in include_prompt_references: true with context.retrieval_mode='lexical' returns real locked_term + domain_knowledge.
  await advanceSecond();
  const optInParsed = await parseTranslationRequest(new Request('https://web.example.test/api/translations', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      text: '今汐带领夜归前进。',
      to: 'en',
      context: { retrieval_mode: 'lexical' },
      include_prompt_references: true,
    }),
  }));
  assert.equal(optInParsed.ok, true);
  const optInRes = await proxyTranslationRequest({ environment, input: optInParsed.input });
  const optInBody = await optInRes.json();
  assert.equal(optInRes.status, 200, JSON.stringify(optInBody));
  assert.deepEqual(
    Object.keys(optInBody).sort(),
    ['dictionary_miss', 'direction', 'kind', 'prompt_references', 'request_id', 'text'],
  );
  assert.equal(optInBody.prompt_references.calls.length, 1);
  assert.equal(optInBody.prompt_references.calls[0].outcome, 'response_received');
  assert.equal(optInBody.prompt_references.calls[0].knowledge_revision, handshakeData.knowledge_revision);
  assert.deepEqual(optInBody.prompt_references.knowledge_revisions, [handshakeData.knowledge_revision]);
  assert.ok(
    optInBody.prompt_references.items.some(i => (i.kind === 'locked_term' || i.kind === 'dictionary_reference') && i.zh === '今汐' && i.en === 'Jinhsi'),
    JSON.stringify(optInBody.prompt_references.items),
  );
  assert.ok(
    optInBody.prompt_references.items.some(i => i.kind === 'domain_knowledge' && i.entity_id === 'faction:midnight_rangers'),
    JSON.stringify(optInBody.prompt_references.items),
  );

  // 3. context.retrieval_mode='off' suppresses domain_knowledge items.
  await advanceSecond();
  const offRes = await proxyTranslationRequest({
    environment,
    input: {
      text: '今汐带领夜归前进。',
      to: 'en',
      context: { retrieval_mode: 'off' },
      include_prompt_references: true,
    },
  });
  const offBody = await offRes.json();
  assert.equal(offRes.status, 200, JSON.stringify(offBody));
  assert.deepEqual(offBody.prompt_references.knowledge_revisions, []);
  assert.equal(offBody.prompt_references.items.some(i => i.kind === 'domain_knowledge'), false);

  // 4. Exact dictionary hit (no LLM call) with include_prompt_references: true returns empty arrays.
  await advanceSecond();
  const exactRes = await proxyTranslationRequest({
    environment,
    input: { text: '今汐', to: 'en', include_prompt_references: true },
  });
  const exactBody = await exactRes.json();
  assert.equal(exactRes.status, 200, JSON.stringify(exactBody));
  assert.equal(exactBody.kind, 'exact');
  assert.deepEqual(exactBody.prompt_references, {
    calls: [],
    items: [],
    knowledge_revisions: [],
    truncated: false,
  });
});

test('live Core KB degradation after capability caching surfaces 503 knowledge_unavailable through BFF', async () => {
  // Unlink the live companion knowledge.db while the BFF capability cache still lists knowledge-retrieval-v1.
  rmSync(handshakeData.knowledge_db_path, { force: true });
  await advanceSecond();
  const degradedRes = await proxyKnowledgeQueryRequest({
    environment,
    input: { query: '夜归', top_k: 3 },
  });
  const degradedBody = await degradedRes.json();
  assert.equal(degradedRes.status, 503, JSON.stringify(degradedBody));
  assert.equal(degradedBody.status, 'unavailable');
  assert.equal(degradedBody.reason, 'knowledge_unavailable');
  assert.ok(typeof degradedBody.request_id === 'string' && degradedBody.request_id.length > 0);
});

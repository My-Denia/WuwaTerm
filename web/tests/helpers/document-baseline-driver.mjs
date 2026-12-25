// Drives the real workbench controller, wired as app/components/document-workspace.tsx
// wires it, through the real same-origin proxy into a Core served by
// tests/_document_baseline.py. No network beyond loopback.
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { RuntimeStore } from '../../lib/runtime-store.ts';
import { createNodeEnvironment } from '../../lib/runtime/node.js';
import { poolStatus } from '../../lib/shared-pool.js';
import { resolveTmAutoReuseBasisFromRuntime, tmDisplayMatchBasis } from '../../lib/tm-live-provenance.ts';
import { createWorkbenchController } from '../../lib/workbench-controller.ts';
import { isRunActive } from '../../lib/workbench-store.ts';
import {
  parseDocumentTranslationRequest,
  parseReviewRequest,
  proxyCapabilitiesRequest,
  proxyDictionaryRequest,
  proxyDocumentTranslationRequest,
  proxyMetaRequest,
  proxyReviewRequest,
} from '../../lib/wuwaterm-proxy.js';

export const FIXTURES = fileURLToPath(new URL('../../../tests/fixtures/document-translation-baseline/', import.meta.url));
const HELPER = fileURLToPath(new URL('../../../tests/_document_baseline.py', import.meta.url));
const realFetch = globalThis.fetch;

// What the Web reads from the capabilities of a current Core with a knowledge
// database; a missing one would silently record a smaller request.
const REQUIRED_CAPABILITIES = [
  'user-memory-context-v1',
  'prompt-references-v1',
  'knowledge-retrieval-v1',
  'document-translation-v1',
];

export function loadText(spec) {
  if (spec === undefined || spec === null) return '';
  if (typeof spec === 'string') return spec;
  const text = spec.paragraphs
    ? spec.paragraphs.join('\n\n')
    : readFileSync(join(FIXTURES, 'texts', spec.file), 'utf8').replace(/\n$/u, '');
  if (spec.head === undefined && spec.from === undefined) return text;
  return text.split('\n\n').slice(spec.from ?? 0, spec.head).join('\n\n');
}

// The span of the index-th blank-line paragraph, in the code points the manuscript uses.
function paragraphSpan(text, index) {
  const paragraphs = text.split('\n\n');
  assert.ok(index < paragraphs.length, `no paragraph ${index}`);
  const start = Array.from(paragraphs.slice(0, index).map(item => `${item}\n\n`).join('')).length;
  return { start, end: start + Array.from(paragraphs[index]).length, text: paragraphs[index] };
}

function corePython(backendRoot) {
  const candidates = [
    process.env.WUWATERM_CORE_PYTHON,
    process.env.WUWATERM_CONTRACT_PYTHON,
    join(backendRoot, '.venv', 'bin', 'python'),
    'python3',
  ].filter(Boolean);
  const found = candidates.find(candidate =>
    spawnSync(candidate, ['-c', 'import fastapi, uvicorn, httpx, _wuwaterm_text_kernel'], { stdio: 'ignore' }).status === 0);
  assert.ok(found, 'No Python has the Core runtime dependencies; set WUWATERM_CORE_PYTHON');
  return found;
}

export async function startStack(backendRoot) {
  const child = spawn(corePython(backendRoot), ['-B', HELPER, backendRoot], { stdio: ['ignore', 'ignore', 'pipe', 'pipe'] });
  let errors = '';
  child.stderr.setEncoding('utf8');
  child.stderr.on('data', chunk => { errors = (errors + chunk).slice(-8_000); });
  const controlUrl = await new Promise((resolve, reject) => {
    let first = '';
    const timer = setTimeout(() => reject(new Error(`baseline stack did not start\n${errors}`)), 120_000);
    child.stdio[3].setEncoding('utf8');
    child.stdio[3].on('data', chunk => {
      first += chunk;
      if (!first.includes('\n')) return;
      clearTimeout(timer);
      resolve(JSON.parse(first.slice(0, first.indexOf('\n'))).control_url);
    });
    child.on('error', error => { clearTimeout(timer); reject(error); });
    child.on('exit', code => { clearTimeout(timer); reject(new Error(`baseline stack exited with ${code}\n${errors}`)); });
  });
  return {
    async control(action, body) {
      const response = await realFetch(`${controlUrl}/__control/${action}`, { method: 'POST', body: JSON.stringify(body) });
      const value = await response.json();
      assert.equal(response.status, 200, `${value.error}\n${errors}`);
      return value;
    },
    close() {
      if (child.exitCode !== null) return Promise.resolve();
      return new Promise(resolve => {
        const deadline = setTimeout(() => child.kill('SIGKILL'), 10_000);
        child.once('exit', () => { clearTimeout(deadline); resolve(); });
        child.kill('SIGTERM');
      });
    },
  };
}

// The Next route handlers under app/api/, without Next.
async function route(environment, request) {
  const { pathname } = new URL(request.url);
  if (pathname === '/api/documents/translations') {
    const parsed = await parseDocumentTranslationRequest(request);
    if (!parsed.ok) return parsed.response;
    return proxyDocumentTranslationRequest({ environment, input: parsed.input, signal: request.signal });
  }
  if (pathname === '/api/reviews') {
    const parsed = await parseReviewRequest(request);
    if (!parsed.ok) return parsed.response;
    return proxyReviewRequest({ environment, input: parsed.input, features: parsed.features });
  }
  if (pathname === '/api/capabilities') return proxyCapabilitiesRequest({ environment });
  if (pathname === '/api/dictionary') return proxyDictionaryRequest({ environment, forceRefresh: false });
  if (pathname === '/api/meta') return proxyMetaRequest({ environment, forceRefresh: false });
  if (pathname === '/api/pool') return poolStatus(environment);
  throw new Error(`the baseline does not route ${pathname}`);
}

async function idle(doc) {
  const deadline = Date.now() + 60_000;
  for (;;) {
    await new Promise(resolve => setTimeout(resolve, 5));
    const state = doc.getSnapshot();
    if (!state.translating && !state.tmPreparing && !state.inFlight && !isRunActive(state.run, state.pairTranslating)) return;
    assert.ok(Date.now() < deadline, `the workbench stayed busy: ${state.run.phase} ${JSON.stringify(state.error)}`);
  }
}

function chooseTerm(doc, step) {
  const report = doc.getSnapshot().reports.at(-1)?.report;
  assert.ok(report, 'check before choosing');
  const scalars = Array.from(doc.getSnapshot().draft.source);
  const finding = report.findings.find(item => scalars.slice(item.source_span.start, item.source_span.end).join('') === step.surface);
  assert.ok(finding, `no finding for ${step.surface}`);
  const candidate = step.target === null ? null : finding.candidates.find(item => item.en === step.target || item.zh === step.target);
  assert.notEqual(candidate, undefined, `no candidate ${step.target} for ${step.surface}`);
  const before = doc.getSnapshot().choices.length;
  doc.choose(finding, candidate);
  assert.equal(doc.getSnapshot().choices.length, before + 1, `the choice for ${step.surface} was not recorded`);
}

function chooseLongTerm(doc, step) {
  const record = doc.getSnapshot().semantic.long.records[step.segment];
  assert.ok(record?.result, `segment ${step.segment} has no term review`);
  const scalars = Array.from(doc.viewsFor().items[step.segment].sCore);
  const finding = record.result.findings.find(item => scalars.slice(...item.source).join('') === step.surface);
  assert.ok(finding, `no finding for ${step.surface}`);
  const candidate = step.target === null ? null : finding.candidates.find(item => item.en === step.target || item.zh === step.target);
  assert.notEqual(candidate, undefined, `no candidate ${step.target} for ${step.surface}`);
  assert.equal(doc.chooseLong(step.segment, { source: finding.source }, candidate), true, `the choice for ${step.surface} was not recorded`);
}

/** The texts a scenario types or loads, by the names its recording refers to them with. */
export function scenarioInputs(scenario) {
  const inputs = { source: loadText(scenario.source) };
  if (scenario.target !== undefined) inputs.target = loadText(scenario.target);
  scenario.steps.forEach((step, index) => {
    if (step.text !== undefined) inputs[`step${index}`] = loadText(step.text);
  });
  return inputs;
}

/** Run one scenario; `responses` replays frozen answers, `null` records new ones. */
export async function runScenario(stack, scenario, responses) {
  const inputs = scenarioInputs(scenario);
  const { source } = inputs;
  const core = await stack.control('start', {
    responses,
    defects: scenario.upstream?.defects ?? [],
    overrides: scenario.upstream?.overrides ?? [],
  });
  const workdir = mkdtempSync(join(tmpdir(), 'wuwaterm-document-baseline-web-'));
  const environment = createNodeEnvironment({
    WUWATERM_RUNTIME_MODE: 'selfhost',
    WUWATERM_TRANSLATION_ENABLED: 'true',
    WUWATERM_API_BASE_URL: `${core.base_url}/`,
    WUWATERM_SITE_DEVICE_TOKEN: core.token,
    WUWATERM_LOCAL_DB_PATH: join(workdir, 'pool.sqlite3'),
    ...Object.fromEntries([
      'UPSTREAM_PER_MINUTE', 'TRANSLATIONS_PER_MINUTE', 'TERMS_PER_DAY', 'TRANSLATIONS_PER_DAY',
      'CHARACTERS_PER_DAY', 'META_PER_DAY', 'REVIEWS_PER_DAY',
    ].map(name => [`WUWATERM_LOCAL_LIMIT_${name}`, '1000000'])),
  });
  let doc;
  let pauseAt = null;
  const failures = [];
  globalThis.fetch = async (input, init) => {
    const url = String(input instanceof Request ? input.url : input);
    if (!url.startsWith('/api/')) {
      const parsed = new URL(url);
      assert.equal(parsed.hostname, '127.0.0.1', `outbound request: ${url}`);
      // Match tests/_document_scenarios.py so the instant fake model stops cleanly at the pause boundary.
      if (pauseAt !== null && parsed.pathname.endsWith('/v1/documents/translations') && typeof init?.body === 'string') {
        init = { ...init, body: JSON.stringify({ ...JSON.parse(init.body), max_units: pauseAt }) };
      }
      return realFetch(input, init);
    }
    // The pool admits one upstream call per second; move its gate back instead of sleeping.
    await environment.DB.prepare('UPDATE shared_pool SET second_key = second_key - 5 WHERE id = 1').first();
    const settled = await route(environment, new Request(new URL(url, 'https://web.example.test'), init));
    if (!settled.ok) failures.push(`${url} ${settled.status} ${await settled.clone().text()}`);
    if (url === '/api/documents/translations' && pauseAt !== null && settled.ok && settled.body) {
      const targetUnit = pauseAt;
      let seenUnits = 0;
      let carry = '';
      const decoder = new TextDecoder();
      const body = settled.body.pipeThrough(new TransformStream({
        transform(chunk, controller) {
          carry += decoder.decode(chunk, { stream: true });
          const parts = carry.split('\n\n');
          carry = parts.pop() ?? '';
          for (const frame of parts) {
            if (/^event:\s*unit\b/mu.test(frame)) seenUnits += 1;
            if (pauseAt !== null && seenUnits === targetUnit && /^event:\s*(?:draft|segment)\b/mu.test(frame)) {
              pauseAt = null;
              doc.pauseRun();
            }
          }
          controller.enqueue(chunk);
        },
      }));
      return new Response(body, { status: settled.status, headers: settled.headers });
    }
    return settled;
  };
  try {
    const runtime = new RuntimeStore();
    doc = createWorkbenchController({
      initialLang: 'zh',
      fetchCapabilities: () => runtime.capabilities(),
      onPoolRefresh: () => runtime.refreshPool(),
      resolveTmAutoReuseBasis: liveLatest => resolveTmAutoReuseBasisFromRuntime(runtime, liveLatest),
      getTmServiceBasis: liveLatest => {
        const live = runtime.getSnapshot();
        return tmDisplayMatchBasis(live.dictionary, live.meta, liveLatest);
      },
    });
    doc.activate();
    const capabilities = await doc.loadCapabilities();
    for (const name of REQUIRED_CAPABILITIES) assert.ok(capabilities.includes(name), `capability ${name} is missing`);
    if (scenario.precedents === false) doc.setUsePrecedents(false);
    if (scenario.promptReferences === false) doc.setIncludePromptReferences(false);
    if (scenario.userReferences) doc.setSendUserMemoryReferences(true);
    if (scenario.tm) doc.setTmEntries(scenario.tm);
    if (scenario.termbase) doc.setTermbaseEntries(scenario.termbase);
    for (const profile of scenario.profiles ?? []) assert.equal(doc.upsertEntityProfile(profile).ok, true);
    if (scenario.direction) doc.setDirection(scenario.direction);
    for (const [index, step] of scenario.steps.entries()) {
      const draft = doc.getSnapshot().draft;
      pauseAt = step.pauseAtRequest ?? null;
      if (step.do === 'paste') doc.editText('source', source);
      else if (step.do === 'type-target') doc.editText('target', inputs.target);
      else if (step.do === 'manuscript') assert.equal(doc.setWorkspaceMode('manuscript'), true);
      else if (step.do === 'append-source') doc.editText('source', `${draft.source}\n\n${inputs[`step${index}`]}`);
      else if (step.do === 'align') {
        const target = step.target === null ? null : paragraphSpan(draft.target, step.target);
        assert.equal(doc.recordAlignment(paragraphSpan(draft.source, step.source), target, target === null), true);
      } else if (step.do === 'translate') await doc.translateInReview();
      else if (step.do === 'continue') await doc.startTranslateRun();
      else if (step.do === 'resume') doc.resumeRun();
      else if (step.do === 'replace-all') await doc.replaceTranslationByRun();
      else if (step.do === 'pair') await doc.translatePair(step.index);
      else if (step.do === 'check') await doc.check();
      else if (step.do === 'choose') chooseTerm(doc, step);
      else if (step.do === 'term-run') doc.startTermRun();
      else if (step.do === 'choose-long') chooseLongTerm(doc, step);
      else if (step.do === 'revise') {
        const current = doc.getSnapshot().draft.target;
        assert.ok(current.includes(step.find), `the translation has no ${step.find}`);
        doc.editText('target', current.replace(step.find, step.replace));
      } else throw new Error(`unknown step ${step.do}`);
      await idle(doc);
      const state = doc.getSnapshot();
      assert.deepEqual(failures, [], `step ${step.do}`);
      assert.equal(state.error, null, `step ${step.do}`);
      assert.equal(state.contextTrimmed, false, `step ${step.do}: the context was trimmed`);
      if (step.pauseAtRequest) assert.equal(state.run.phase, 'paused');
      else if (state.run.items.length) {
        assert.equal(state.run.stopCode, null, `step ${step.do} stopped (${state.run.phase}): ${state.run.stopCode}`);
        assert.deepEqual(state.run.items.filter(item => item.status !== 'done'), [], `step ${step.do} left work behind (${state.run.phase})`);
      }
    }
    return await stack.control('record', { inputs });
  } finally {
    doc?.dispose();
    globalThis.fetch = realFetch;
    environment.DB.close();
    rmSync(workdir, { recursive: true, force: true });
  }
}

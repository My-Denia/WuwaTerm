// What a document translation is charged, by the same cases over the public site's D1 and a self-host SQLite file.
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { Miniflare, convertV4MiniflareOptions } from 'miniflare';
import { createNodeEnvironment } from '../lib/runtime/node.js';
import { POOL_LIMITS } from '../lib/shared-pool.js';
import { proxyDocumentTranslationRequest } from '../lib/wuwaterm-proxy.js';
import { frame, frames, SSE_HEADERS, units } from './helpers/document-fake.mjs';
import { fixtureEnvironment } from './helpers/pool-fixture.mjs';

const LIMIT = POOL_LIMITS.charactersPerDay;
const [RUN, OTHER_RUN] = ['test-translation-1', 'test-translation-2'];
const stores = {
  async 'public D1'() {
    const mf = new Miniflare(convertV4MiniflareOptions({ workers: [{ name: 'pool', modules: true, script: 'export default {}', compatibilityDate: '2026-08-27', d1Databases: { DB: 'charge' } }], cf: false }));
    const db = await mf.getD1Database('DB', 'pool');
    const migrations = new URL('../drizzle/', import.meta.url);
    for (const name of readdirSync(migrations).filter(n => n.endsWith('.sql')).sort()) await db.prepare(readFileSync(new URL(name, migrations), 'utf8')).run();
    return { environment: fixtureEnvironment(db), close: () => mf.dispose() };
  },
  async 'self-host SQLite'() {
    const root = mkdtempSync(join(tmpdir(), 'wuwaterm-charge-'));
    const environment = createNodeEnvironment({
      WUWATERM_RUNTIME_MODE: 'selfhost', WUWATERM_LOCAL_DB_PATH: join(root, 'pool.sqlite'), WUWATERM_TRANSLATION_ENABLED: 'true',
      WUWATERM_API_BASE_URL: 'http://127.0.0.1:9000/', WUWATERM_SITE_DEVICE_TOKEN: 'SYNTHETIC_NODE_TEST_TOKEN',
      WUWATERM_LOCAL_LIMIT_CHARACTERS_PER_DAY: String(LIMIT),
    });
    return { environment, close() { environment.DB.close(); environment.TM_DB.close?.(); rmSync(root, { recursive: true, force: true }); } };
  },
};

const text = (...sizes) => sizes.map(([char, size]) => char.repeat(size)).join('\n\n');
const translated = (_, unit) => `EN ${unit.core_start}`;

for (const [name, open] of Object.entries(stores)) {
  test(`${name}: a unit is charged once, when its translation is sent`, async t => {
    const store = await open();
    t.after(() => store.close());
    const { environment } = store;
    const one = async sql => environment.DB.prepare(sql).first();
    const counts = async () => {
      const r = await one('SELECT character_used, translation_used, resends_used FROM shared_pool');
      return [r.character_used, r.translation_used, r.resends_used];
    };
    const used = async () => (await one('SELECT character_used FROM shared_pool')).character_used;
    const fill = left => one(`UPDATE shared_pool SET character_used = ${LIMIT - left} RETURNING id`);
    /** One request of the translation `run`; `answer` makes Core's frames, one chunk each. The minute gate is opened first: pacing is not what is tested here. */
    const ask = async (source, { run = RUN, done = [], scope, answer = body => frames(body, translated, { drafts: ['EN draft'] }) } = {}) => {
      await one('UPDATE shared_pool SET second_key = 0, minute_key = 0 RETURNING id');
      const input = { source, to: 'en', max_units: 100, include_drafts: true, ...(done.length ? { done } : {}), ...(scope ? { scope } : {}) };
      return proxyDocumentTranslationRequest({ environment, input, run, fetchImpl: async (url, init) => (url.pathname.endsWith('/v1/capabilities')
        ? Response.json({ api_version: 'v1', capabilities: ['document-translation-v1'], request_id: 'cap' })
        : new Response(ReadableStream.from(answer(JSON.parse(init.body))).pipeThrough(new TextEncoderStream()), { headers: SSE_HEADERS })) });
    };
    const read = async (source, options) => (await ask(source, options)).text();
    const sent = reply => [...reply.matchAll(/^event: segment/gmu)].length;

    const source = text(['北', 204], ['南', 1597], ['东', 218]);
    const done = units({ source }).slice(0, 2).map(unit => ({ start: unit.start, end: unit.end, origin: 'machine', target: 'EN' }));
    const failing = body => [...frames(body, translated, { drafts: ['EN draft'] }).slice(0, -2),
      frame('error', { request_id: 'r', code: 'llm_unavailable', message: 'down', retryable: true, usage: { model_calls: 1 } })];

    await t.test('drafts are free, however the unit ends', async () => {
      const reader = (await ask(source, { answer: body => failing(body).slice(0, -1) })).body.getReader();
      const decoder = new TextDecoder();
      let seen = '';
      while ((seen.match(/event: draft/gu) ?? []).length < 3) {
        const chunk = await reader.read();
        assert.equal(chunk.done, false, seen);
        seen += decoder.decode(chunk.value, { stream: true });
      }
      await reader.cancel();
      assert.equal(await used(), 204 + 1597, 'left while unit 3 was on screen as a draft');
      assert.match(await read(source, { done, answer: failing }), /llm_unavailable/u);
      assert.equal(await used(), 204 + 1597, 'Core failed on unit 3 after a draft');
    });

    await t.test('a unit that was charged goes out again for nothing, up to three times that day, for the same translation and text', async () => {
      assert.equal(sent(await read(source, { done })), 1);
      assert.equal(await used(), 2019);
      assert.equal(sent(await read(source, { done })), 1, 'its translation was lost on the way: resumed');
      assert.equal(sent(await read(source)), 3, 'the page was closed: pasted again');
      assert.equal(await used(), 2019);
      assert.equal(sent(await read(source)), 3);
      assert.equal(await used(), 2019);
      const spent = await read(source);
      assert.equal(sent(spent), 2);
      assert.match(spent, /"code":"translation_pool_exhausted"/u);
      assert.equal(await used(), 2019, 'a spent receipt cannot silently start another charge');

      await one('UPDATE shared_pool SET character_used = 0 RETURNING id');
      await read(text(['换', 218]));
      assert.equal(await used(), 218, 'other text of the same length');
      await read(text(['东', 218]), { run: OTHER_RUN });
      await read(text(['东', 218]), { run: null });
      assert.equal(await used(), 3 * 218, 'the same text for another translation, and for a page that sends no number');
      await one('UPDATE shared_pool SET day_key = day_key - 1 RETURNING id');
      await read(text(['东', 218]));
      assert.equal(await used(), 218, 'charged for yesterday');
    });

    await t.test('what was charged still goes out when the day is used up, and nothing else does', async () => {
      const run = 'test-translation-3';
      const [paid, unpaid] = [['付', 1500], ['未', 1000]];
      const source = text(paid, unpaid);
      const [first] = units({ source });
      await read(text(paid), { run });
      await fill(0);
      const noCharacters = await read(source, { run });
      assert.equal(sent(noCharacters), 1);
      assert.match(noCharacters, /"code":"translation_pool_exhausted"/u);
      assert.equal(await used(), LIMIT);

      // Characters are left, requests are not: only the charged unit, within as many requests again.
      const requests = (environment.WUWATERM_LOCAL_LIMITS ?? POOL_LIMITS).translationsPerDay;
      await fill(5000);
      await one(`UPDATE shared_pool SET translation_used = ${requests} RETURNING id`);
      assert.equal(sent(await read(source, { run })), 1);
      assert.equal(await used(), LIMIT - 5000);
      const done = [{ start: first.start, end: first.end, origin: 'machine', target: 'EN' }];
      assert.equal((await ask(source, { run, done })).status, 429, 'the page has all that was charged');
      assert.equal((await ask(source, { run: OTHER_RUN })).status, 429);
      assert.equal((await ask(source, { run: '' })).status, 429, 'an empty number is not everybody\'s');
      await one(`UPDATE shared_pool SET resends_used = ${requests} RETURNING id`);
      assert.equal((await ask(source, { run })).status, 429);
      await one('UPDATE shared_pool SET translation_used = 1, resends_used = 0 RETURNING id');
    });

    await t.test('a request is refused for no more work than its source takes to read', async () => {
      await fill(0);
      const before = await counts();
      const started = process.cpuUsage();
      const source = text(['长', 16_001]);
      const run = 'test-translation-4';
      const overlapping = Array.from({ length: 8000 }, (_, start) => ({ start, end: 16_000 }));
      assert.equal((await ask(source, { run, done: overlapping })).status, 400, 'invalid before quota admission');
      const done = overlapping.map(({ start }) => ({ start: 2 * start, end: 2 * start + 2, origin: 'machine', target: 'long' }));
      assert.equal((await ask(source, { run, done })).status, 429, 'adjacent ranges remain distinct');
      const { user } = process.cpuUsage(started);
      assert.ok(user < 1_000_000, `${user / 1000} ms for overlapping and adjacent ranges`);
      assert.deepEqual(await counts(), before);
      await fill(5000);
    });

    await t.test('identical units do not spend each other’s resends, including across a resume', async () => {
      const run = 'repeated-units';
      const repeated = text(...Array(5).fill(['风', 1100]));
      const received = units({ source: repeated }).slice(0, 3)
        .map(({ start, end }) => ({ start, end, origin: 'machine', target: 'EN' }));
      await fill(5500);
      assert.equal(sent(await read(repeated, { run })), 5);
      assert.equal(await used(), LIMIT);
      assert.equal(sent(await read(repeated, { run, done: received })), 2, 'the last two units still arrive with no room for new charges');
      assert.equal(await used(), LIMIT);
      await fill(5000);
      assert.equal(sent(await read(repeated, { run, done: received })), 2);
      assert.equal(await used(), LIMIT - 5000);
    });

    await t.test('an editor that kept the first unit can fetch the paid tail on one resend', async () => {
      const run = 'kept-first-unit';
      const original = text(['甲', 1900], ['乙', 200]);
      const tail = {
        run, done: [{ start: 0, end: 1800, origin: 'machine', target: 'One.' }],
        scope: [{ start: 1800, end: original.length }],
      };
      // Core keeps the original hard cuts on resume. Both subsequent
      // receipts matter, even though their combined length is below 1800.
      const resume = (source, reply = body => frames(body, translated)) =>
        read(source, { ...tail, answer: body => reply({ ...body, scope: undefined }) });
      await one('UPDATE shared_pool SET character_used=0, translation_used=0, resends_used=0 RETURNING id');
      assert.equal(sent(await read(original, { run })), 3);
      assert.deepEqual(await counts(), [2100, 1, 0]);
      assert.equal(sent(await resume(original, failing)), 1);
      assert.deepEqual(await counts(), [2100, 2, 0], 'an incomplete retry keeps its reservation');
      assert.equal(sent(await resume(original)), 2);
      assert.deepEqual(await counts(), [2100, 2, 1]);

      const edited = original.slice(0, 1800) + '丙'.repeat(100) + original.slice(1900);
      assert.equal(sent(await resume(edited)), 2);
      assert.deepEqual(await counts(), [2200, 3, 1], 'new first unit, paid last unit');
      assert.equal(sent(await resume(edited.replaceAll('乙', '丁'))), 2);
      assert.deepEqual(await counts(), [2400, 4, 1], 'paid first unit, new last unit');

      const max = (environment.WUWATERM_LOCAL_LIMITS ?? POOL_LIMITS).translationsPerDay;
      await one(`UPDATE shared_pool SET resends_used=${max} RETURNING id`);
      // Paid units, a new scope and no room to reclassify the request.
      assert.equal(sent(await resume(original.replaceAll('乙', '丁'))), 2);
      assert.deepEqual(await counts(), [2400, 5, max]);
    });

    await t.test('only a fully settled stream can replay all its units on one resend', async () => {
      const run = 'same-document-after-a-drop';
      const original = text(['风', 1100], ['风', 1100]);
      const changed = text(['风', 1100], ['雨', 1100]);
      await one('UPDATE shared_pool SET character_used=0, translation_used=0, resends_used=0 RETURNING id');
      // A draft of the final unit never certifies a complete delivery.
      assert.equal(sent(await read(original, { run, answer: failing })), 1);
      assert.deepEqual(await counts(), [1100, 1, 0]);
      // Lose the final frame after both settlements. The earlier unit took one resend.
      assert.equal(sent(await read(original, { run, answer: body => frames(body, translated).slice(0, -1) })), 2);
      assert.deepEqual(await counts(), [2200, 2, 0]);
      assert.equal(sent(await read(original, { run })), 2);
      assert.deepEqual(await counts(), [2200, 2, 1]);

      assert.equal(sent(await read(changed, { run })), 2);
      assert.deepEqual(await counts(), [3300, 3, 1]);
      // The first occurrence is now spent, even though the batch was paid.
      const spent = await read(original, { run });
      assert.equal(sent(spent), 0);
      assert.match(spent, /"code":"translation_pool_exhausted"/u);
      assert.deepEqual(await counts(), [3300, 3, 2]);

      const fresh = { run: 'another-document-with-identical-source' };
      assert.equal(sent(await read(original, fresh)), 2);
      assert.deepEqual(await counts(), [5500, 4, 2]);
      const max = (environment.WUWATERM_LOCAL_LIMITS ?? POOL_LIMITS).translationsPerDay;
      await one(`UPDATE shared_pool SET translation_used=${max} RETURNING id`);
      await fill(0);
      assert.equal(sent(await read(original, fresh)), 2);
      assert.deepEqual(await counts(), [LIMIT, max, 3]);
      await one('UPDATE shared_pool SET day_key=day_key-1 RETURNING id');
      assert.equal(sent(await read(original, fresh)), 2);
      assert.deepEqual(await counts(), [2200, 1, 0]);

      // A single 1,900-scalar scope inside a longer draft still needs two units.
      const last = { run: 'long-document-last-scope', scope: [{ start: 302, end: 2202 }] };
      assert.equal(sent(await read(original, last)), 2);
      assert.equal(sent(await read(original, last)), 2);
      assert.deepEqual(await counts(), [4098, 2, 1]);
    });

    await t.test('an exact resend preserves the last fresh request and never renews a spent receipt', async () => {
      const run = 'lost-single-passage';
      const max = (environment.WUWATERM_LOCAL_LIMITS ?? POOL_LIMITS).translationsPerDay;
      const counters = async () => {
        const r = await one('SELECT translation_used, resends_used FROM shared_pool');
        return [r.translation_used, r.resends_used];
      };
      await one(`UPDATE shared_pool SET translation_used=${max - 2}, resends_used=0 RETURNING id`);
      const before = await used();
      assert.equal(sent(await read('重试', { run })), 1);
      for (let i = 1; i <= 3; i++) {
        assert.equal(sent(await read('重试', { run })), 1);
        assert.deepEqual(await counters(), [max - 1, i]);
      }
      assert.equal((await ask('重试', { run })).status, 429);
      assert.equal(sent(await read('独立', { run })), 1);
      assert.deepEqual(await counters(), [max, 3]);
      assert.equal((await ask('其他', { run: 'another-number' })).status, 429);
      assert.equal(sent(await read('独立', { run })), 1);
      assert.deepEqual(await counters(), [max, 4]);
      assert.equal(await used(), before + 4);
      await one('UPDATE shared_pool SET translation_used = 1, resends_used = 0 RETURNING id');
    });

    await t.test('two connections with one request are charged once', async () => {
      const [before, requests, retries] = await counts();
      const both = [await ask(text(['西', 300])), await ask(text(['西', 300]))];
      for (const reply of await Promise.all(both.map(response => response.text()))) assert.equal(sent(reply), 1);
      assert.deepEqual(await counts(), [before + 300, requests + 1, retries + 1]);
    });

    await t.test('a charge whose answer is lost withholds the translation, and the next try pays at most once', async () => {
      const before = await used();
      const { DB } = environment;
      environment.DB = { prepare: sql => {
        const statement = DB.prepare(sql);
        if (!sql.includes('RETURNING character_used')) return statement;
        return { bind: (...values) => ({ async first() { await statement.bind(...values).first(); throw Error('lost'); } }) };
      } };
      const refused = await read(text(['中', 300]));
      environment.DB = DB;
      assert.match(refused, /"code":"internal".*"retryable":true/u);
      assert.equal(sent(refused), 0);
      assert.equal(sent(await read(text(['中', 300]))), 1);
      assert.equal(await used(), before + 300);
    });

    await t.test('the daily limit holds: a unit that does not fit is stopped before its first draft', async () => {
      await fill(2000);
      const reply = await read(text(['上', 1500], ['下', 1500]), { answer: body => frames(body, translated, { drafts: ['EN draft\n\nof the next unit'] }) });
      assert.equal(sent(reply), 1);
      assert.match(reply, /"code":"translation_pool_exhausted"/u);
      assert.equal((reply.match(/event: draft/gu) ?? []).length, 1);
      assert.equal(reply.includes('of the next unit'), false, 'a draft shows no more lines than its unit has');
      assert.equal(await used(), LIMIT - 500);
      const denied = await ask(text(['左', 600]), { run: OTHER_RUN });
      assert.equal(denied.status, 429);
      assert.equal((await denied.json()).reason, 'translation_pool_exhausted');

      // Two requests admitted against the same room: the second to finish is refused, never sent beyond the limit.
      await fill(2000);
      const both = [await ask(text(['前', 1500])), await ask(text(['后', 1500]))];
      const replies = await Promise.all(both.map(response => response.text()));
      assert.deepEqual(replies.map(sent).sort(), [0, 1]);
      assert.equal(await used(), LIMIT - 500);
    });

    await t.test('a unit that is only announced costs nothing, also on a new day', async () => {
      await fill(2000);
      await read(text(['春', 1500], ['秋', 1500]), { answer: async function* (body) {
        const [start, first, draft, segment, second, ...rest] = failing(body);
        yield* [start, first, draft, segment];
        await one('UPDATE shared_pool SET day_key = day_key - 1 RETURNING id');
        yield* [second, ...rest];
      } });
      assert.equal((await one('SELECT character_used * (day_key = unixepoch() / 86400) AS today FROM shared_pool')).today, 0);
      await one('UPDATE shared_pool SET day_key = unixepoch() / 86400 RETURNING id');
    });

    await t.test('a segment that arrives as the caller leaves is not charged', async () => {
      await fill(LIMIT);
      const early = (await ask(text(['夏', 1500]), { answer: body => [frames(body, translated).join('')] })).body.getReader();
      for (const event of ['start', 'unit']) assert.match(new TextDecoder().decode((await early.read()).value), new RegExp(`event: ${event}`, 'u'));
      await early.cancel();
      const reader = (await ask(text(['夏', 1500]), { answer: async function* (body) {
        const [start, unit, , segment] = frames(body, translated, { drafts: ['EN draft'] });
        yield start + unit + segment.trimEnd();
        await new Promise(() => {});
      } })).body.getReader();
      for (const event of ['start', 'unit']) assert.match(new TextDecoder().decode((await reader.read()).value), new RegExp(`event: ${event}`, 'u'));
      const next = reader.read();
      await new Promise(resolve => { setTimeout(resolve, 20); });
      await reader.cancel();
      assert.equal((await next).done, true);
      await new Promise(resolve => { setTimeout(resolve, 50); });
      assert.equal(await used(), 0);
    });
  });
}

import assert from 'node:assert/strict';
import test from 'node:test';
import { checkKey, checkOfficialTerm, recordCheck } from '../lib/check-official-term.ts';

test('a manual check sends only one trimmed source and maps the target direction to Core', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push([url, init.method, JSON.parse(init.body)]);
    return Response.json({
      request_id: 'test',
      direction: 'zh_to_en',
      matches: [{ direction: 'zh', source: '今汐', zh: '今汐', en: 'Jinhsi' }],
    });
  });
  assert.deepEqual(await checkOfficialTerm(' 今汐 ', 'en'), { zh: '今汐', en: 'Jinhsi' });
  assert.equal(await checkOfficialTerm(' ', 'zh'), 'failed');
  assert.deepEqual(requests, [['/api/terms/official-collisions', 'POST', { direction: 'zh_to_en', sources: ['今汐'] }]]);
});

test('only a valid empty reply means clear, never a failed or unrelated lookup', async t => {
  const reply = { request_id: 'test', direction: 'en_to_zh', matches: [] };
  const responses = [
    Response.json(reply, { status: 503 }),
    Response.json({ ...reply, direction: 'zh_to_en' }),
    Response.json({ ...reply, matches: [{ source: 'Other', direction: 'en', zh: '其他', en: 'Other' }] }),
    Response.json(reply),
  ];
  t.mock.method(globalThis, 'fetch', async () => responses.shift());
  for (const expected of ['failed', 'failed', 'failed', 'clear']) {
    assert.equal(await checkOfficialTerm('Echo', 'zh'), expected);
  }
});

test('opposite directions finish independently and late checks cannot replace a new revision', () => {
  const a = checkKey('A', 'zh');
  const b = checkKey(' A ', 'en');
  const first = Symbol(), second = Symbol(), latest = Symbol();
  let checks = { revision: null, results: new Map() };
  checks = recordCheck(checks, 'v1', a, first);
  checks = recordCheck(checks, 'v1', b, second);
  checks = recordCheck(checks, 'v1', b, second, 'clear');
  assert.equal(checks.results.get(a), first);
  assert.equal(checks.results.get(checkKey('A', 'en')), 'clear');
  checks = recordCheck(checks, 'v2', a, latest);
  assert.equal(checks.results.has(b), false);
  assert.equal(recordCheck(checks, 'v1', a, first, 'clear'), checks);
});

test('without a revision only the latest request survives, including a repeated source', () => {
  const first = Symbol(), latest = Symbol();
  let checks = { revision: null, results: new Map() };
  checks = recordCheck(checks, null, 'a', first);
  checks = recordCheck(checks, null, 'b', Symbol());
  checks = recordCheck(checks, null, 'a', latest);
  assert.equal(recordCheck(checks, null, 'a', first, 'clear'), checks);
  assert.deepEqual([...recordCheck(checks, null, 'a', latest, 'failed').results], [['a', 'failed']]);
});

// What the web workbench makes Core send the model, call by call, for long
// documents. UPDATE_DOCUMENT_BASELINE=1 re-records the expected requests.
import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { FIXTURES, runScenario, startStack } from '../helpers/document-baseline-driver.mjs';
import { requireBackendRoot } from './backend-source.mjs';

const backendRoot = requireBackendRoot();
const update = process.env.UPDATE_DOCUMENT_BASELINE === '1';
const json = path => JSON.parse(readFileSync(join(FIXTURES, path), 'utf8'));
const decode = record => record.responses.map(lines => lines.map(line => {
  assert.equal(typeof line, 'string', 'a frozen response is plain lines');
  return line.startsWith('§') ? record.blocks[line] : line;
}).join('\n'));

// The recorded bytes belong to one commit. CI also pairs this workspace with a
// pinned Core, and a released copy of it with the current Core; a later change to
// the prompts would turn those red without anything being wrong.
const sameCheckout = realpathSync(backendRoot)
  === realpathSync(fileURLToPath(new URL('../../../', import.meta.url)));

function registerScenarios() {
  let stack;
  before(async () => { stack = await startStack(backendRoot); });
  after(() => stack?.close());

  // Scenarios that share another's recording run after it, so a re-record compares against the new one.
  const files = readdirSync(join(FIXTURES, 'web')).sort();
  const shares = file => Number(Boolean(json(join('web', file)).sameCallsAs));
  for (const file of files.sort((a, b) => shares(a) - shares(b))) {
    const name = file.replace(/\.json$/u, '');
    test(`web document baseline: ${name}`, async () => {
      const scenario = json(join('web', file));
      const path = join('expected', 'web', file);
      const sameAs = scenario.sameCallsAs && join('expected', 'web', `${scenario.sameCallsAs}.json`);
      const recording = update && !sameAs;
      assert.ok(recording || existsSync(join(FIXTURES, sameAs ?? path)), `no recording for ${name}`);
      const expected = recording ? null : json(sameAs ?? path);
      const actual = await runScenario(stack, scenario, expected && decode(expected));
      for (const text of scenario.expect?.sent ?? []) {
        assert.ok(JSON.stringify(actual).includes(text), `no request carries ${text}`);
      }
      if (recording) {
        writeFileSync(join(FIXTURES, path), `${JSON.stringify(actual, null, 1)}\n`);
        return;
      }
      assert.equal(actual.calls.length, expected.calls.length, 'number of model calls');
      actual.calls.forEach((call, index) => assert.deepStrictEqual(call, expected.calls[index], `model call ${index + 1}`));
      assert.deepStrictEqual(actual.blocks, expected.blocks);
    });
  }
}

if (sameCheckout) registerScenarios();
else test('web document baseline', { skip: 'Core and the web workspace are not from the same checkout' }, () => {});

// What the web workbench makes Core send the model, call by call, for long
// documents. UPDATE_DOCUMENT_BASELINE=1 re-records the expected requests.
import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { FIXTURES, runScenario, scenarioInputs, startStack } from '../helpers/document-baseline-driver.mjs';
import { requireBackendRoot } from './backend-source.mjs';

const backendRoot = requireBackendRoot();
const update = process.env.UPDATE_DOCUMENT_BASELINE === '1';
const json = path => JSON.parse(readFileSync(join(FIXTURES, path), 'utf8'));
const decodeLines = (record, lines, inputs) => lines.map(line => {
  if (typeof line !== 'string') return Array.from(inputs[line.$in]).slice(...line.at).join('');
  return line.startsWith('§') ? record.blocks[line] : line;
}).join('\n');
const decodeResponses = record => record.responses.map(lines => decodeLines(record, lines, {}));
const decodeCalls = (record, inputs) => record.calls.map(call => ({
  ...call.params,
  messages: call.messages.map(message => ({ ...message, content: decodeLines(record, message.content, inputs) })),
}));

// Where the engine is meant to differ from the recorded Web: the lines of the decoded system messages that
// document-changes.json replaces (see the fixture's README).
const changes = json('document-changes.json');
function intended(calls, name) {
  for (const edit of [...changes[name] ?? []].reverse()) {
    const system = calls[edit.call - 1].messages[0];
    assert.equal(system.role, 'system');
    const lines = system.content.split('\n');
    lines.splice(edit.first - 1, edit.remove, ...edit.lines);
    system.content = lines.join('\n');
  }
  return calls;
}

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
      let expected = recording ? null : json(sameAs ?? path);
      // The manuscript now sends its short text as the quick workspace does, so it replays that recording.
      if (name === 'manuscript-memory-1900') expected = json(join('expected', 'web', 'quick-whole-1900.json'));
      const actual = await runScenario(stack, scenario, expected && decodeResponses(expected));
      for (const text of scenario.expect?.sent ?? []) {
        assert.ok(JSON.stringify(actual).includes(text), `no request carries ${text}`);
      }
      if (recording) {
        writeFileSync(join(FIXTURES, path), `${JSON.stringify(actual, null, 1)}\n`);
        return;
      }
      const inputs = scenarioInputs(scenario);
      const sent = decodeCalls(actual, inputs);
      const frozen = intended(decodeCalls(expected, inputs), name);
      assert.equal(sent.length, frozen.length, 'number of model calls');
      sent.forEach((call, index) => assert.deepStrictEqual(call, frozen[index], `model call ${index + 1}`));
    });
  }
}

if (sameCheckout) registerScenarios();
else test('web document baseline', { skip: 'Core and the web workspace are not from the same checkout' }, () => {});

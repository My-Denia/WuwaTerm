import assert from 'node:assert/strict';
import test from 'node:test';
import {
  errorGuidance,
  parseErrorReason,
  parseWorkbench,
  workbenchAdvancedCommands,
  workbenchOverrideNotice,
  workbenchPrimaryCommands,
  workbenchToggleLabel,
} from '../local/guidance.ts';

test('parseWorkbench accepts valid metadata, keeps --web-dir with null version, and degrades unknown platform', () => {
  assert.deepEqual(
    parseWorkbench({ version: '0.18.1', source: 'built-in', platform: 'windows' }),
    { version: '0.18.1', source: 'built-in', platform: 'windows' },
  );
  assert.deepEqual(
    parseWorkbench({ version: null, source: '--web-dir', platform: 'posix' }),
    { version: null, source: '--web-dir', platform: 'posix' },
  );
  assert.deepEqual(
    parseWorkbench({ version: '0.18.1', source: 'installed', platform: 'unknown-os' }),
    { version: '0.18.1', source: 'installed', platform: null },
  );

  for (const invalid of [undefined, null, 'built-in', [], {}, { version: '0.18.1', source: 'other', platform: 'posix' }, { version: 18, source: 'built-in', platform: 'posix' }]) {
    assert.equal(parseWorkbench(invalid), null);
  }
});

test('parseErrorReason allowlists known reasons and degrades unknown values to generic fallback', () => {
  const known = ['timeout', 'connection', 'transfer_interrupted', 'http_status', 'data_validation'];
  for (const reason of known) {
    assert.equal(parseErrorReason(reason), reason);
    assert.notEqual(errorGuidance(reason, 'zh'), errorGuidance(null, 'zh'));
    assert.notEqual(errorGuidance(reason, 'en'), errorGuidance(null, 'en'));
  }
  for (const unknown of [undefined, null, '', 'future_reason', 500, {}]) {
    assert.equal(parseErrorReason(unknown), null);
  }
});

test('copyable commands stay executable, --web-dir without version keeps override notice, and unknown platform guesses nothing', () => {
  for (const platform of ['windows', 'posix']) {
    const primary = workbenchPrimaryCommands(platform, 'zh');
    const advanced = workbenchAdvancedCommands(platform, 'zh');
    assert.equal(primary.length, 3);
    assert.ok(advanced);
    assert.equal(advanced.copyable.length, 2);
    for (const item of [...primary, ...advanced.copyable]) {
      assert.doesNotMatch(item.command, /<[^>]+>/);
    }
    assert.match(advanced.selectExample, /web select <version>$/);
  }

  assert.deepEqual(workbenchPrimaryCommands(null, 'zh'), []);
  assert.equal(workbenchAdvancedCommands(null, 'zh'), null);

  const override = { version: null, source: '--web-dir', platform: 'posix' };
  assert.match(workbenchToggleLabel(override, 'zh'), /--web-dir/);
  assert.ok(workbenchOverrideNotice(override, 'zh'));
  assert.equal(workbenchOverrideNotice({ version: '0.18.1', source: 'built-in', platform: 'posix' }, 'zh'), null);
});

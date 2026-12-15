import assert from 'node:assert/strict';
import test from 'node:test';
import {
  SOURCE_FAILURE_REASONS,
  errorGuidance,
  parseErrorReason,
  parseWorkbench,
  workbenchChecklist,
  workbenchCommands,
  workbenchOverrideNotice,
  workbenchSummaryText,
  workbenchTerminalGuide,
  workbenchToggleLabel,
} from '../local/guidance.ts';

test('parseWorkbench accepts valid payloads, allows --web-dir with null version, and rejects malformed values', () => {
  assert.deepEqual(
    parseWorkbench({ version: '0.18.1', source: 'built-in', platform: 'windows' }),
    { version: '0.18.1', source: 'built-in', platform: 'windows' },
  );
  assert.deepEqual(
    parseWorkbench({ version: ' 0.19.0 ', source: 'installed', platform: 'posix' }),
    { version: '0.19.0', source: 'installed', platform: 'posix' },
  );
  assert.deepEqual(
    parseWorkbench({ version: null, source: '--web-dir', platform: 'posix' }),
    { version: null, source: '--web-dir', platform: 'posix' },
  );
  assert.deepEqual(
    parseWorkbench({ version: '   ', source: '--web-dir', platform: 'windows' }),
    { version: null, source: '--web-dir', platform: 'windows' },
  );

  for (const invalid of [
    undefined,
    null,
    'built-in',
    [],
    {},
    { version: '0.18.1', source: 'unknown', platform: 'posix' },
    { version: '0.18.1', source: 'built-in', platform: 'darwin' },
    { version: 18, source: 'built-in', platform: 'posix' },
  ]) {
    assert.equal(parseWorkbench(invalid), null);
  }
});

test('parseErrorReason and errorGuidance allowlist known reasons and degrade unknown values', () => {
  assert.deepEqual(SOURCE_FAILURE_REASONS, [
    'timeout',
    'connection',
    'transfer_interrupted',
    'http_status',
    'data_validation',
  ]);
  for (const reason of SOURCE_FAILURE_REASONS) {
    assert.equal(parseErrorReason(reason), reason);
    assert.notEqual(errorGuidance(reason, 'zh'), errorGuidance(null, 'zh'));
    assert.notEqual(errorGuidance(reason, 'en'), errorGuidance(null, 'en'));
    assert.match(errorGuidance(reason, 'zh'), /重试/u);
    assert.match(errorGuidance(reason, 'en'), /Retry/);
  }
  for (const unknown of [undefined, null, '', 'future_reason', 500, {}]) {
    assert.equal(parseErrorReason(unknown), null);
  }
  assert.match(errorGuidance(null, 'zh'), /重试/u);
  assert.match(errorGuidance(null, 'en'), /Retry/);
});

test('explicit --web-dir without version still reports override precedence', () => {
  const info = { version: null, source: '--web-dir', platform: 'posix' };
  assert.match(workbenchToggleLabel(info, 'zh'), /--web-dir.*优先/u);
  assert.match(workbenchToggleLabel(info, 'en'), /--web-dir.*override/i);
  assert.match(workbenchSummaryText(info, 'zh'), /最高优先级/u);
  assert.match(workbenchOverrideNotice(info, 'zh') ?? '', /去掉 --web-dir/u);
  assert.match(workbenchOverrideNotice(info, 'en') ?? '', /without --web-dir/i);
  assert.equal(workbenchOverrideNotice({ version: '0.18.1', source: 'built-in', platform: 'posix' }, 'zh'), null);
});

test('platform commands and update guidance cover CLI subcommands, safety reminders, and restart flow', () => {
  const win = workbenchCommands('windows', 'zh').map(item => item.command);
  assert.deepEqual(win, [
    '.\\wuwaterm-core.exe web check',
    '.\\wuwaterm-core.exe web update',
    '.\\wuwaterm-core.exe web select <version>',
    '.\\wuwaterm-core.exe web restore',
    '.\\wuwaterm-core.exe',
  ]);
  const posix = workbenchCommands('posix', 'en').map(item => item.command);
  assert.deepEqual(posix, [
    './wuwaterm-core web check',
    './wuwaterm-core web update',
    './wuwaterm-core web select <version>',
    './wuwaterm-core web restore',
    './wuwaterm-core',
  ]);

  assert.match(workbenchTerminalGuide('windows', 'zh').where, /PowerShell.*Ctrl\+C.*Workbench/u);
  assert.match(workbenchTerminalGuide('posix', 'en').where, /wuwaterm-core.*Ctrl\+C.*Workbench/);

  const zhChecklist = workbenchChecklist('zh').join(' ');
  assert.match(zhChecklist, /保存.*术语编辑/u);
  assert.match(zhChecklist, /稿件.*TM.*个人词表.*确认/u);
  assert.match(zhChecklist, /保留.*旧页.*新页.*导入.*核对/u);
  assert.match(zhChecklist, /官方词库.*保留.*模型.*重新填写/u);
  assert.match(zhChecklist, /不会自动停机或刷新.*复制命令/u);
  // Keep copy distinct from the expired-session smoke locator (/回到终端/).
  assert.doesNotMatch(zhChecklist + workbenchTerminalGuide('windows', 'zh').where + workbenchTerminalGuide('posix', 'zh').where, /回到终端/u);
});

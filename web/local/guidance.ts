export type LocalLang = 'zh' | 'en';

export type WorkbenchSource = 'built-in' | 'installed' | '--web-dir';
export type WorkbenchPlatform = 'windows' | 'posix';

export type WorkbenchInfo = {
  version: string | null;
  source: WorkbenchSource;
  platform: WorkbenchPlatform | null;
};

export type WorkbenchCommand = {
  id: 'check' | 'update' | 'start' | 'status' | 'restore';
  label: string;
  command: string;
  hint?: string;
};

const FAILURE_GUIDANCE = {
  timeout: [
    '下载超时。请点击「重试」。',
    'Download timed out. Click Retry.',
  ],
  connection: [
    '无法连接下载源。请检查网络或代理后点击「重试」。',
    'Could not connect to the download source. Check your network or proxy, then click Retry.',
  ],
  transfer_interrupted: [
    '下载中途断开，未写入数据。请点击「重试」。',
    'Download was interrupted before writing data. Click Retry.',
  ],
  http_status: [
    '下载源返回异常状态。请稍后点击「重试」。',
    'The download source returned an HTTP error. Wait a moment and click Retry.',
  ],
  data_validation: [
    '下载内容未通过校验，未应用本次更新。请点击「重试」。',
    'Downloaded data failed validation and was not applied. Click Retry.',
  ],
} as const;

export type SourceFailureReason = keyof typeof FAILURE_GUIDANCE;

const FALLBACK_GUIDANCE = [
  '数据更新未完成，未应用本次更新。请点击「重试」。',
  'Data update did not finish and was not applied. Click Retry.',
] as const;

const WORKBENCH_SOURCES: Record<WorkbenchSource, readonly [zh: string, en: string]> = {
  'built-in': ['内置', 'Built-in'],
  installed: ['已安装', 'Installed'],
  '--web-dir': ['--web-dir', '--web-dir'],
};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function parseWorkbench(raw: unknown): WorkbenchInfo | null {
  if (!isPlainObject(raw)) return null;
  const { version, source, platform } = raw;
  if (typeof source !== 'string' || !Object.hasOwn(WORKBENCH_SOURCES, source)) return null;
  if (version !== null && version !== undefined && typeof version !== 'string') return null;
  const normalizedVersion = typeof version === 'string' ? version.trim() || null : null;
  const normalizedPlatform: WorkbenchPlatform | null =
    platform === 'windows' || platform === 'posix' ? platform : null;
  return {
    version: normalizedVersion,
    source: source as WorkbenchSource,
    platform: normalizedPlatform,
  };
}

export function parseErrorReason(raw: unknown): SourceFailureReason | null {
  if (typeof raw !== 'string') return null;
  return Object.hasOwn(FAILURE_GUIDANCE, raw) ? (raw as SourceFailureReason) : null;
}

export function errorGuidance(reason: SourceFailureReason | null, lang: LocalLang): string {
  const pair = reason ? FAILURE_GUIDANCE[reason] : FALLBACK_GUIDANCE;
  return lang === 'zh' ? pair[0] : pair[1];
}

export function workbenchToggleLabel(info: WorkbenchInfo, lang: LocalLang): string {
  const zh = lang === 'zh';
  if (info.source === '--web-dir') {
    if (info.version) {
      return zh ? `界面 ${info.version} · --web-dir（优先）` : `UI ${info.version} · --web-dir (override)`;
    }
    return zh ? '界面 --web-dir（优先）' : 'UI --web-dir (override)';
  }
  const source = zh ? WORKBENCH_SOURCES[info.source][0] : WORKBENCH_SOURCES[info.source][1];
  if (info.version) {
    return zh ? `界面 ${info.version} · ${source}` : `UI ${info.version} · ${source}`;
  }
  return zh ? `界面 · ${source}` : `UI · ${source}`;
}

export function workbenchSummaryText(info: WorkbenchInfo, lang: LocalLang): string {
  const zh = lang === 'zh';
  const version = info.version ?? (zh ? '未记录版本' : 'Version unknown');
  const source = info.source === '--web-dir'
    ? (zh ? '显式目录 --web-dir（最高优先级）' : 'Explicit --web-dir (highest precedence)')
    : info.source === 'installed'
      ? (zh ? '已安装（优先于内置）' : 'Installed (overrides built-in)')
      : (zh ? '内置（随 Core 附带）' : 'Built-in (bundled with Core)');
  return `${version} · ${source}`;
}

export function workbenchOverrideNotice(info: WorkbenchInfo, lang: LocalLang): string | null {
  if (info.source !== '--web-dir') return null;
  if (lang === 'zh') {
    return `当前以 --web-dir 启动${info.version ? '' : '（无版本号）'}，始终优先于内置与已安装版本；CLI 更新或切换后，重启时仅去掉 --web-dir，保留其他启动参数（如自定义 --data-dir）。`;
  }
  return `Started with --web-dir${info.version ? '' : ' (no version)'}, which always overrides built-in and installed builds; after CLI updates or switches, restart removing only --web-dir while keeping other startup flags (such as a custom --data-dir).`;
}

function executableFor(platform: WorkbenchPlatform): string {
  return platform === 'windows' ? '.\\wuwaterm-core.exe' : './wuwaterm-core';
}

export function workbenchPrimaryCommands(
  platform: WorkbenchPlatform | null,
  lang: LocalLang,
): WorkbenchCommand[] {
  if (!platform) return [];
  const bin = executableFor(platform);
  const zh = lang === 'zh';
  return [
    { id: 'check', label: zh ? '检查更新' : 'Check', command: `${bin} web check` },
    { id: 'update', label: zh ? '更新界面' : 'Update', command: `${bin} web update` },
    {
      id: 'start',
      label: zh ? '默认启动' : 'Default start',
      command: bin,
      hint: zh
        ? '仅适用于默认启动；如使用了自定义 --data-dir 等启动参数，请保留原参数重启（切换界面时仅去掉 --web-dir）。'
        : 'Default launch only; if you use custom startup flags such as --data-dir, keep them when restarting (remove only --web-dir).',
    },
  ];
}

export function workbenchAdvancedCommands(
  platform: WorkbenchPlatform | null,
  lang: LocalLang,
): { copyable: WorkbenchCommand[]; selectExample: string } | null {
  if (!platform) return null;
  const bin = executableFor(platform);
  const zh = lang === 'zh';
  return {
    copyable: [
      { id: 'status', label: zh ? '查看已装版本' : 'Installed status', command: `${bin} web status` },
      { id: 'restore', label: zh ? '恢复内置' : 'Restore built-in', command: `${bin} web restore` },
    ],
    selectExample: `${bin} web select <version>`,
  };
}

export function workbenchTerminalGuide(
  platform: WorkbenchPlatform | null,
  lang: LocalLang,
): { heading: string; where: string } {
  const zh = lang === 'zh';
  if (platform === 'windows') {
    return {
      heading: zh ? '终端更新（Windows PowerShell）' : 'Terminal update (Windows PowerShell)',
      where: zh
        ? '在解压后的 wuwaterm-core 目录打开 PowerShell 执行；完成后在原终端按 Ctrl+C 停止旧服务，沿用原启动参数（含自定义 --data-dir；切换界面仅去掉 --web-dir）重启，并打开新打印的 Workbench 地址。'
        : 'Run in PowerShell inside the unpacked wuwaterm-core folder. Then press Ctrl+C in the original terminal, restart Core keeping your original startup flags (including any custom --data-dir; remove only --web-dir), and open the new Workbench URL.',
    };
  }
  if (platform === 'posix') {
    return {
      heading: zh ? '终端更新（Linux / macOS 终端）' : 'Terminal update (Linux / macOS terminal)',
      where: zh
        ? '在解压后的 wuwaterm-core 目录打开终端执行；完成后在原终端按 Ctrl+C 停止旧服务，沿用原启动参数（含自定义 --data-dir；切换界面仅去掉 --web-dir）重启，并打开新打印的 Workbench 地址。'
        : 'Run in a terminal inside the unpacked wuwaterm-core folder. Then press Ctrl+C in the original terminal, restart Core keeping your original startup flags (including any custom --data-dir; remove only --web-dir), and open the new Workbench URL.',
    };
  }
  return {
    heading: zh ? '终端更新' : 'Terminal update',
    where: zh
      ? '未识别当前系统平台，不提供预设命令。请在解压后的 wuwaterm-core 目录用对应可执行文件运行 web check、web update、web status、web select <version> 或 web restore；完成后按 Ctrl+C 停止旧服务，沿用原启动参数（含自定义 --data-dir；切换界面仅去掉 --web-dir）重启并打开新打印的 Workbench 地址。'
      : 'Platform not identified, so no preset commands are shown. Run web check, web update, web status, web select <version>, or web restore with your wuwaterm-core executable in its unpacked folder, then stop Core with Ctrl+C, restart it keeping your original startup flags (including any custom --data-dir; remove only --web-dir), and open the new Workbench URL.',
  };
}

export function workbenchChecklist(lang: LocalLang): string[] {
  if (lang === 'zh') {
    return [
      '先保存术语修改，下载稿件、翻译记忆和我的术语并确认已保存。',
      '保留旧页，在新地址打开并导入核对后再关旧页。',
      '官方词典会保留；本次模型设置重启后需重填。',
      '本页不会自动停机或刷新；断连后仍可查看和复制命令。',
    ];
  }
  return [
    'Save term edits, download manuscript, translation memory, and My terms, and verify the files.',
    'Keep this tab open until you import and verify everything in the new tab.',
    'The official dictionary is kept; session model settings must be re-entered after restart.',
    'This page never stops Core or reloads; commands stay viewable and copyable after disconnect.',
  ];
}

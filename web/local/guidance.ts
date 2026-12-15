export type LocalLang = 'zh' | 'en';

export const WORKBENCH_SOURCES = ['built-in', 'installed', '--web-dir'] as const;
export type WorkbenchSource = (typeof WORKBENCH_SOURCES)[number];

export const WORKBENCH_PLATFORMS = ['windows', 'posix'] as const;
export type WorkbenchPlatform = (typeof WORKBENCH_PLATFORMS)[number];

export type WorkbenchInfo = {
  version: string | null;
  source: WorkbenchSource;
  platform: WorkbenchPlatform;
};

export const SOURCE_FAILURE_REASONS = [
  'timeout',
  'connection',
  'transfer_interrupted',
  'http_status',
  'data_validation',
] as const;
export type SourceFailureReason = (typeof SOURCE_FAILURE_REASONS)[number];

export type WorkbenchCommand = {
  id: 'check' | 'update' | 'select' | 'restore' | 'start';
  label: string;
  command: string;
};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isWorkbenchSource(value: unknown): value is WorkbenchSource {
  return value === 'built-in' || value === 'installed' || value === '--web-dir';
}

function isWorkbenchPlatform(value: unknown): value is WorkbenchPlatform {
  return value === 'windows' || value === 'posix';
}

export function parseWorkbench(raw: unknown): WorkbenchInfo | null {
  if (!isPlainObject(raw)) return null;
  const { version, source, platform } = raw;
  if (!isWorkbenchSource(source) || !isWorkbenchPlatform(platform)) return null;
  if (version !== null && version !== undefined && typeof version !== 'string') return null;
  const normalizedVersion = typeof version === 'string' ? version.trim() || null : null;
  return { version: normalizedVersion, source, platform };
}

export function parseErrorReason(raw: unknown): SourceFailureReason | null {
  if (typeof raw !== 'string') return null;
  return (SOURCE_FAILURE_REASONS as readonly string[]).includes(raw)
    ? (raw as SourceFailureReason)
    : null;
}

export function errorGuidance(reason: SourceFailureReason | null, lang: LocalLang): string {
  const zh = lang === 'zh';
  switch (reason) {
    case 'timeout':
      return zh
        ? '下载超时。请检查网络连接后点击「重试」；若网络较慢或使用代理，可稍后再试。'
        : 'Download timed out. Check your connection and click Retry, or try again in a moment if your network or proxy is slow.';
    case 'connection':
      return zh
        ? '无法连接下载源。请检查网络、代理或防火墙是否允许访问 GitHub 后点击「重试」。'
        : 'Could not reach the download source. Check your network, proxy, or firewall access to GitHub, then click Retry.';
    case 'transfer_interrupted':
      return zh
        ? '下载中途断开，本次数据未写入。请确认网络稳定后点击「重试」。'
        : 'Download was interrupted before data was written. Make sure your connection is stable, then click Retry.';
    case 'http_status':
      return zh
        ? '下载源返回异常响应，可能是远端临时限流或服务波动。请稍候片刻再点击「重试」。'
        : 'The download source returned an error response, likely due to temporary rate limiting or an upstream outage. Wait a moment and click Retry.';
    case 'data_validation':
      return zh
        ? '下载的数据未通过校验，未应用本次更新。通常是传输损坏或代理改写响应，请点击「重试」；若反复出现，请检查代理或网络环境。'
        : 'Downloaded data failed validation and was not applied. This usually means a corrupted transfer or a proxy altering responses. Click Retry, or check your proxy and network if it repeats.';
    default:
      return zh
        ? '下载或构建未完成，未应用本次更新。请检查网络和本地磁盘空间后点击「重试」。'
        : 'Download or build did not finish and was not applied. Check your network and local disk space, then click Retry.';
  }
}

export function workbenchSourceLabel(source: WorkbenchSource, lang: LocalLang): string {
  if (source === '--web-dir') return '--web-dir';
  if (source === 'installed') return lang === 'zh' ? '已安装' : 'Installed';
  return lang === 'zh' ? '内置' : 'Built-in';
}

export function workbenchToggleLabel(info: WorkbenchInfo, lang: LocalLang): string {
  const zh = lang === 'zh';
  if (info.source === '--web-dir') {
    if (info.version) {
      return zh ? `界面 ${info.version} · --web-dir（优先）` : `UI ${info.version} · --web-dir (override)`;
    }
    return zh ? '界面 --web-dir（优先）' : 'UI --web-dir (override)';
  }
  const source = workbenchSourceLabel(info.source, lang);
  if (info.version) {
    return zh ? `界面 ${info.version} · ${source} · 更新` : `UI ${info.version} · ${source} · Update`;
  }
  return zh ? `界面版本未知 · ${source} · 更新` : `UI version unknown · ${source} · Update`;
}

export function workbenchSummaryText(info: WorkbenchInfo, lang: LocalLang): string {
  const zh = lang === 'zh';
  const version = info.version ?? (zh ? '未记录版本' : 'Version unknown');
  const source = info.source === '--web-dir'
    ? (zh ? '显式目录 --web-dir（始终最高优先级）' : 'Explicit --web-dir (always highest precedence)')
    : info.source === 'installed'
      ? (zh ? '已安装版本（优先于内置版本）' : 'Installed (takes precedence over built-in)')
      : (zh ? '内置版本（随 Core 附带）' : 'Built-in (bundled with Core)');
  return `${version} · ${source}`;
}

export function workbenchOverrideNotice(info: WorkbenchInfo, lang: LocalLang): string | null {
  if (info.source !== '--web-dir') return null;
  if (lang === 'zh') {
    return `当前以 --web-dir 启动${info.version ? '' : '（该目录未包含版本号）'}，它会始终覆盖内置和已安装版本。使用 CLI 更新或切换后，下次启动请去掉 --web-dir 才会生效。`;
  }
  return `Started with --web-dir${info.version ? '' : ' (no version metadata found)'}, which always overrides built-in and installed builds. After updating or switching via CLI, start Core without --web-dir for the change to take effect.`;
}

export function workbenchCommands(platform: WorkbenchPlatform, lang: LocalLang): WorkbenchCommand[] {
  const bin = platform === 'windows' ? '.\\wuwaterm-core.exe' : './wuwaterm-core';
  const zh = lang === 'zh';
  return [
    { id: 'check', label: zh ? '检查更新' : 'Check', command: `${bin} web check` },
    { id: 'update', label: zh ? '更新界面' : 'Update', command: `${bin} web update` },
    { id: 'select', label: zh ? '切换版本' : 'Select', command: `${bin} web select <version>` },
    { id: 'restore', label: zh ? '恢复内置' : 'Restore', command: `${bin} web restore` },
    { id: 'start', label: zh ? '重新启动' : 'Restart', command: bin },
  ];
}

export function workbenchTerminalGuide(platform: WorkbenchPlatform, lang: LocalLang): {
  heading: string;
  where: string;
  selectHint: string;
} {
  const zh = lang === 'zh';
  if (platform === 'windows') {
    return {
      heading: zh ? '终端命令（Windows PowerShell）' : 'Terminal commands (Windows PowerShell)',
      where: zh
        ? '在解压后的 wuwaterm-core 目录打开 PowerShell 执行。完成后在原终端窗口按 Ctrl+C 停止旧服务，运行 .\\wuwaterm-core.exe 重新启动，并从新打印的 Workbench 启动地址打开新页面。'
        : 'Run these in PowerShell inside the unpacked wuwaterm-core folder. Then press Ctrl+C in the original terminal to stop the old process, start .\\wuwaterm-core.exe again, and open the newly printed Workbench launch URL.',
      selectHint: zh
        ? '切换已安装版本时，请将 <version> 替换为目标版本号（如 0.18.1）。'
        : 'When selecting an installed build, replace <version> with the target version (for example 0.18.1).',
    };
  }
  return {
    heading: zh ? '终端命令（Linux / macOS 终端）' : 'Terminal commands (Linux / macOS terminal)',
    where: zh
      ? '在解压后的 wuwaterm-core 目录打开终端执行。完成后在原终端窗口按 Ctrl+C 停止旧服务，运行 ./wuwaterm-core 重新启动，并从新打印的 Workbench 启动地址打开新页面。'
      : 'Run these in a terminal inside the unpacked wuwaterm-core folder. Then press Ctrl+C in the original terminal to stop the old process, start ./wuwaterm-core again, and open the newly printed Workbench launch URL.',
    selectHint: zh
      ? '切换已安装版本时，请将 <version> 替换为目标版本号（如 0.18.1）。'
      : 'When selecting an installed build, replace <version> with the target version (for example 0.18.1).',
  };
}

export function workbenchChecklist(lang: LocalLang): string[] {
  if (lang === 'zh') {
    return [
      '先保存当前术语编辑，再下载稿件、翻译记忆（TM）和个人词表，并确认文件均已下载完成。',
      '保留当前旧页，等重启后从新地址打开新页面、导入文件并核对无误后再关闭旧页。',
      '官方词库和知识库保留在本地数据目录中；本次模型设置仅存于内存，重启后需要重新填写。',
      '本页不会自动停机或刷新；停止本地服务后，这里仍可继续查看并复制命令。',
    ];
  }
  return [
    'Save any active term edits first, then download your manuscript, translation memory (TM), and personal termbase, and confirm every download finished.',
    'Keep this old tab open until you open the new launch address, import your files, and verify them in the new tab.',
    'The official dictionary and knowledge base stay on disk; session model settings live in memory only and must be re-entered after restart.',
    'This page never stops Core or reloads automatically; these steps and copy buttons stay available even after Core stops.',
  ];
}

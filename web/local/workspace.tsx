import { useCallback, useEffect, useRef, useState } from 'react';
import { SiteChrome } from '../app/components/site-chrome';
import { DocumentWorkspace } from '../app/components/document-workspace';
import { useUiLanguage } from '../app/components/ui-language-context';
import { useRuntimeStore } from '../lib/runtime-provider';
import { changeGeneration } from './core.js';
import {
  errorGuidance,
  parseErrorReason,
  parseWorkbench,
  workbenchAdvancedCommands,
  workbenchChecklist,
  workbenchOverrideNotice,
  workbenchPrimaryCommands,
  workbenchSummaryText,
  workbenchTerminalGuide,
  workbenchToggleLabel,
  type SourceFailureReason,
  type WorkbenchCommand,
  type WorkbenchInfo,
} from './guidance';
import { sessionFetch } from './transport.js';

const retryDelays = [2000, 5000, 15000, 30000];

type StatusPayload = {
  generation: number;
  terms_ready: boolean;
  knowledge_ready: boolean;
  data_current?: unknown;
  state: string;
  updating: boolean;
  progress: { completed_files?: number; total_files?: number } | null;
  source_game_version: string | null;
  llm: { configured: boolean; model: string; base_url: string; api_key_configured: boolean };
  workbench?: unknown;
  error_reason?: unknown;
};

type Status = Omit<StatusPayload, 'workbench' | 'error_reason' | 'data_current'> & {
  error_reason: SourceFailureReason | null;
  data_current: boolean | null;
};

function validLlm(llm: unknown): llm is Status['llm'] {
  if (typeof llm !== 'object' || llm === null || Array.isArray(llm)) return false;
  const candidate = llm as Record<string, unknown>;
  return typeof candidate.configured === 'boolean'
    && typeof candidate.api_key_configured === 'boolean'
    && typeof candidate.base_url === 'string'
    && typeof candidate.model === 'string';
}

function validStatus(s: StatusPayload): boolean {
  return Number.isSafeInteger(s?.generation) && typeof s.terms_ready === 'boolean'
    && typeof s.knowledge_ready === 'boolean' && typeof s.updating === 'boolean'
    && typeof s.state === 'string' && (s.source_game_version === null || typeof s.source_game_version === 'string')
    && validLlm(s.llm);
}

export function LocalWorkspace() {
  const { lang } = useUiLanguage();
  const t = (zh: string, en: string) => lang === 'zh' ? zh : en;
  const runtime = useRuntimeStore();
  const [status, setStatus] = useState<Status>();
  const [workbench, setWorkbench] = useState<WorkbenchInfo | null>(null);
  const [workbenchOpen, setWorkbenchOpen] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const [copyState, setCopyState] = useState<{ id: WorkbenchCommand['id']; status: 'copied' | 'failed' } | null>(null);
  const [expired, setExpired] = useState(false);
  const [failures, setFailures] = useState(0);
  const [busy, setBusy] = useState(false);
  const [cancel, setCancel] = useState<'sending' | 'accepted' | 'declined' | 'failed'>();
  const [action, setAction] = useState<'failed' | 'saved' | 'cleared'>();
  const [formReset, setFormReset] = useState(0);
  const [opened, setOpened] = useState(false);
  const current = useRef<string>('');
  const ended = useRef(false);
  const submitting = useRef(false);
  const read = useRef<AbortController | null>(null);
  const copyTimer = useRef<number | null>(null);
  const actionTimer = useRef<number | null>(null);

  const syncStatus = useCallback(async (onSettled?: (ok: boolean) => void) => {
    if (ended.current || submitting.current || read.current) return false;
    const controller = new AbortController();
    read.current = controller;
    try {
      const response = await sessionFetch('/v1/local/data/status', { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]) });
      if (!response.ok) throw new Error();
      const next: StatusPayload = await response.json();
      if (controller.signal.aborted) return false;
      if (!validStatus(next)) throw new Error();
      const key = JSON.stringify([next.generation, next.terms_ready, next.knowledge_ready, next.llm.configured]);
      if (current.current !== key) {
        current.current = key;
        changeGeneration(next.terms_ready);
        runtime.resetCore(next.terms_ready);
      }
      setStatus({
        generation: next.generation,
        terms_ready: next.terms_ready,
        knowledge_ready: next.knowledge_ready,
        data_current: typeof next.data_current === 'boolean' ? next.data_current : null,
        state: next.state,
        updating: next.updating,
        progress: next.progress,
        source_game_version: next.source_game_version,
        llm: next.llm,
        error_reason: parseErrorReason(next.error_reason),
      });
      setWorkbench(parseWorkbench(next.workbench));
      if (!next.updating) setCancel(undefined);
      if (next.terms_ready) setOpened(true);
      setFailures(0);
      onSettled?.(true);
      return true;
    } catch {
      if (!controller.signal.aborted) {
        setFailures(count => count + 1);
        onSettled?.(false);
      }
      return false;
    } finally {
      if (read.current === controller) read.current = null;
    }
  }, [runtime]);

  const refresh = useCallback(() => {
    void syncStatus();
  }, [syncStatus]);

  useEffect(() => {
    ended.current = false;
    function expire() {
      ended.current = true;
      read.current?.abort();
      changeGeneration(false);
      runtime.resetCore(false);
      setExpired(true);
    }
    window.addEventListener('local-session-expired', expire);
    let wake: number | undefined;
    function resume() {
      window.clearTimeout(wake);
      if (!document.hidden) wake = window.setTimeout(refresh, 0);
    }
    window.addEventListener('focus', resume);
    document.addEventListener('visibilitychange', resume);
    resume();
    return () => {
      ended.current = true;
      window.clearTimeout(wake);
      if (copyTimer.current !== null) {
        window.clearTimeout(copyTimer.current);
        copyTimer.current = null;
      }
      if (actionTimer.current !== null) {
        window.clearTimeout(actionTimer.current);
        actionTimer.current = null;
      }
      read.current?.abort();
      read.current = null;
      window.removeEventListener('local-session-expired', expire);
      window.removeEventListener('focus', resume);
      document.removeEventListener('visibilitychange', resume);
    };
  }, [refresh, runtime]);

  useEffect(() => {
    if (document.hidden || expired || busy || (!status && !failures)) return;
    const delay = failures ? retryDelays[Math.min(failures, retryDelays.length) - 1]
      : status?.updating ? 1500 : 30000;
    const timer = setTimeout(() => { if (!document.hidden) refresh(); }, delay);
    const stop = () => clearTimeout(timer);
    document.addEventListener('visibilitychange', stop);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', stop);
    };
  }, [status, expired, failures, busy, refresh]);

  async function copyCommand(id: WorkbenchCommand['id'], command: string) {
    if (copyTimer.current !== null) {
      window.clearTimeout(copyTimer.current);
      copyTimer.current = null;
    }
    try {
      if (typeof navigator === 'undefined' || !navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
        throw new Error();
      }
      await navigator.clipboard.writeText(command);
      setCopyState({ id, status: 'copied' });
      copyTimer.current = window.setTimeout(() => {
        copyTimer.current = null;
        setCopyState(prev => (prev?.id === id && prev.status === 'copied' ? null : prev));
      }, 2000);
    } catch {
      setCopyState({ id, status: 'failed' });
    }
  }

  async function submit(path: 'data/update' | 'data/cancel' | 'llm-config', body?: object, result?: 'saved' | 'cleared') {
    if (ended.current || busy || submitting.current) return;
    submitting.current = true;
    read.current?.abort();
    read.current = null;
    setBusy(true);
    const cancelling = path === 'data/cancel';
    if (cancelling) {
      setCancel('sending');
    } else {
      if (actionTimer.current !== null) {
        window.clearTimeout(actionTimer.current);
        actionTimer.current = null;
      }
      setAction(undefined);
    }
    let nextAction: 'failed' | 'saved' | 'cleared' | undefined;
    let nextLlm: Status['llm'] | null = null;
    try {
      const response = await sessionFetch('/v1/local/' + path, {
        method: 'POST', signal: AbortSignal.timeout(30000),
        ...(body && { headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }),
      });
      if (!response.ok) throw new Error();
      if (cancelling) {
        const payload: unknown = await response.json();
        if (typeof payload !== 'object' || payload === null || Array.isArray(payload) || !('cancelled' in payload)) {
          throw new Error();
        }
        const { cancelled } = payload;
        if (typeof cancelled !== 'boolean') throw new Error();
        setCancel(cancelled ? 'accepted' : 'declined');
      } else {
        if (path === 'llm-config') {
          const payload: unknown = await response.json();
          if (validLlm(payload)) {
            nextLlm = {
              configured: payload.configured,
              model: payload.model,
              base_url: payload.base_url,
              api_key_configured: payload.api_key_configured,
            };
          }
        }
        nextAction = result;
      }
    } catch {
      if (cancelling) setCancel('failed');
      else nextAction = 'failed';
    } finally {
      submitting.current = false;
      let settled = false;
      const commitAction = (refreshed: boolean) => {
        settled = true;
        if (!refreshed && nextLlm) {
          const fallbackLlm = nextLlm;
          setStatus(prev => (prev ? { ...prev, llm: fallbackLlm } : prev));
        }
        if (!cancelling) {
          setAction(nextAction);
          if (nextAction === 'cleared') setFormReset(count => count + 1);
          if (nextAction === 'saved' || nextAction === 'cleared') {
            const shown = nextAction;
            actionTimer.current = window.setTimeout(() => {
              actionTimer.current = null;
              setAction(prev => (prev === shown ? undefined : prev));
            }, 4000);
          }
        }
        setBusy(false);
      };
      await syncStatus(commitAction);
      if (!settled) {
        if (ended.current) setBusy(false);
        else commitAction(false);
      }
    }
  }

  const llm = status?.llm;
  const progress = status?.progress;
  const retry = status?.state === 'error' || status?.state === 'cancelled';
  const dataUpdateAvailable = Boolean(status?.terms_ready && status.data_current === false);
  const cancelPending = cancel === 'sending' || cancel === 'accepted';
  const stage = status?.state === 'building_terms' ? t('正在构建词典', 'Building dictionary')
    : status?.state === 'building_knowledge' ? t('正在构建知识库', 'Building knowledge base')
    : status?.state === 'downloading' ? t('正在下载官方资料', 'Downloading game data')
    : t('正在检查本地资料', 'Checking local data');
  const overrideNotice = workbench ? workbenchOverrideNotice(workbench, lang) : null;
  const primaryCommands = workbench ? workbenchPrimaryCommands(workbench.platform, lang) : [];
  const advancedCommands = workbench ? workbenchAdvancedCommands(workbench.platform, lang) : null;
  const terminalGuide = workbench ? workbenchTerminalGuide(workbench.platform, lang) : null;
  const checklist = workbench ? workbenchChecklist(lang) : [];

  function renderCommandRow(item: WorkbenchCommand) {
    const copied = copyState?.id === item.id && copyState.status === 'copied';
    return <li key={item.id} className="local-command-row">
      <div className="local-command-body">
        <span className="local-command-label">{item.label}</span>
        <code className="local-command-code">{item.command}</code>
        {item.hint && <span className="local-command-hint">{item.hint}</span>}
      </div>
      <button
        type="button"
        className={copied ? 'chip-button chip-copied local-copy-button' : 'chip-button local-copy-button'}
        aria-label={t(`复制${item.label}命令`, `Copy ${item.label} command`)}
        onClick={() => void copyCommand(item.id, item.command)}
      >
        {copied ? t('已复制', 'Copied') : t('复制', 'Copy')}
      </button>
    </li>;
  }

  return <SiteChrome workspace={opened}>
    <section className="local-core" aria-label={t('本地服务', 'Local service')}>
      {expired ? <p role="alert">{t('本地会话已失效。请先保存稿件，再回到终端打开新的启动链接。', 'Session expired. Save your work, then open a new launch link from the terminal.')}</p>
        : failures > 0 ? <p role="alert">{t('暂时无法读取本地状态，将自动重试。', 'Cannot read local status. Retrying automatically.')} <button className="secondary-button" type="button" disabled={busy} onClick={refresh}>{t('重试', 'Retry')}</button></p>
        : !status && <p role="status">{t('正在连接本地服务…', 'Connecting to local service…')}</p>}
      {!expired && status && llm && (!failures || cancelPending) && <div className="local-row">
        <strong>{t('本地工作台', 'Local workbench')}</strong>
        <span role="status">{status.updating ? <>
          {cancel === 'sending' ? t('正在请求取消…', 'Requesting cancellation…')
            : cancel === 'accepted' ? t('正在取消更新，请等待当前步骤结束…', 'Cancelling update. Waiting for the current step to finish…')
            : <>{stage} {Number.isInteger(progress?.completed_files) && Number.isInteger(progress?.total_files) && `${progress?.completed_files} / ${progress?.total_files}`}
              {cancel === 'declined' && t(' · 取消请求未受理', ' · Cancellation request declined')}
              {cancel === 'failed' && t(' · 取消请求失败，请重试', ' · Cancellation request failed. Try again.')}
            </>}
        </> : <>
          {status.terms_ready ? t('词典已就绪', 'Dictionary ready') : t('先下载并构建词典', 'Build the dictionary to get started')}
          {status.source_game_version && ' · ' + status.source_game_version}
          {status.terms_ready && !status.knowledge_ready && t(' · 知识库未就绪', ' · Knowledge base unavailable')}
          {dataUpdateAvailable && !retry && t(' · 官方词库有补充内容，更新期间仍可查词', ' · Official dictionary has supplemental data; lookup stays usable while updating')}
          {retry && (status.state === 'error' ? t(' · 更新失败', ' · Update failed') : t(' · 已取消', ' · Cancelled'))}
        </>}</span>
        {status.updating
          ? <button className="secondary-button" type="button" disabled={busy || cancelPending} onClick={() => submit('data/cancel')}>{t('取消更新', 'Cancel update')}</button>
          : <button className={!status.terms_ready || dataUpdateAvailable ? 'primary-button' : 'secondary-button'} type="button" disabled={busy} onClick={() => submit('data/update', status.terms_ready && !status.knowledge_ready ? { force: true } : {})}>
            {retry ? t('重试', 'Retry') : status.terms_ready ? t('更新数据', 'Update data') : t('初始化词典', 'Initialize dictionary')}
          </button>}
      </div>}
      {workbench && <button
        type="button"
        className="local-workbench-toggle"
        aria-expanded={workbenchOpen}
        aria-controls={workbenchOpen ? 'local-workbench-panel' : undefined}
        onClick={() => setWorkbenchOpen(open => !open)}
      >
        <span>{workbenchToggleLabel(workbench, lang)}</span>
        <span className="local-workbench-chevron" aria-hidden="true">{workbenchOpen ? '▴' : '▾'}</span>
      </button>}
      {!expired && status && llm && <details hidden={failures > 0}>
        <summary>{t('本次模型', 'Session model')} · {llm.configured ? llm.model : t('未配置', 'Not configured')}</summary>
        <p>{t('设置仅保留到本地服务退出。使用模型时会将相关文本发送到指定服务，可能产生费用。保存不会试调。', 'Settings last until Core exits. Model requests send text to this provider and may incur charges. Saving makes no test call.')}</p>
        <form key={JSON.stringify([llm.base_url, llm.model, llm.api_key_configured, formReset])}
          onInput={event => (event.currentTarget.elements.namedItem('api_key') as HTMLInputElement).setCustomValidity('')} autoComplete="off" onSubmit={event => {
          event.preventDefault();
          const form = event.currentTarget;
          const data = new FormData(form);
          const base_url = String(data.get('base_url')).trim();
          const api_key = String(data.get('api_key'));
          const keyField = form.elements.namedItem('api_key') as HTMLInputElement;
          if (!api_key && base_url !== llm.base_url) {
            keyField.setCustomValidity(t('更换地址需要重新输入密钥', 'Enter the key for the new URL'));
            keyField.reportValidity();
            return;
          }
          keyField.value = '';
          void submit('llm-config', { base_url, model: String(data.get('model')).trim(), ...(api_key ? { api_key } : {}) }, 'saved');
        }}>
          <label>{t('服务地址', 'Base URL')}<input name="base_url" type="url" required disabled={busy} defaultValue={llm.base_url} /></label>
          <label>{t('模型名称', 'Model')}<input name="model" required pattern=".*\S.*" disabled={busy} defaultValue={llm.model} /></label>
          <label>API key<input name="api_key" type="password" autoComplete="new-password" required={!llm.api_key_configured} disabled={busy} placeholder={llm.api_key_configured ? t('原地址留空保留，换地址需重填', 'Re-enter for a new URL') : ''} /></label>
          <button className="primary-button" disabled={busy}>{t('保存', 'Save')}</button>
          <button className="secondary-button" type="button" disabled={busy} onClick={() => submit('llm-config', { model: '', base_url: '', api_key: '', provider_preset: '' }, 'cleared')}>{t('清空设置', 'Clear settings')}</button>
        </form>
        {(action === 'saved' || action === 'cleared') && (
          <p role="status">{action === 'saved' ? t('已保存本次模型设置。', 'Session settings saved.') : t('模型设置已清空。', 'Model settings cleared.')}</p>
        )}
      </details>}
      {!expired && !failures && status && !status.updating && status.state === 'error' && (
        <p className="local-error-guidance" role="alert">{errorGuidance(status.error_reason, lang)}</p>
      )}
      {!expired && status && llm && action === 'failed' && <p role="status">{t('操作失败，请检查设置或重试。', 'Request failed. Check settings or retry.')}</p>}
      {workbench && workbenchOpen && terminalGuide && <div id="local-workbench-panel" className="local-workbench-panel">
        <div className="local-workbench-head">
          <strong>{t('界面版本与更新', 'Workbench version & update')}</strong>
          <span className="local-workbench-meta">{workbenchSummaryText(workbench, lang)}</span>
        </div>
        {overrideNotice && <p className="local-workbench-override">{overrideNotice}</p>}
        <div className="local-workbench-grid">
          <div className="local-workbench-col">
            <h3 className="local-workbench-title">{t('更新前准备', 'Before updating')}</h3>
            <ul className="local-workbench-list">
              {checklist.map(item => <li key={item}>{item}</li>)}
            </ul>
          </div>
          <div className="local-workbench-col">
            <h3 className="local-workbench-title">{terminalGuide.heading}</h3>
            <p className="local-workbench-note">{terminalGuide.where}</p>
            {primaryCommands.length > 0 && <ul className="local-workbench-commands">
              {primaryCommands.map(renderCommandRow)}
            </ul>}
            {advancedCommands && <>
              <button
                type="button"
                className="text-button local-more-toggle"
                aria-expanded={moreOpen}
                aria-controls={moreOpen ? 'local-workbench-more' : undefined}
                onClick={() => setMoreOpen(open => !open)}
              >
                {moreOpen ? t('收起已装状态与回退命令', 'Hide installed status & rollback commands') : t('查看已装版本 / 切换或恢复内置', 'Installed versions, select, or restore')}
              </button>
              {moreOpen && <ul id="local-workbench-more" className="local-workbench-commands">
                {advancedCommands.copyable.map(renderCommandRow)}
                <li className="local-command-row local-command-ref">
                  <div className="local-command-body">
                    <span className="local-command-label">{t('切换已装版本（需填入版本号）', 'Select installed version (version required)')}</span>
                    <code className="local-command-code">{advancedCommands.selectExample}</code>
                    <span className="local-command-hint">{t('请将 <version> 替换为 web status 列出的已装版本号后手动执行。', 'Replace <version> with an installed version from web status before running.')}</span>
                  </div>
                </li>
              </ul>}
            </>}
            {copyState?.status === 'failed' && <p className="local-workbench-note" role="status">{t('无法访问剪贴板，请直接选中上方命令手动复制。', 'Clipboard unavailable. Select a command above to copy it manually.')}</p>}
          </div>
        </div>
      </div>}
    </section>
    {opened && <DocumentWorkspace />}
  </SiteChrome>;
}

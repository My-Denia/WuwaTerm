'use client';

import { FormEvent, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { categoryList, reasonLabel } from '../../lib/dictionary-labels';
import {
  LOCALIZED_MATCH_KINDS,
  LOCALIZED_MATCH_MODES,
  LOCALIZED_SOURCE_LANGS,
  filterExactLocalizedMatches,
  validLocalizedTermCandidatesBody,
  validLocalizedTermsBody,
} from '../../lib/localized-terms.js';
import { summarizeTermCandidates } from '../../lib/long-review';
import { fill, msg } from '../../lib/messages';
import { useRuntimeStore } from '../../lib/runtime-provider';
import { workbenchFetch } from '../../lib/ui-runtime';
import { setBrowserQuery, useTermQuery } from '../query-state';
import { FailureView, RequestId, type Failure } from './request-feedback';
import { useUiLanguage } from './ui-language-context';

export type TermMatch = { zh: string; en: string; category: string; reason: string; score: number };
export type TermsResult = { query: string; matches: TermMatch[]; request_id: string };
export type QuickTermLookupState =
  | { kind: 'idle' }
  | { kind: 'loading'; previous?: TermsResult }
  | { kind: 'success'; data: TermsResult; stale?: boolean }
  | { kind: 'error'; error: Failure };

export type TermSeed = { sourceLang: 'zh' | 'en'; query: string } | { zh: string; en: string };

export type QuickTermLookupMode = 'bilingual' | 'localized';
export type LocalizedSourceLang = (typeof LOCALIZED_SOURCE_LANGS)[number];
export type LocalizedMatchMode = (typeof LOCALIZED_MATCH_MODES)[number];
export type LocalizedMatchKind = (typeof LOCALIZED_MATCH_KINDS)[number];
export type LocalizedTermMatch = {
  zh: string;
  en: string;
  ja: string | null;
  ko: string | null;
  category: string;
  match_kind?: LocalizedMatchKind;
};
export type LocalizedTermsResult = {
  query: string;
  source_lang: LocalizedSourceLang;
  matches: LocalizedTermMatch[];
  request_id: string;
};
export type LocalizedTermLookupState =
  | { kind: 'idle' }
  | { kind: 'loading'; previous?: LocalizedTermsResult; previousMode?: LocalizedMatchMode }
  | { kind: 'success'; data: LocalizedTermsResult; matchMode?: LocalizedMatchMode; stale?: boolean }
  | { kind: 'error'; error: Failure };

export type PendingLocalizedReviewItem = {
  sourceLang: LocalizedSourceLang;
  query: string;
};

export type QuickTermLookupPersisted = {
  query: string;
  terms: QuickTermLookupState;
  seeded: boolean;
  mode?: QuickTermLookupMode;
  sourceLang?: LocalizedSourceLang;
  localizedTerms?: LocalizedTermLookupState;
  pendingReview?: PendingLocalizedReviewItem[];
};
type State = QuickTermLookupState;

const LOCALIZED_LANG_LABELS: Record<LocalizedSourceLang, string> = {
  zh: '中文',
  en: 'English',
  ja: '日本語',
  ko: '한국어',
};

const FALLBACK: Failure = { status: 'unavailable', reason: 'site_response_invalid' };
function failure(value: unknown): value is Failure {
  return !!value && typeof value === 'object' && (value as Failure).status === 'unavailable' && typeof (value as Failure).reason === 'string';
}
async function payload(r: Response): Promise<unknown> { try { return await r.json(); } catch { return FALLBACK; } }
function isTerms(v: unknown): v is TermsResult {
  const x = v as TermsResult;
  return !!x && typeof x.request_id === 'string' && Array.isArray(x.matches)
    && x.matches.every(m => typeof m.zh === 'string' && typeof m.en === 'string' && typeof m.category === 'string' && typeof m.reason === 'string' && typeof m.score === 'number');
}

function settleLoading<T>(state: { kind: 'idle' } | { kind: 'loading'; previous?: T } | { kind: 'success'; data: T; stale?: boolean } | { kind: 'error'; error: Failure }) {
  if (state.kind !== 'loading') return state;
  return state.previous ? { kind: 'success' as const, data: state.previous, stale: true } : { kind: 'idle' as const };
}

function settleLocalizedLoading(state: LocalizedTermLookupState): LocalizedTermLookupState {
  if (state.kind !== 'loading') return state;
  return state.previous
    ? { kind: 'success', data: state.previous, matchMode: state.previousMode, stale: true }
    : { kind: 'idle' };
}

function invalidateBilingualForQueryChange(
  currentTerms: QuickTermLookupState,
  nextQuery: string,
  preserveStale: boolean,
): QuickTermLookupState {
  const trimmed = nextQuery.trim();
  if (!trimmed) return { kind: 'idle' };
  if (currentTerms.kind === 'success') {
    if (!preserveStale) {
      return currentTerms.data.query === trimmed && !currentTerms.stale ? currentTerms : { kind: 'idle' };
    }
    return currentTerms.stale ? currentTerms : { kind: 'success', data: currentTerms.data, stale: true };
  }
  if (currentTerms.kind === 'loading') {
    return preserveStale ? settleLoading(currentTerms) : { kind: 'idle' };
  }
  if (currentTerms.kind === 'error') return { kind: 'idle' };
  return currentTerms;
}

function matchKindLabel(termsMsg: ReturnType<typeof msg>['terms'], kind: LocalizedMatchKind): string {
  if (kind === 'exact') return termsMsg.localizedMatchExact;
  if (kind === 'prefix') return termsMsg.localizedMatchPrefix;
  return termsMsg.localizedMatchContains;
}

/**
 * The official term lookup. It owns only its query and results; the document is the workspace's. In quick mode a match can
 * be appended to the source and a query without matches can become the source; in manuscript mode the panel folds away so
 * the editors keep the focus, and users can explicitly prefill an editable term pair.
 */
export type QuickTermLookupRequestManager = {
  /** Abort any prior request and install `next` (or null to clear). */
  set(next: AbortController | null): void;
  /** Return whether `controller` is still the active in-flight request. */
  isCurrent(controller: AbortController): boolean;
  /** Clear `controller` if it is still current. */
  clearIfCurrent(controller: AbortController): void;
};

export function QuickTermLookup({
  quick,
  embedded = false,
  localizedTermsOn = false,
  localizedTermsCandidatesOn = false,
  persisted,
  onPersistedChange,
  requestManager,
  onInsert,
  onUseQuery,
  onSeedTermbase,
}: {
  quick: boolean;
  embedded?: boolean;
  localizedTermsOn?: boolean;
  localizedTermsCandidatesOn?: boolean;
  persisted?: QuickTermLookupPersisted;
  onPersistedChange?: (next: QuickTermLookupPersisted) => void;
  /** Optional parent-owned request manager so in-flight requests survive quick <-> manuscript layout switches. */
  requestManager?: QuickTermLookupRequestManager;
  onInsert: (text: string) => void;
  onUseQuery: (query: string) => void;
  onSeedTermbase?: (item: TermSeed) => void;
}) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const runtime = useRuntimeStore();
  const termQuery = useTermQuery();
  const [localPersisted, setLocalPersisted] = useState<QuickTermLookupPersisted>(() => ({
    query: persisted?.query ?? '',
    terms: persisted?.terms ?? { kind: 'idle' },
    seeded: persisted?.seeded ?? false,
    mode: persisted?.mode ?? 'bilingual',
    sourceLang: persisted?.sourceLang ?? 'zh',
    localizedTerms: persisted?.localizedTerms ?? { kind: 'idle' },
    pendingReview: persisted?.pendingReview ?? [],
  }));
  const current = persisted ?? localPersisted;
  const query = current.query;
  const terms = current.terms;
  const mode: QuickTermLookupMode = current.mode ?? 'bilingual';
  const sourceLang: LocalizedSourceLang = current.sourceLang ?? 'zh';
  const localizedTerms: LocalizedTermLookupState = current.localizedTerms ?? { kind: 'idle' };
  const pendingReview: PendingLocalizedReviewItem[] = current.pendingReview ?? [];

  const persistedRef = useRef<QuickTermLookupPersisted>({
    query,
    terms,
    seeded: current.seeded,
    mode,
    sourceLang,
    localizedTerms,
    pendingReview,
  });
  useEffect(() => {
    persistedRef.current = {
      query: current.query,
      terms: current.terms,
      seeded: current.seeded,
      mode: current.mode ?? 'bilingual',
      sourceLang: current.sourceLang ?? 'zh',
      localizedTerms: current.localizedTerms ?? { kind: 'idle' },
      pendingReview: current.pendingReview ?? [],
    };
  }, [current]);

  const updatePersisted = (patch: Partial<QuickTermLookupPersisted>) => {
    const next: QuickTermLookupPersisted = { ...persistedRef.current, ...patch };
    persistedRef.current = next;
    if (onPersistedChange) {
      onPersistedChange(next);
    } else {
      setLocalPersisted(next);
    }
  };
  const [open, setOpen] = useState(false);
  const localControllerRef = useRef<AbortController | null>(null);

  const setActiveController = (next: AbortController | null) => {
    if (requestManager) {
      requestManager.set(next);
      return;
    }
    localControllerRef.current?.abort();
    localControllerRef.current = next;
  };
  const isCurrentController = (controller: AbortController) => (
    requestManager ? requestManager.isCurrent(controller) : localControllerRef.current === controller
  );
  const clearControllerIfCurrent = (controller: AbortController) => {
    if (requestManager) {
      requestManager.clearIfCurrent(controller);
      return;
    }
    if (localControllerRef.current === controller) localControllerRef.current = null;
  };

  // The URL q seeds the first lookup on mount only; later edits own the query.
  const seed = useRef<(text: string) => void>(() => {});
  // Only abort on unmount when this component owns the controller; workspace-owned
  // controllers survive quick <-> manuscript layout switches and abort on workspace unmount.
  useEffect(() => () => {
    if (!requestManager) {
      localControllerRef.current?.abort();
      localControllerRef.current = null;
    }
  }, [requestManager]);
  // The server renders the query box, so it takes typing before the page is ready. Read it in the hydration commit,
  // before a later render writes the empty query over it.
  const inputRef = useRef<HTMLInputElement>(null);
  const typedEarly = useRef('');
  useLayoutEffect(() => { typedEarly.current = inputRef.current?.value ?? ''; }, []);
  useEffect(() => {
    if (persistedRef.current.seeded) return;
    const typed = typedEarly.current;
    if (typed && typed !== persistedRef.current.query) {
      // What the reader typed wins over the link's query, which is dropped as any edit drops it.
      updatePersisted({ seeded: true, query: typed });
      setBrowserQuery(null);
      return;
    }
    updatePersisted({ seeded: true });
    const initial = new URLSearchParams(window.location.search).get('q');
    if (initial && initial.trim() && Array.from(initial.trim()).length <= 200) {
      const trimmed = initial.trim();
      const timer = setTimeout(() => {
        updatePersisted({ query: trimmed, mode: 'bilingual' });
        seed.current(trimmed);
      }, 0);
      return () => clearTimeout(timer);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function runLookup(text: string) {
    const trimmed = text.trim();
    if (!trimmed || Array.from(trimmed).length > 200) return;
    setBrowserQuery(trimmed);
    const controller = new AbortController();
    setActiveController(controller);
    const currentTerms = persistedRef.current.terms;
    const previous = currentTerms.kind === 'success'
      ? currentTerms.data
      : currentTerms.kind === 'loading'
        ? currentTerms.previous
        : undefined;
    updatePersisted({ terms: previous ? { kind: 'loading', previous } : { kind: 'loading' } });
    try {
      const r = await workbenchFetch('/api/terms' + '?q=' + encodeURIComponent(trimmed), { cache: 'no-store', signal: controller.signal });
      const v = await payload(r);
      if (controller.signal.aborted || !isCurrentController(controller)) return;
      updatePersisted({ terms: r.ok && isTerms(v) ? { kind: 'success', data: v } : { kind: 'error', error: failure(v) ? v : FALLBACK } });
      runtime.schedulePoolRefresh();
    } catch { if (!controller.signal.aborted && isCurrentController(controller)) updatePersisted({ terms: { kind: 'error', error: FALLBACK } }); }
    finally { clearControllerIfCurrent(controller); }
  }

  async function runLocalizedLookup(text: string, langCode: LocalizedSourceLang) {
    const trimmed = text.trim();
    if (!trimmed || Array.from(trimmed).length > 200) return;
    if (termQuery) setBrowserQuery(null);
    if (!localizedTermsOn) {
      // Never silently fall back to bilingual /api/terms when the user asked for explicit-language 4-lang lookup.
      setActiveController(null);
      updatePersisted({
        localizedTerms: { kind: 'error', error: { status: 'unavailable', reason: 'localized_terms_unavailable' } },
      });
      return;
    }
    const wantCandidates = localizedTermsCandidatesOn;
    const controller = new AbortController();
    setActiveController(controller);
    const currentLocalized = persistedRef.current.localizedTerms ?? { kind: 'idle' };
    const previous = currentLocalized.kind === 'success'
      ? currentLocalized.data
      : currentLocalized.kind === 'loading'
        ? currentLocalized.previous
        : undefined;
    const previousMode = currentLocalized.kind === 'success'
      ? currentLocalized.matchMode
      : currentLocalized.kind === 'loading'
        ? currentLocalized.previousMode
        : undefined;
    updatePersisted({
      localizedTerms: previous ? { kind: 'loading', previous, previousMode } : { kind: 'loading' },
    });
    try {
      const url = `/api/terms/localized?q=${encodeURIComponent(trimmed)}&source_lang=${encodeURIComponent(langCode)}${wantCandidates ? '&match=candidates' : ''}`;
      const r = await workbenchFetch(url, { cache: 'no-store', signal: controller.signal });
      const v = await payload(r);
      if (controller.signal.aborted || !isCurrentController(controller)) return;
      const expected = { query: trimmed, sourceLang: langCode };
      if (r.ok && wantCandidates && validLocalizedTermCandidatesBody(v, expected)) {
        updatePersisted({ localizedTerms: { kind: 'success', data: v as LocalizedTermsResult, matchMode: 'candidates' } });
      } else if (r.ok && validLocalizedTermsBody(v, expected)) {
        updatePersisted({ localizedTerms: { kind: 'success', data: v as LocalizedTermsResult, matchMode: 'exact' } });
      } else {
        const err: Failure = failure(v)
          ? v
          : r.status === 503
            ? { status: 'unavailable', reason: 'localized_terms_unavailable' }
            : FALLBACK;
        updatePersisted({ localizedTerms: { kind: 'error', error: err } });
      }
      runtime.schedulePoolRefresh();
    } catch {
      if (!controller.signal.aborted && isCurrentController(controller)) {
        updatePersisted({ localizedTerms: { kind: 'error', error: FALLBACK } });
      }
    } finally {
      clearControllerIfCurrent(controller);
    }
  }

  useEffect(() => { seed.current = text => { void runLookup(text); }; });

  function submit(event: FormEvent) {
    event.preventDefault();
    if (mode === 'localized') {
      void runLocalizedLookup(query, sourceLang);
      return;
    }
    void runLookup(query);
  }

  function selectMode(nextMode: QuickTermLookupMode) {
    if (nextMode === mode) return;
    setActiveController(null);
    updatePersisted({
      mode: nextMode,
      terms: settleLoading(persistedRef.current.terms),
      localizedTerms: settleLocalizedLoading(persistedRef.current.localizedTerms ?? { kind: 'idle' }),
    });
  }

  function selectSourceLang(nextLang: LocalizedSourceLang) {
    if (nextLang === sourceLang) return;
    setActiveController(null);
    const prevLocalized = settleLocalizedLoading(persistedRef.current.localizedTerms ?? { kind: 'idle' });
    let nextLocalized: LocalizedTermLookupState = prevLocalized;
    if (prevLocalized.kind === 'success' && prevLocalized.data.source_lang !== nextLang && !prevLocalized.stale) {
      nextLocalized = { kind: 'success', data: prevLocalized.data, matchMode: prevLocalized.matchMode, stale: true };
    } else if (prevLocalized.kind === 'error') {
      nextLocalized = { kind: 'idle' };
    }
    updatePersisted({ sourceLang: nextLang, localizedTerms: nextLocalized });
  }

  function addPendingReview(langCode: LocalizedSourceLang, rawQuery: string) {
    const trimmed = rawQuery.trim();
    if (!trimmed) return;
    const existing = persistedRef.current.pendingReview ?? [];
    if (existing.some(item => item.sourceLang === langCode && item.query === trimmed)) return;
    updatePersisted({ pendingReview: [{ sourceLang: langCode, query: trimmed }, ...existing] });
  }

  function removePendingReview(langCode: LocalizedSourceLang, targetQuery: string) {
    const existing = persistedRef.current.pendingReview ?? [];
    const next = existing.filter(item => !(item.sourceLang === langCode && item.query === targetQuery));
    if (next.length !== existing.length) {
      updatePersisted({ pendingReview: next });
    }
  }

  function retryPendingReview(item: PendingLocalizedReviewItem) {
    updatePersisted({
      mode: 'localized',
      sourceLang: item.sourceLang,
      query: item.query,
      terms: invalidateBilingualForQueryChange(persistedRef.current.terms, item.query, false),
    });
    if (termQuery) setBrowserQuery(null);
    void runLocalizedLookup(item.query, item.sourceLang);
  }

  function clearQuery() {
    setActiveController(null);
    updatePersisted({ query: '', terms: { kind: 'idle' }, localizedTerms: { kind: 'idle' } });
    setBrowserQuery(null);
  }

  function change(value: string) {
    if (!value.trim()) {
      setActiveController(null);
      updatePersisted({ query: value, terms: { kind: 'idle' }, localizedTerms: { kind: 'idle' } });
    } else {
      const nextTerms = invalidateBilingualForQueryChange(persistedRef.current.terms, value, true);
      const currentLocalized = persistedRef.current.localizedTerms ?? { kind: 'idle' };
      let nextLocalized = currentLocalized;
      if (currentLocalized.kind === 'success') {
        if (!currentLocalized.stale) {
          nextLocalized = {
            kind: 'success',
            data: currentLocalized.data,
            matchMode: currentLocalized.matchMode,
            stale: true,
          };
        }
      } else if (currentLocalized.kind === 'error') {
        nextLocalized = { kind: 'idle' };
      }
      updatePersisted({ query: value, terms: nextTerms, localizedTerms: nextLocalized });
    }
    // The URL q stands for the submitted lookup whose results this edit just cleared; drop it so no link or refresh can
    // resurrect it. The next submit sets a fresh q.
    if (termQuery) setBrowserQuery(null);
  }

  const loading = mode === 'localized' ? localizedTerms.kind === 'loading' : terms.kind === 'loading';
  const showModeSwitch = localizedTermsOn || mode === 'localized';
  const candidatesActive = localizedTermsOn && localizedTermsCandidatesOn;
  const shown = quick || embedded || open;
  return <section className={`term-lookup${embedded ? ' inspector-section' : ''}`} data-open={shown ? 'true' : 'false'} aria-labelledby="terms-title">
    <div className="lookup-heading">
      <h2 id="terms-title" tabIndex={-1}>{m.terms.title}</h2>
      {!quick && !embedded && <button type="button" className="text-button" aria-expanded={open} aria-controls="term-lookup-body" onClick={() => setOpen(value => !value)}>{open ? m.workspace.lookupHide : m.workspace.lookupShow}</button>}
    </div>
    <div id="term-lookup-body" hidden={!shown}>
      {showModeSwitch && (
        <div className="lookup-mode-switch" role="group" aria-label={m.terms.modeAria} data-testid="term-lookup-mode">
          <button
            type="button"
            aria-pressed={mode === 'bilingual'}
            data-testid="term-mode-bilingual"
            onClick={() => selectMode('bilingual')}
          >
            {m.terms.modeBilingual}
          </button>
          <button
            type="button"
            aria-pressed={mode === 'localized'}
            data-testid="term-mode-localized"
            onClick={() => selectMode('localized')}
          >
            {candidatesActive ? m.terms.modeLocalizedCandidates : m.terms.modeLocalized}
          </button>
        </div>
      )}
      {mode === 'localized' && (
        <div className="lookup-lang-switch" role="group" aria-label={m.terms.sourceLangAria} data-testid="term-localized-lang">
          {LOCALIZED_SOURCE_LANGS.map(code => (
            <button
              key={code}
              type="button"
              aria-pressed={sourceLang === code}
              data-testid={`term-lang-${code}`}
              onClick={() => selectSourceLang(code)}
            >
              {LOCALIZED_LANG_LABELS[code]}
            </button>
          ))}
        </div>
      )}
      <form onSubmit={submit}>
        <label htmlFor="term-query" className="visually-hidden">{mode === 'localized' ? m.terms.localizedLabel : m.terms.label}</label>
        <div className="input-row">
          <div className="input-wrap">
            <input
              id="term-query"
              ref={inputRef}
              value={query}
              onChange={e => change(e.target.value)}
              placeholder={mode === 'localized'
                ? (candidatesActive ? m.terms.localizedCandidatesPlaceholder : m.terms.localizedPlaceholder)
                : m.terms.placeholder}
              autoComplete="off"
              disabled={loading}
            />
            {query && <button type="button" className="clear-input" aria-label={m.terms.clearQuery} onClick={clearQuery}>✕</button>}
          </div>
          <button type="submit" disabled={!query.trim() || Array.from(query.trim()).length > 200 || loading}>{loading ? m.terms.buttonLoading : m.terms.buttonIdle}</button>
        </div>
        {(mode === 'localized' || Array.from(query.trim()).length > 200) && <p className="field-hint">
          {Array.from(query.trim()).length > 200 ? m.terms.hint
            : candidatesActive ? m.terms.localizedCandidatesHint : m.terms.localizedHint}
        </p>}
      </form>
      {mode === 'localized'
        ? <>
          <LocalizedTermsView
            state={localizedTerms}
            pendingReview={pendingReview}
            onAddPendingReview={addPendingReview}
            onSeedTermbase={onSeedTermbase}
          />
          {pendingReview.length > 0 && (
            <LocalizedPendingReviewList
              items={pendingReview}
              loading={loading}
              onRetry={retryPendingReview}
              onRemove={removePendingReview}
              onSeedTermbase={onSeedTermbase}
            />
          )}
        </>
        : <TermsView state={terms} quick={quick} onUseQuery={() => onUseQuery(query)} onInsert={onInsert} />}
    </div>
  </section>;
}

type CopyFeedback =
  | { kind: 'idle' }
  | { kind: 'copied'; scope: object; key: string; text: string }
  | { kind: 'failed'; scope: object; key: string; text: string };

/**
 * Scope copy feedback to the current result object and exact copied text so a new query/result
 * immediately invalidates prior feedback and prevents a late async clipboard resolution from
 * mutating the new result's UI state.
 */
function useCopyFeedback(scope: object | null) {
  const [feedback, setFeedback] = useState<CopyFeedback>({ kind: 'idle' });
  const scopeRef = useRef<object | null>(scope);
  const opIdRef = useRef(0);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    scopeRef.current = scope;
    opIdRef.current += 1;
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, [scope]);

  useEffect(() => () => {
    opIdRef.current += 1;
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  async function copyText(key: string, text: string) {
    const capturedScope = scopeRef.current;
    if (!capturedScope) return;
    const opId = ++opIdRef.current;
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    try {
      if (typeof navigator === 'undefined' || !navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
        throw new Error('clipboard_unavailable');
      }
      await navigator.clipboard.writeText(text);
      if (scopeRef.current !== capturedScope || opIdRef.current !== opId) return;
      setFeedback({ kind: 'copied', scope: capturedScope, key, text });
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        if (scopeRef.current !== capturedScope || opIdRef.current !== opId) return;
        setFeedback({ kind: 'idle' });
      }, 2000);
    } catch {
      if (scopeRef.current !== capturedScope || opIdRef.current !== opId) return;
      setFeedback({ kind: 'failed', scope: capturedScope, key, text });
    }
  }

  const isCopied = (key: string, text: string) => (
    scope !== null
    && feedback.kind === 'copied'
    && feedback.scope === scope
    && feedback.key === key
    && feedback.text === text
  );
  const copyFailed = scope !== null && feedback.kind === 'failed' && feedback.scope === scope;

  return { copyText, isCopied, copyFailed };
}

function TermsView({ state, quick, onUseQuery, onInsert }: { state: State; quick: boolean; onUseQuery: () => void; onInsert: (text: string) => void }) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const activeScope = state.kind === 'success'
    ? state.data
    : state.kind === 'loading'
      ? (state.previous ?? null)
      : null;
  const { copyText, isCopied, copyFailed } = useCopyFeedback(activeScope);

  if (state.kind === 'idle') return null;
  if (state.kind === 'loading' && !state.previous) return <p className="lookup-empty" role="status">{m.terms.loading}</p>;
  if (state.kind === 'error') return <FailureView value={state.error} />;
  const data = state.kind === 'loading' ? state.previous! : state.data;
  const stale = state.kind === 'loading' || Boolean(state.stale);
  if (!data.matches.length) {
    return <div className={`lookup-empty${stale ? ' terms-results-stale' : ''}`} data-stale={stale ? 'true' : undefined}><p>{m.terms.noneFound}</p>{quick && <button className="text-button" type="button" onClick={onUseQuery}>{m.terms.noneAction}</button>}</div>;
  }
  const chip = (key: string, text: string) => `chip-button ${isCopied(key, text) ? 'chip-copied' : ''}`;
  // The same Chinese and English is one answer to the reader, whatever it is filed under.
  const cards = summarizeTermCandidates(data.matches);
  return <div className={`terms-results${stale ? ' terms-results-stale' : ''}`} data-stale={stale ? 'true' : undefined} aria-live="polite">
    <p className="result-summary">{fill(m.terms.matchesFound, { n: cards.length })}</p>
    {copyFailed && <p className="lookup-copy-notice" role="status" data-testid="copy-failed-notice">{m.terms.copyFailed}</p>}
    {cards.map((match, i) => {
      const pair = `${match.zh} (${match.en})`;
      return <article className="term-result" key={i}>
        <div className="term-pair"><strong>{match.zh}</strong><span>{match.en}</span></div>
        <dl><div><dt>{m.terms.category}</dt><dd>{categoryList(lang, match.categories)}</dd></div><div><dt>{m.terms.matchReason}</dt><dd>{reasonLabel(lang, match.reason)}</dd></div></dl>
        <div className="term-actions">
          <button type="button" className={chip(`${i}-zh`, match.zh)} onClick={() => void copyText(`${i}-zh`, match.zh)}>{isCopied(`${i}-zh`, match.zh) ? m.terms.copied : m.terms.copyZh}</button>
          <button type="button" className={chip(`${i}-en`, match.en)} onClick={() => void copyText(`${i}-en`, match.en)}>{isCopied(`${i}-en`, match.en) ? m.terms.copied : m.terms.copyEn}</button>
          <button type="button" className={chip(`${i}-pair`, pair)} onClick={() => void copyText(`${i}-pair`, pair)}>{isCopied(`${i}-pair`, pair) ? m.terms.copied : m.terms.copyPair}</button>
          {quick && <button type="button" className="chip-button" onClick={() => onInsert(match.zh)}>{m.terms.useInTranslation}</button>}
        </div>
      </article>;
    })}
    <RequestId value={data.request_id} />
  </div>;
}

function LocalizedTermsView({
  state,
  pendingReview,
  onAddPendingReview,
  onSeedTermbase,
}: {
  state: LocalizedTermLookupState;
  pendingReview: readonly PendingLocalizedReviewItem[];
  onAddPendingReview: (sourceLang: LocalizedSourceLang, query: string) => void;
  onSeedTermbase?: (item: TermSeed) => void;
}) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const activeScope = state.kind === 'success'
    ? state.data
    : state.kind === 'loading'
      ? (state.previous ?? null)
      : null;
  const { copyText, isCopied, copyFailed } = useCopyFeedback(activeScope);

  if (state.kind === 'idle') return <p className="lookup-empty">{m.terms.localizedEmptyBody}</p>;
  if (state.kind === 'loading' && !state.previous) return <p className="lookup-empty" role="status">{m.terms.loading}</p>;
  if (state.kind === 'error') return <FailureView value={state.error} />;
  const data = state.kind === 'loading' ? state.previous! : state.data;
  const matchMode = state.kind === 'loading' ? state.previousMode : state.matchMode;
  const stale = state.kind === 'loading' || Boolean(state.stale);
  const cards = summarizeTermCandidates(data.matches);
  const exactCount = filterExactLocalizedMatches(cards)?.length ?? 0;
  const hasExact = exactCount > 0;
  const extraCount = cards.length - exactCount;
  const canRecordMiss = state.kind === 'success' && !state.stale && !hasExact;
  const alreadyQueued = pendingReview.some(item => item.sourceLang === data.source_lang && item.query === data.query);
  const canSeedTermbase = Boolean(onSeedTermbase) && (data.source_lang === 'zh' || data.source_lang === 'en');
  const outcome = hasExact ? 'exact' : cards.length > 0 ? 'candidates_only' : 'empty';
  const conclusionText = outcome === 'exact'
    ? (extraCount > 0
      ? fill(m.terms.localizedSummaryExactWithCandidates, { exact: exactCount, extra: extraCount })
      : fill(m.terms.localizedSummaryExact, { n: exactCount }))
    : outcome === 'candidates_only'
      ? fill(m.terms.localizedCandidatesOnly, { query: data.query, n: cards.length })
      : fill(matchMode === 'candidates' ? m.terms.localizedNoneFoundCandidates : m.terms.localizedNoneFoundQuery, { query: data.query });

  const chip = (key: string, text: string) => `chip-button ${isCopied(key, text) ? 'chip-copied' : ''}`;
  return <div className={`terms-results localized-terms-results${stale ? ' terms-results-stale' : ''}`} data-stale={stale ? 'true' : undefined} data-testid="localized-terms-results" aria-live="polite">
    {outcome === 'exact' ? (
      <p className="result-summary" data-testid="localized-conclusion" data-outcome="exact">{conclusionText}</p>
    ) : (
      <div className="localized-conclusion" data-testid="localized-conclusion" data-outcome={outcome}>
        <p>{conclusionText}</p>
        {canRecordMiss && (
          <div className="localized-miss-actions">
            <button
              type="button"
              className={`chip-button${alreadyQueued ? ' chip-copied' : ''}`}
              data-testid="localized-review-later"
              disabled={alreadyQueued}
              onClick={() => onAddPendingReview(data.source_lang, data.query)}
            >
              {alreadyQueued ? m.terms.reviewLaterAdded : m.terms.reviewLater}
            </button>
            {canSeedTermbase && (
              <button
                type="button"
                className="chip-button"
                data-testid="localized-add-my-term"
                onClick={() => onSeedTermbase!({ sourceLang: data.source_lang as 'zh' | 'en', query: data.query })}
              >
                {m.terms.addToMyTerms}
              </button>
            )}
          </div>
        )}
      </div>
    )}
    {copyFailed && <p className="lookup-copy-notice" role="status" data-testid="copy-failed-notice">{m.terms.copyFailed}</p>}
    {cards.map((match, i) => {
      const { ja, ko } = match;
      return <article className="term-result localized-term-result" key={i} data-testid="localized-term-result">
        <div className="localized-term-meta">
          {match.match_kind && (
            <span
              className="localized-match-badge"
              data-match-kind={match.match_kind}
              data-testid="localized-match-kind"
            >
              {matchKindLabel(m.terms, match.match_kind)}
            </span>
          )}
          <span className="localized-term-category">{m.terms.category}: {categoryList(lang, match.categories)}</span>
        </div>
        <dl className="localized-term-rows">
          {LOCALIZED_SOURCE_LANGS.map(code => {
            const surface = match[code];
            return (
              <div className="localized-term-row" key={code} data-lang={code} data-active={data.source_lang === code ? 'true' : undefined}>
                <dt className="localized-term-lang">{LOCALIZED_LANG_LABELS[code]}</dt>
                <dd className={`localized-term-surface${surface === null ? ' localized-term-missing' : ''}`}>
                  {surface ?? m.terms.localizedMissing}
                </dd>
              </div>
            );
          })}
        </dl>
        <div className="term-actions">
          <button type="button" className={chip(`${i}-zh`, match.zh)} onClick={() => void copyText(`${i}-zh`, match.zh)}>{isCopied(`${i}-zh`, match.zh) ? m.terms.copied : m.terms.copyZh}</button>
          <button type="button" className={chip(`${i}-en`, match.en)} onClick={() => void copyText(`${i}-en`, match.en)}>{isCopied(`${i}-en`, match.en) ? m.terms.copied : m.terms.copyEn}</button>
          {!stale && onSeedTermbase && match.zh.trim() && match.en.trim() && (
            <button type="button" className="chip-button" data-testid="use-term-pair"
              onClick={() => onSeedTermbase({ zh: match.zh, en: match.en })}>{m.consistency.usePair}</button>
          )}
          {ja !== null && (
            <button type="button" className={chip(`${i}-ja`, ja)} onClick={() => void copyText(`${i}-ja`, ja)}>{isCopied(`${i}-ja`, ja) ? m.terms.copied : m.terms.copyJa}</button>
          )}
          {ko !== null && (
            <button type="button" className={chip(`${i}-ko`, ko)} onClick={() => void copyText(`${i}-ko`, ko)}>{isCopied(`${i}-ko`, ko) ? m.terms.copied : m.terms.copyKo}</button>
          )}
        </div>
      </article>;
    })}
    <RequestId value={data.request_id} />
  </div>;
}

function LocalizedPendingReviewList({
  items,
  loading,
  onRetry,
  onRemove,
  onSeedTermbase,
}: {
  items: readonly PendingLocalizedReviewItem[];
  loading: boolean;
  onRetry: (item: PendingLocalizedReviewItem) => void;
  onRemove: (sourceLang: LocalizedSourceLang, query: string) => void;
  onSeedTermbase?: (item: TermSeed) => void;
}) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const { copyText, isCopied, copyFailed } = useCopyFeedback(items);
  const chip = (key: string, text: string) => `chip-button ${isCopied(key, text) ? 'chip-copied' : ''}`;

  return <section className="localized-review-queue" data-testid="localized-review-queue" aria-labelledby="localized-review-title">
    <h3 id="localized-review-title">{fill(m.terms.pendingReviewTitle, { n: items.length })}</h3>
    <p className="field-hint localized-review-note" data-testid="localized-review-session-note">{m.terms.pendingReviewSessionNote}</p>
    {copyFailed && <p className="lookup-copy-notice" role="status" data-testid="review-copy-failed-notice">{m.terms.copyFailed}</p>}
    <ul className="localized-review-list">
      {items.map((item) => {
        const key = `${item.sourceLang}\u0000${item.query}`;
        const canSeed = Boolean(onSeedTermbase) && (item.sourceLang === 'zh' || item.sourceLang === 'en');
        return <li className="localized-review-item" key={key} data-testid="localized-review-item" data-lang={item.sourceLang}>
          <div className="localized-review-item-head">
            <span className="localized-review-lang">{LOCALIZED_LANG_LABELS[item.sourceLang]}</span>
            <span className="localized-review-query">{item.query}</span>
          </div>
          <div className="term-actions">
            <button
              type="button"
              className="chip-button"
              data-testid="localized-review-retry"
              disabled={loading}
              onClick={() => onRetry(item)}
            >
              {m.terms.pendingReviewRetry}
            </button>
            <button
              type="button"
              className={chip(key, item.query)}
              data-testid="localized-review-copy"
              onClick={() => void copyText(key, item.query)}
            >
              {isCopied(key, item.query) ? m.terms.copied : m.terms.pendingReviewCopy}
            </button>
            {canSeed && (
              <button
                type="button"
                className="chip-button"
                data-testid="localized-review-add-term"
                onClick={() => onSeedTermbase!({ sourceLang: item.sourceLang as 'zh' | 'en', query: item.query })}
              >
                {m.terms.addToMyTerms}
              </button>
            )}
            <button
              type="button"
              className="chip-button"
              data-testid="localized-review-remove"
              onClick={() => onRemove(item.sourceLang, item.query)}
            >
              {m.terms.pendingReviewRemove}
            </button>
          </div>
        </li>;
      })}
    </ul>
  </section>;
}
